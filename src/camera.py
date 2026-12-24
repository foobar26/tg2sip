"""The external camera (VIDEO_SOURCE_URL / VIDEO_SOURCE_CMD), shared by all calls.

ffmpeg decodes the source to raw yuv420p frames, which go to every subscribed
call. Door stations often serve a single stream only and drop the first viewer
when a second one connects, so the camera is opened once however many calls
show it: by the first subscriber, until the last one leaves.
"""
from __future__ import annotations

import asyncio
import logging
import re
import shlex
import subprocess
import threading
from collections.abc import Callable
from urllib.parse import quote, urlsplit, urlunsplit

from .config import VideoConfig

log = logging.getLogger(__name__)


class SharedCamera:
    """Use from the event loop only; the frame callbacks run there too."""

    def __init__(self, video: VideoConfig, loop: asyncio.AbstractEventLoop):
        self._video = video
        self._loop = loop
        self._viewers: dict[Callable[[bytes], None], str] = {}
        self._proc: subprocess.Popen | None = None

    def subscribe(self, on_frame: Callable[[bytes], None], name: str) -> None:
        self._viewers[on_frame] = name
        if self._proc is None:
            self._start()
        log.info("video: %s joined the camera (%d watching)", name, len(self._viewers))

    def unsubscribe(self, on_frame: Callable[[bytes], None]) -> None:
        name = self._viewers.pop(on_frame, None)
        if name is None:
            return
        log.info("video: %s left the camera (%d watching)", name, len(self._viewers))
        if not self._viewers and self._proc is not None:
            proc, self._proc = self._proc, None
            # Reap off-thread (don't block the loop). A stuck ffmpeg that ignores
            # SIGTERM would keep the camera's session open.
            threading.Thread(target=_kill_proc, args=(proc,), daemon=True).start()

    def _start(self) -> None:
        try:
            proc = subprocess.Popen(
                self._ffmpeg_args(), stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
        except Exception as e:  # noqa: BLE001
            log.warning("could not start video ffmpeg: %s", e)
            return
        self._proc = proc
        threading.Thread(target=self._read_frames, args=(proc,), daemon=True).start()
        threading.Thread(target=self._read_log, args=(proc,), daemon=True).start()

    def _read_frames(self, proc: subprocess.Popen) -> None:
        # Thread: the blocking read paces us to ffmpeg's -r fps.
        size = self._video.width * self._video.height * 3 // 2
        count = 0
        while (frame := read_frame(proc.stdout, size)) is not None:
            count += 1
            self._loop.call_soon_threadsafe(self._publish, proc, frame)
        self._loop.call_soon_threadsafe(self._ended, proc, count)

    def _read_log(self, proc: subprocess.Popen) -> None:
        # Thread: ffmpeg prints the full source URL in its errors, so its output
        # must not reach our stderr unfiltered.
        for raw in proc.stderr:
            line = raw.decode(errors="replace").strip()
            if line:
                # After a normal stop ffmpeg only complains about being stopped.
                level = logging.WARNING if proc is self._proc else logging.DEBUG
                log.log(level, "ffmpeg: %s", hide_credentials(line))

    def _publish(self, proc: subprocess.Popen, frame: bytes) -> None:
        if proc is self._proc:
            for on_frame in list(self._viewers):
                on_frame(frame)

    def _ended(self, proc: subprocess.Popen, count: int) -> None:
        if proc is not self._proc:
            return  # normal stop
        self._proc = None  # the next call to join opens the camera again
        log.warning("video: camera stream ended after %d frames, %d still watching",
                    count, len(self._viewers))
        threading.Thread(target=_kill_proc, args=(proc,), daemon=True).start()

    def _ffmpeg_args(self) -> list:
        """Argv for the ffmpeg we run ourselves (subprocess, no shell) to decode
        the source into raw yuv420p frames on stdout."""
        w, h, fps = self._video.width, self._video.height, self._video.fps
        if self._video.source_cmd:
            log.info("video source: custom command (%dx%d@%dfps)", w, h, fps)
            return ["sh", "-c", self._video.source_cmd]
        url = _with_basic_auth(
            self._video.source_url, self._video.source_user, self._video.source_pass
        )
        ff_level = "info" if log.isEnabledFor(logging.DEBUG) else "error"
        args = ["ffmpeg", "-nostdin", "-nostats", "-v", ff_level]
        if url.startswith(("http://", "https://")):
            args += ["-reconnect", "1", "-reconnect_at_eof", "1",
                     "-reconnect_streamed", "1", "-reconnect_delay_max", "2"]
        if self._video.input_args:
            args += shlex.split(self._video.input_args)
        args += ["-i", url, "-f", "rawvideo", "-r", str(fps),
                 "-pix_fmt", "yuv420p", "-vf", f"scale={w}:{h}", "pipe:1"]
        log.info("video source: ffmpeg %dx%d@%dfps from %s", w, h, fps, hide_credentials(url))
        return args


def read_frame(stdout, size: int) -> bytes | None:
    """Read one whole frame; None at the end of the stream. A pipe read() can
    return less than asked for, so accumulate until the frame is complete."""
    buf = bytearray()
    while len(buf) < size:
        chunk = stdout.read(size - len(buf))
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def hide_credentials(text: str) -> str:
    """Replace the userinfo of any URL in text before logging it."""
    return re.sub(r"://[^/\s]*@", "://***@", text)


def _with_basic_auth(url: str, user: str, password: str) -> str:
    """Embed URL-encoded credentials in the URL's userinfo (ffmpeg uses these
    for HTTP/RTSP Basic/Digest auth). No-op when no user is set or the scheme
    has no host (e.g. a local file path)."""
    if not user:
        return url
    parts = urlsplit(url)
    if not parts.netloc:
        return url
    host = parts.netloc.rsplit("@", 1)[-1]  # drop any existing userinfo
    userinfo = quote(user, safe="")
    if password:
        userinfo += ":" + quote(password, safe="")
    return urlunsplit((parts.scheme, f"{userinfo}@{host}",
                       parts.path, parts.query, parts.fragment))


def _kill_proc(proc: subprocess.Popen) -> None:
    """Terminate then (if needed) kill an ffmpeg subprocess and reap it. Run in a
    daemon thread so the blocking waits don't stall the event loop."""
    proc.terminate()
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
