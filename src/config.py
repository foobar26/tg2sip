from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

import yaml
from dotenv import load_dotenv

# Telegram callee has this long to pick up before we give up on the call.
ANSWER_TIMEOUT_S = 60.0
# PJSIP is built for 32 calls; stay well below that.
MAX_CALLS_LIMIT = 16
# The SIP video receiver starts before we begin waiting for Telegram to answer.
SIP_VIDEO_TIMEOUT_S = ANSWER_TIMEOUT_S + 10


@dataclass(frozen=True)
class SipConfig:
    username: str
    password: str
    domain: str
    registrar: str
    bind_address: str   # local interface PJSIP binds SIP to ("" = all interfaces)
    transport: str
    local_port: int
    rtp_port_range: tuple[int, int]
    codec_priorities: dict[str, int]


@dataclass(frozen=True)
class TelegramConfig:
    api_id: int
    api_hash: str
    forward_user_id: int
    session_name: str
    session_dir: Path
    call_protocol: dict
    # Inbound (TG→SIP) routing/whitelist: {TG identifier → SIP destination}.
    # Keys are a numeric TG user id or "@username"; values are a SIP extension
    # (wrapped as sip:<v>@<domain>) or a full sip: URI. Callers absent from this
    # map are declined, so it doubles as the whitelist.
    inbound_routes: dict


@dataclass(frozen=True)
class BridgeConfig:
    sip_sample_rate: int
    tg_sample_rate: int
    frame_ms: int
    jitter_ms: int


@dataclass(frozen=True)
class BehaviourConfig:
    reject_if_busy: bool
    hangup_on_tg_decline: bool
    caller_id_in_tg_message: bool
    max_calls: int      # calls handled at once, both directions together


@dataclass(frozen=True)
class VideoConfig:
    enabled: bool       # External source or a negotiated SIP receiver for this call
    source_url: str     # ffmpeg input (MJPEG/RTSP/http stream) for the TG camera
    source_cmd: str     # full shell command override; must write raw yuv420p to stdout
    source_user: str    # optional HTTP/RTSP basic-auth username
    source_pass: str    # optional HTTP/RTSP basic-auth password
    input_args: str     # extra ffmpeg input options before -i (e.g. "-f mjpeg")
    width: int
    height: int
    fps: int
    h264: bool          # offer the H264 encoder (set false to dodge a SIMD crash)
    rtp_port_range: tuple[int, int] | None = None


@dataclass(frozen=True)
class Config:
    sip: SipConfig
    telegram: TelegramConfig
    bridge: BridgeConfig
    behaviour: BehaviourConfig
    video: VideoConfig
    log_level: str


def _rtp_port_range(value, section: str) -> tuple[int, int]:
    if (not isinstance(value, (list, tuple)) or len(value) != 2
            or not all(type(port) is int for port in value)
            or not 0 < value[0] < value[1] <= 65535 or value[0] % 2):
        raise ValueError(f"invalid {section}.rtp_port_range {value!r}: "
                         "need [start, end] with an even start and start < end <= 65535")
    return value[0], value[1]


def load() -> Config:
    load_dotenv()
    cfg_path = Path(os.environ.get("CONFIG_PATH", "config/config.yaml"))
    with cfg_path.open() as f:
        raw = yaml.safe_load(f)

    session_dir = Path(os.environ.get("SESSION_DIR", "sessions"))
    session_dir.mkdir(parents=True, exist_ok=True)

    sip_raw = raw["sip"]
    sip = SipConfig(
        username=_req_env("SIP_USERNAME"),
        password=_req_env("SIP_PASSWORD"),
        domain=_req_env("SIP_DOMAIN"),
        registrar=os.environ.get("SIP_REGISTRAR") or _req_env("SIP_DOMAIN"),
        # Bind SIP to loopback by default: the PBX/registrar are local, so the
        # gateway never needs to be reachable from other hosts or the internet.
        # Set SIP_BIND_ADDRESS="" (or 0.0.0.0) to listen on all interfaces.
        bind_address=os.environ.get("SIP_BIND_ADDRESS", "127.0.0.1"),
        transport=sip_raw["transport"],
        local_port=int(sip_raw["local_port"]),
        rtp_port_range=_rtp_port_range(sip_raw["rtp_port_range"], "sip"),
        codec_priorities=dict(sip_raw["codec_priorities"]),
    )

    tg_raw = raw["telegram"]
    tg = TelegramConfig(
        api_id=int(_req_env("TG_API_ID")),
        api_hash=_req_env("TG_API_HASH"),
        # Optional now: it's the fallback target when the SIP destination doesn't
        # carry a routable number/username. 0 = no fallback (reject such calls).
        forward_user_id=int(os.environ.get("TG_FORWARD_USER_ID") or 0),
        session_name=tg_raw["session_name"],
        session_dir=session_dir,
        call_protocol=tg_raw["call_protocol"],
        # Normalise keys/values to str (YAML may parse a bare numeric id as int).
        inbound_routes={str(k): str(v)
                        for k, v in (tg_raw.get("inbound_routes") or {}).items()},
    )

    br_raw = raw["bridge"]
    bridge = BridgeConfig(
        sip_sample_rate=int(br_raw["sip_sample_rate"]),
        tg_sample_rate=int(br_raw["tg_sample_rate"]),
        frame_ms=int(br_raw["frame_ms"]),
        jitter_ms=int(br_raw["jitter_ms"]),
    )

    bh_raw = raw["behaviour"]
    max_calls = bh_raw.get("max_calls", 1)
    if type(max_calls) is not int or not 1 <= max_calls <= MAX_CALLS_LIMIT:
        raise ValueError(f"behaviour.max_calls must be 1-{MAX_CALLS_LIMIT}, got {max_calls!r}")
    behaviour = BehaviourConfig(
        reject_if_busy=bool(bh_raw["reject_if_busy"]),
        hangup_on_tg_decline=bool(bh_raw["hangup_on_tg_decline"]),
        caller_id_in_tg_message=bool(bh_raw["caller_id_in_tg_message"]),
        max_calls=max_calls,
    )

    vid_raw = raw.get("video") or {}
    source_url = os.environ.get("VIDEO_SOURCE_URL", "").strip()
    source_cmd = os.environ.get("VIDEO_SOURCE_CMD", "").strip()
    video_ports = None
    source = vid_raw.get("source", "external")
    if not isinstance(source, str) or source.strip().lower() not in ("external", "sip"):
        raise ValueError("video.source must be 'sip' or 'external'")
    if source.strip().lower() == "sip":
        source_url = source_cmd = ""
        if "rtp_port" in vid_raw:
            raise ValueError("Replace video.rtp_port with video.rtp_port_range: [start, end]")
        video_ports = _rtp_port_range(vid_raw.get("rtp_port_range", [4200, 4299]), "video")
        start, end = video_ports
        lo, hi = sip.rtp_port_range
        if start < 1024 or (start <= hi and end >= lo):
            raise ValueError("video.rtp_port_range must be unprivileged and separate from SIP audio")
        width, height = int(vid_raw.get("width", 640)), int(vid_raw.get("height", 480))
        if min(width, height, int(vid_raw.get("fps", 15))) <= 0 or width % 2 or height % 2:
            raise ValueError("SIP video requires positive fps and positive even dimensions")
    video = VideoConfig(
        rtp_port_range=video_ports,
        enabled=bool(source_url or source_cmd),
        source_url=source_url,
        source_cmd=source_cmd,
        source_user=os.environ.get("VIDEO_SOURCE_USER", ""),
        source_pass=os.environ.get("VIDEO_SOURCE_PASS", ""),
        input_args=os.environ.get("VIDEO_INPUT_ARGS", ""),
        width=int(vid_raw.get("width", 640)),
        height=int(vid_raw.get("height", 480)),
        fps=int(vid_raw.get("fps", 15)),
        h264=_env_bool("VIDEO_H264", True),
    )

    return Config(
        sip=sip,
        telegram=tg,
        bridge=bridge,
        behaviour=behaviour,
        video=video,
        log_level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    )


def _env_bool(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() not in ("0", "false", "no", "off", "")


def _req_env(name: str) -> str:
    val = os.environ.get(name)
    if not val:
        raise RuntimeError(f"required env var {name} is not set")
    return val
