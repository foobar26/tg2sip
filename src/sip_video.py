"""Receive one unencrypted IPv4 H.264 stream from an initial SIP offer."""
from __future__ import annotations

from dataclasses import dataclass
from ipaddress import IPv4Address
import logging
from pathlib import Path
import re
import select
import socket
import subprocess
import threading
import time
from typing import Optional

from .config import SIP_VIDEO_TIMEOUT_S, VideoConfig

log = logging.getLogger(__name__)


class VideoPorts:
    """Round-robin RTP/RTCP pairs for one SIP account, shared by its calls."""

    def __init__(self, bounds: tuple[int, int]):
        self._ports = range(*bounds, 2)  # Leave room for RTCP at port + 1.
        self._next = 0
        self._available_at: dict[int, float] = {}
        self._lock = threading.Lock()

    def acquire(self) -> Optional[int]:
        # SDP creation runs on a PJSIP worker. Bound the total probe time.
        deadline = time.monotonic() + 0.5
        with self._lock:
            for _ in self._ports:
                now = time.monotonic()
                if now >= deadline:
                    break
                port = self._ports[self._next]
                self._next = (self._next + 1) % len(self._ports)
                if self._available_at.get(port, 0) > now:
                    continue
                try:
                    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as rtp, \
                            socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as rtcp:
                        rtp.bind(("", port))
                        rtcp.bind(("", port + 1))
                        if port in self._available_at:
                            # A previous sender may still be streaming after BYE.
                            poll = select.poll()
                            poll.register(rtp, select.POLLIN)
                            poll.register(rtcp, select.POLLIN)
                            if poll.poll(120):
                                continue
                except OSError:
                    continue
                self._available_at[port] = float("inf")
                return port
        return None

    def release(self, port: int) -> None:
        with self._lock:
            self._available_at[port] = time.monotonic() + 30


def _direction(lines: list[str]) -> Optional[str]:
    return next((line[2:] for line in lines if line in
                 ("a=sendrecv", "a=sendonly", "a=recvonly", "a=inactive")), None)


@dataclass(frozen=True)
class VideoOffer:
    index: int
    payload: int
    mode: int
    profile: str
    parameter_sets: str

    def section(self, port: int, *, local: bool = False) -> str:
        pt = self.payload
        fmtp = f"packetization-mode={self.mode};profile-level-id={self.profile}"
        if local and self.parameter_sets:
            fmtp += f";sprop-parameter-sets={self.parameter_sets}"
        return (f"m=video {port} RTP/AVP {pt}\r\na=rtpmap:{pt} H264/90000\r\n"
                f"a=fmtp:{pt} {fmtp}\r\na=recvonly\r\n")

    def receiver(self, port: int) -> str:
        # No remote URL, address or arbitrary attributes reach FFmpeg.
        return ("v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=sip\r\n"
                "c=IN IP4 0.0.0.0\r\nt=0 0\r\n" + self.section(port, local=True))

    def answer(self, sdp: str, port: int) -> str:
        parts = re.split(r"(?m)(?=^m=)", sdp)
        if len(parts) <= self.index or not parts[self.index].startswith("m=video 0 "):
            raise ValueError("PJSIP omitted the expected video section")
        # Reuse the effective local address of an active audio stream.
        session = parts[0].splitlines()
        for part in parts[1:]:
            if not re.match(r"m=audio [1-9][0-9]* ", part):
                continue
            lines = part.splitlines()
            if (_direction(lines) or _direction(session)) == "inactive":
                continue
            addr = _media_address(lines, session)
            if addr is not None:
                break
        else:
            raise ValueError("Missing active local IPv4 audio address")
        parts[self.index] = self.section(port).replace("a=rtpmap:", f"c=IN IP4 {addr}\r\na=rtpmap:")
        return "".join(parts)


def _connection(lines: list[str]) -> Optional[list[str]]:
    """Only c= describes the media address. A media-level line overrides the session."""
    return next((line[2:].split() for line in lines if line.startswith("c=")), None)


def _media_address(lines: list[str], session: list[str]) -> Optional[IPv4Address]:
    address = _connection(lines)
    if address is None:
        address = _connection(session)
    if not address or len(address) != 3 or address[:2] != ["IN", "IP4"]:
        return None
    try:
        ip = IPv4Address(address[2])
    except ValueError:
        return None
    if ip.is_unspecified or ip.is_multicast or ip == IPv4Address("255.255.255.255"):
        return None
    return ip


def select_video(message: str) -> Optional[VideoOffer]:
    """Pick a dynamic H.264 payload. Unsupported media stays rejected by PJSIP."""
    headers, _, body = message.replace("\r\n", "\n").partition("\n\n")
    if not re.search(r"^(?:Content-Type|c):\s*application/sdp\b", headers, re.I | re.M):
        return None
    parts = re.split(r"(?m)(?=^m=)", body)
    session = parts[0].splitlines()
    for index, part in enumerate(parts[1:], 1):
        lines = part.splitlines()
        media = lines[0].split()
        if (len(media) < 4 or media[0] != "m=video" or media[2] != "RTP/AVP"
                or not re.fullmatch(r"[1-9]\d{0,4}", media[1]) or int(media[1]) > 65535
                or _media_address(lines, session) is None
                or "a=rtcp-mux-only" in part
                or (_direction(lines) or _direction(session)) in ("inactive", "recvonly")):
            continue
        for pt in media[3:]:
            if not re.fullmatch(r"9[6-9]|1[01]\d|12[0-7]", pt):
                continue
            if not re.search(rf"^a=rtpmap:{pt} +H264/90000 *$", part, re.I | re.M):
                continue
            fmt = re.search(rf"^a=fmtp:{pt} +(.+)$", part, re.M | re.I)
            params = {}
            if fmt:
                for item in fmt[1].split(";"):
                    key, _, value = item.strip().partition("=")
                    params[key.lower()] = value.strip()
            mode = params.get("packetization-mode", "0")
            profile = params.get("profile-level-id", "42e01f")
            sets = params.get("sprop-parameter-sets", "")
            if (mode in ("0", "1") and re.fullmatch("[a-fA-F0-9]{6}", profile)
                    and re.fullmatch("[A-Za-z0-9+/=,]{0,2048}", sets)):
                return VideoOffer(index, int(pt), int(mode), profile, sets)
    return None


def _owns_ports(pid: int, port: int) -> bool:
    """Linux container readiness check, including ownership of both UDP sockets."""
    root = Path("/proc") / str(pid)
    sockets = set()
    for fd in (root / "fd").iterdir():
        try:
            sockets.add(str(fd.readlink()))
        except FileNotFoundError:
            continue
    bound = set()
    for line in (root / "net/udp").read_text().splitlines()[1:]:
        cols = line.split()
        if f"socket:[{cols[9]}]" in sockets:
            bound.add(int(cols[1].split(":")[1], 16))
    return {port, port + 1} <= bound


def start_receiver(offer: VideoOffer, video: VideoConfig, port: int) -> Optional[subprocess.Popen]:
    """Bounded startup on the PJSIP worker before publishing the local SDP."""
    w, h, fps = video.width, video.height, video.fps
    args = ["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "pipe,udp,rtp",
            "-listen_timeout", str(int(SIP_VIDEO_TIMEOUT_S)),
            # Avoid frame-thread buffering at the start of short intercom calls.
            # Keep probe packets for decoding, but avoid pacing an initial backlog.
            "-f", "sdp", "-threads", "1", "-analyzeduration", "1", "-probesize", "32768", "-i", "pipe:0",
            "-f", "rawvideo", "-pix_fmt", "yuv420p",
            "-vf", f"fps={fps},scale={w}:{h}", "pipe:1"]
    proc = None
    try:
        proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        with proc.stdin:
            proc.stdin.write(offer.receiver(port).encode())
        deadline = time.monotonic() + 1
        while proc.poll() is None and time.monotonic() < deadline:
            if _owns_ports(proc.pid, port):
                return proc
            time.sleep(.01)
    except OSError as exc:
        log.warning("FFmpeg receiver startup failed: %s", exc)
    if proc:
        proc.kill()
        proc.wait()
    log.warning("No H.264 receiver on %d/%d, continuing with audio", port, port + 1)
    return None
