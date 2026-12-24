"""Gateway orchestrator.

``Gateway`` accepts calls from both sides, up to ``behaviour.max_calls`` at once.
Each one runs in its own ``CallSession``, which holds that call's state machine
and resources. PJSUA2 callbacks (which fire on PJSIP's worker thread) are
threaded onto the asyncio loop.

P2P setup order (ntgcalls owns the DH/key):

    create_p2p_call → init_exchange(g_a_hash) → phone.requestCall
    → wait phoneCallAccepted(g_b) → exchange_keys → phone.confirmCall
    → connect_p2p → answer SIP 200 OK → wire audio bridge port
"""
from __future__ import annotations

import asyncio
import itertools
import logging
import re
from dataclasses import replace
from enum import Enum, auto
from typing import Optional

import pjsua2 as pj  # type: ignore[import-not-found]

from .audio_bridge import JitterBuffer
from .camera import SharedCamera
from .config import ANSWER_TIMEOUT_S, Config
from .sip_agent import BridgeAudioPort, IncomingCall, SipAgent, SipCall
from .telegram_media import TelegramMedia
from .telegram_signaling import (
    CallDiscardedError, IncomingTgCall, TelegramSignaling, TgCall,
)

log = logging.getLogger(__name__)

# How long to ring the SIP side (TG→SIP) before giving up.
SIP_ANSWER_TIMEOUT_S = 45.0
# ntgcalls connection states that mean the media leg died mid-call.
_FAILED_STATES = ("FAIL", "TIMEOUT")


def _highest_version(versions) -> str:
    """Highest semver in the list — what ntgcalls' bestMatch will pick."""
    items = [list(map(int, v.split("."))) for v in versions]
    return ".".join(map(str, max(items))) if items else "?"


class _CallLog(logging.LoggerAdapter):
    """Prefixes messages with the call number, as parallel calls interleave."""

    def process(self, msg, kwargs):
        return f"[call {self.extra['n']}] {msg}", kwargs


class State(Enum):
    NEW = auto()
    SIP_RINGING = auto()      # accepted SIP, ringing TG
    TG_CONFIRMING = auto()    # TG accepted, exchanging keys / starting media
    TG_RINGING = auto()       # inbound TG call, ringing SIP (TG→SIP)
    BRIDGED = auto()
    CLOSED = auto()           # tearing down or gone; a session is never reused


class CallSession:
    """One bridged call, in either direction. Used once and then dropped, so a
    late callback can only ever reach the call it belongs to."""

    def __init__(self, gateway: "Gateway", number: int):
        self._gw = gateway
        self._cfg = gateway._cfg
        self._loop = gateway._loop
        self._sip = gateway._sip
        self._tg_sig = gateway._tg_sig
        self._log = _CallLog(log, {"n": number})
        self._name = f"call {number}"
        self._state = State.NEW
        self._setup: Optional[asyncio.Task] = None
        self.active_uid: Optional[int] = None    # TG user id at the other end

        self._sip_call: Optional[SipCall] = None
        self._sip_port: Optional[BridgeAudioPort] = None
        self._playback: Optional[JitterBuffer] = None
        self._tg_call: Optional[TgCall] = None
        self._tg_media: Optional[TelegramMedia] = None

    def _claim_uid(self, uid: int) -> bool:
        """Reserve the Telegram user for this call; False if another has them."""
        if self._gw.uid_in_use(uid):
            return False
        self.active_uid = uid
        return True

    # ---- SIP→TG direction ----------------------------------------------------

    def start_sip_to_tg(self, ic: IncomingCall, call: SipCall) -> None:
        self._sip_call = call
        self._state = State.SIP_RINGING
        self._log.info("sip→tg bridging starting, caller=%s", ic.caller_id)
        call.set_callbacks(on_state=self._on_sip_state,
                           on_media=self._on_sip_media_threadsafe)
        # 180 Ringing immediately; final accept after TG side answers.
        ringing = pj.CallOpParam(True)
        ringing.statusCode = 180
        try:
            call.answer(ringing)
        except pj.Error as e:
            self._log.warning("could not send 180 ringing: %s", e)
        # A SIP CANCEL can arrive while Telegram is still ringing; teardown
        # cancels this task.
        self._setup = asyncio.create_task(self._spawn_tg_call(ic.caller_id, ic.destination))

    def _pick_target(self, destination: str):
        """Choose the TG call target from the dialed SIP destination, else the
        configured fallback. '+<digits>' → phone, '@name' → username, plain
        digits → TG user id; anything else (e.g. the gateway's own SIP user) →
        the TG_FORWARD_USER_ID fallback."""
        d = (destination or "").strip()
        if re.fullmatch(r"\+\d{5,15}", d) or d.startswith("@") or re.fullmatch(r"\d{5,}", d):
            return int(d) if d.isdigit() else d
        return self._cfg.telegram.forward_user_id or None

    async def _spawn_tg_call(self, caller_id: str, destination: str = "") -> None:
        call = self._sip_call
        log = self._log
        target = self._pick_target(destination)
        if not target:
            log.warning("no TG target for call (dest=%r, no fallback); rejecting", destination)
            await self._teardown()
            return
        try:
            uid, input_user = await self._tg_sig.resolve_target(target)
        except Exception as e:  # noqa: BLE001
            log.warning("cannot resolve TG target %r: %s", target, e)
            await self._teardown()
            return
        if not self._claim_uid(uid):
            log.info("rejecting sip call from %s — TG user %d is already in a call",
                     caller_id, uid)
            await self._teardown(sip_code=486)
            return
        log.info("routing call from %s → TG user %d (target=%r)", caller_id, uid, target)

        if self._cfg.behaviour.caller_id_in_tg_message:
            await self._tg_sig.send_text(uid, f"📞 Incoming call from {caller_id}")

        try:
            # 1. NTgCalls owns the call + DH; create it before requesting.
            self._playback = JitterBuffer(_playback_cap_bytes(self._cfg.bridge))
            video = self._cfg.video
            if video.rtp_port_range:
                video = replace(video, enabled=call.receiver is not None
                                and call.receiver.poll() is None)
            self._tg_media = TelegramMedia(
                self._playback, self._loop,
                sample_rate=self._cfg.bridge.tg_sample_rate,
                video=video, receiver=call.receiver,
                camera=self._gw.camera, name=self._name,
            )
            call.receiver = None  # TelegramMedia now owns teardown
            self._tg_media.set_state_callback(self._on_tg_conn_state_threadsafe)
            self._tg_call = self._tg_sig.new_call(self._on_tg_signaling_in, self._on_tg_remote_hangup)
            self._tg_media.set_signaling_sender(self._tg_call.send_signaling_out)
            await self._tg_media.create_call(uid)

            # 2. Start the DH exchange → g_a_hash.
            g, p, rnd = await self._tg_sig.get_dh_config()
            g_a_hash = await self._tg_media.init_exchange(uid, g, p, rnd)
            protocol = self._cfg.telegram.call_protocol

            # 3. phone.requestCall (video flag follows this call's active source).
            await self._tg_call.request_call(
                input_user, g_a_hash, protocol, video=self._tg_media.video_enabled
            )
            self._state = State.TG_CONFIRMING
            g_b = await self._tg_call.wait_accepted(ANSWER_TIMEOUT_S)

            # 4. Derive the key and confirm; ntgcalls connects to the relays.
            auth = await self._tg_media.exchange_keys(uid, g_b, 0)
            connections, versions, p2p_allowed = await self._tg_call.confirm_call(
                auth.g_a_or_b, auth.key_fingerprint, protocol
            )
            log.info("negotiated library_versions=%s; ntgcalls will use %s",
                     list(versions), _highest_version(versions))
            await self._tg_media.connect(uid, connections, versions, p2p_allowed)
            self._tg_media.start_tx_pump()
            self._tg_media.start_video_feeder()
        except CallDiscardedError as e:
            log.info("tg side discarded before connect: %s", e)
            await self._teardown()
            return
        except Exception as e:  # noqa: BLE001
            log.exception("tg call setup failed; tearing down: %s", e)
            await self._teardown()
            return

        # 5. TG media is up — answer SIP with 200 OK.
        try:
            self._sip_call.accept()
        except pj.Error as e:
            log.exception("sip accept failed: %s", e)
            await self._teardown()
            return

        self._state = State.BRIDGED
        log.info("call bridged")

    # ---- TG→SIP direction (inbound Telegram call) ---------------------------

    def start_tg_to_sip(self, incoming: IncomingTgCall) -> None:
        self._state = State.TG_RINGING
        self.active_uid = incoming.caller_id
        self._setup = asyncio.create_task(self._spawn_sip_call(incoming))

    async def _pick_sip_dest(self, caller_id: int) -> Optional[str]:
        """Map an inbound TG caller to a SIP destination via inbound_routes. Keys
        may be a numeric TG user id, "@username", or "+<phone>" (resolved to a
        user id and cached). A "*" key is a catch-all for any other caller.
        None = no match and no "*" (declined)."""
        routes = self._cfg.telegram.inbound_routes
        if not routes:
            return None
        # 1. direct numeric user id
        if str(caller_id) in routes:
            return routes[str(caller_id)]
        # 2. @username
        uname = await self._tg_sig.username_of(caller_id)
        if uname and uname in routes:
            return routes[uname]
        # 3. +phone — we can't read the caller's number, so resolve each phone
        # *key* to its user id (cached; imports it as a contact) and compare.
        for key, dest in routes.items():
            if re.fullmatch(r"\+\d{5,15}", key):
                try:
                    uid, _ = await self._tg_sig.resolve_target(key)
                except Exception as e:  # noqa: BLE001
                    log.debug("inbound route phone %s unresolved: %s", key, e)
                    continue
                if uid == caller_id:
                    return dest
        # 4. catch-all: specific routes above win, "*" takes everyone else
        return routes.get("*")

    def _sip_dest_uri(self, dest: str) -> str:
        """Turn a route value into a SIP URI: a bare extension → sip:<ext>@<domain>;
        a value already containing '@' or a sip: scheme is used as-is."""
        d = dest.strip()
        if d.startswith("sip:"):
            return d
        if "@" in d:
            return f"sip:{d}"
        return f"sip:{d}@{self._cfg.sip.domain}"

    async def _spawn_sip_call(self, incoming: IncomingTgCall) -> None:
        log = self._log
        dest = await self._pick_sip_dest(incoming.caller_id)
        if not dest:
            log.info("rejecting TG call from %s — not in inbound_routes (no \"*\")",
                     incoming.caller_id)
            await self._tg_sig.discard_incoming(incoming)
            await self._teardown()
            return
        dest_uri = self._sip_dest_uri(dest)
        log.info("routing TG call from %s → SIP %s", incoming.caller_id, dest_uri)

        # Commit: adopt the call so caller-cancel / signaling are tracked.
        self._tg_call = self._tg_sig.adopt_incoming(
            incoming, self._on_tg_signaling_in, self._on_tg_remote_hangup)
        try:
            await self._tg_call.received_call()  # caller's UI shows "ringing"

            # Media objects. SIP audio bridges both ways; if a video source is
            # configured (e.g. a doorbell camera) we also send it to the TG
            # caller (the SIP phone has no camera, so this leg is one-way video).
            self._playback = JitterBuffer(_playback_cap_bytes(self._cfg.bridge))
            self._tg_media = TelegramMedia(
                self._playback, self._loop,
                sample_rate=self._cfg.bridge.tg_sample_rate, video=self._cfg.video,
                camera=self._gw.camera, name=self._name,
            )
            self._tg_media.set_state_callback(self._on_tg_conn_state_threadsafe)
            self._tg_media.set_signaling_sender(self._tg_call.send_signaling_out)
            await self._tg_media.create_call(incoming.caller_id)

            # Ring the SIP side and wait for it to answer. The X-TG-* headers
            # carry the Telegram caller's identity for the PBX dialplan (CDR).
            headers = {
                "X-TG-ID": str(incoming.caller_id),
                "X-TG-FirstName": incoming.first_name,
                "X-TG-LastName": incoming.last_name,
                "X-TG-Username": incoming.username,
                "X-TG-Phone": incoming.phone,
            }
            await self._dial_sip(dest_uri, headers=headers)

            # Phone answered → accept the TG call and finish the key exchange
            # as the callee (init_exchange with the caller's g_a_hash → g_b).
            g, p, rnd = await self._tg_sig.get_dh_config()
            g_b = await self._tg_media.init_exchange(
                incoming.caller_id, g, p, rnd, g_a_hash=incoming.g_a_hash)
            protocol = self._cfg.telegram.call_protocol
            await self._tg_call.accept_call(g_b, protocol)
            est = await self._tg_call.wait_established(ANSWER_TIMEOUT_S)

            await self._tg_media.exchange_keys(
                incoming.caller_id, est.g_a_or_b, est.key_fingerprint)
            log.info("negotiated library_versions=%s; ntgcalls will use %s",
                     list(est.protocol.library_versions),
                     _highest_version(est.protocol.library_versions))
            await self._tg_media.connect(
                incoming.caller_id, est.connections,
                est.protocol.library_versions, est.p2p_allowed)
            self._tg_media.start_tx_pump()
            self._tg_media.start_video_feeder()  # doorbell camera → TG caller
        except CallDiscardedError as e:
            log.info("tg→sip call ended before bridge: %s", e)
            await self._teardown()
            return
        except Exception as e:  # noqa: BLE001
            log.exception("tg→sip setup failed; tearing down: %s", e)
            await self._teardown()
            return

        self._state = State.BRIDGED
        log.info("call bridged (tg→sip)")

    async def _dial_sip(self, dest_uri: str, headers: Optional[dict] = None) -> None:
        """Place the outbound SIP call and block until answered (CONFIRMED).
        Raises CallDiscardedError if it fails / times out."""
        answered: asyncio.Future = self._loop.create_future()

        def on_state(state_text: str) -> None:  # PJSIP thread
            asyncio.run_coroutine_threadsafe(
                self._on_outbound_sip_state(state_text, answered), self._loop)

        self._sip_call = self._sip.make_call(
            dest_uri, on_state=on_state, on_media=self._on_sip_media_threadsafe,
            headers=headers)
        try:
            await asyncio.wait_for(answered, timeout=SIP_ANSWER_TIMEOUT_S)
        except asyncio.TimeoutError:
            raise CallDiscardedError("sip answer timeout")

    async def _on_outbound_sip_state(self, state_text: str,
                                     answered: asyncio.Future) -> None:
        if self._state is State.CLOSED:
            return
        # On the loop, so it's safe to touch the future.
        if state_text == "CONFIRMED":
            if not answered.done():
                answered.set_result(True)
        elif state_text == "DISCONNECTED":
            if not answered.done():
                answered.set_exception(CallDiscardedError("sip side did not answer"))
            else:
                await self._teardown()  # far end hung up a live call

    # ---- callbacks and teardown ---------------------------------------------

    def _on_sip_media_threadsafe(self, am: pj.AudioMedia) -> None:
        asyncio.run_coroutine_threadsafe(self._wire_sip_media(am), self._loop)

    async def _wire_sip_media(self, am: pj.AudioMedia) -> None:
        if self._state is State.CLOSED:
            return
        if self._sip_port is not None or self._tg_media is None or self._playback is None:
            return
        self._sip_port = self._sip.make_bridge_port(
            sample_rate=self._cfg.bridge.tg_sample_rate,
            frame_ms=self._cfg.bridge.frame_ms,
            on_capture=self._tg_media.push_capture,
            pull_playback=self._playback.pull,
        )
        am.startTransmit(self._sip_port)
        self._sip_port.startTransmit(am)
        self._log.info("sip audio wired to ntgcalls bridge @%dHz", self._cfg.bridge.tg_sample_rate)

    def _on_sip_state(self, state_text: str) -> None:
        self._log.debug("sip state: %s", state_text)
        if state_text == "DISCONNECTED":
            asyncio.run_coroutine_threadsafe(self._teardown(), self._loop)

    def _on_tg_conn_state_threadsafe(self, state_name: str) -> None:
        # Fired on an ntgcalls thread. Only act on terminal failure states.
        if any(tok in state_name.upper() for tok in _FAILED_STATES):
            self._log.warning("ntgcalls media leg failed (state=%s); tearing down", state_name)
            asyncio.run_coroutine_threadsafe(self._teardown(), self._loop)

    async def _on_tg_signaling_in(self, data: bytes) -> None:
        if self._tg_media is not None and self.active_uid is not None:
            try:
                await self._tg_media.feed_signaling(self.active_uid, data)
            except Exception as e:  # noqa: BLE001
                self._log.debug("feed_signaling failed: %s", e)

    async def _on_tg_remote_hangup(self) -> None:
        self._log.info("tg remote hung up")
        await self._teardown()

    async def close(self) -> None:
        await self._teardown()

    async def _teardown(self, sip_code: Optional[int] = None) -> None:
        """End both legs. sip_code: reject a not yet answered SIP call with it."""
        # No await between the check and the assignment, so this runs only once.
        if self._state is State.CLOSED:
            return
        self._state = State.CLOSED
        try:
            await self._release(sip_code)
        finally:
            self._gw.session_closed(self)
            self._log.info("call closed")

    async def _release(self, sip_code: Optional[int]) -> None:
        self._log.info("teardown starting")
        if self._sip_port is not None:
            self._sip_port.close()
        setup = self._setup
        if setup and setup is not asyncio.current_task() and not setup.done():
            setup.cancel()
            await asyncio.gather(setup, return_exceptions=True)
        if self._tg_media:
            await self._tg_media.stop()
            self._tg_media = None
        if self._tg_call:
            await self._tg_call.discard()
            self._tg_call = None
        if self._playback:
            self._playback.clear()
            self._playback = None
        if self._sip_call:
            try:
                if sip_code is not None:
                    self._sip_call.reject(sip_code)
                else:
                    self._sip_call.end()
            except Exception:  # noqa: BLE001
                pass
            self._sip_call = None
        self._sip_port = None


class Gateway:
    def __init__(self, cfg: Config):
        self._cfg = cfg
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        # A session counts until its teardown is complete. Only touched on the
        # loop, and never across an await, so no lock is needed.
        self._sessions: set[CallSession] = set()
        self.camera: Optional[SharedCamera] = None  # one stream for all calls
        self._numbers = itertools.count(1)

        self._sip = SipAgent(cfg.sip, on_incoming_call=self._on_incoming_sip_threadsafe,
                             video=cfg.video, max_calls=cfg.behaviour.max_calls)
        self._tg_sig = TelegramSignaling(cfg.telegram)
        self._tg_sig.set_incoming_call_callback(self._on_tg_incoming)

    async def run(self) -> None:
        self._loop = asyncio.get_running_loop()
        self.camera = SharedCamera(self._cfg.video, self._loop)
        self._sip.start()
        await self._tg_sig.start()
        log.info("gateway up (SIP↔TG); SIP→TG fallback uid=%s, TG→SIP routes=%d, max calls=%d",
                 self._cfg.telegram.forward_user_id or "none",
                 len(self._cfg.telegram.inbound_routes), self._cfg.behaviour.max_calls)
        cp = self._cfg.telegram.call_protocol
        log.info("offering call_protocol: layers=%s-%s versions=%s",
                 cp.get("min_layer"), cp.get("max_layer"),
                 list(cp.get("library_versions") or []))

        stop_event = asyncio.Event()
        try:
            await stop_event.wait()
        except asyncio.CancelledError:
            pass
        finally:
            await asyncio.gather(*(s.close() for s in list(self._sessions)),
                                 return_exceptions=True)
            await self._tg_sig.stop()
            self._sip.stop()

    def _on_incoming_sip_threadsafe(self, ic: IncomingCall, call: SipCall) -> None:
        # Called on PJSIP worker thread. Hand off to asyncio loop.
        if not self._loop:
            return
        asyncio.run_coroutine_threadsafe(self._on_incoming_sip(ic, call), self._loop)

    def _new_session(self) -> Optional[CallSession]:
        """A session for a new call, or None when all are taken."""
        if len(self._sessions) >= self._cfg.behaviour.max_calls:
            return None
        session = CallSession(self, next(self._numbers))
        self._sessions.add(session)
        return session

    def session_closed(self, session: CallSession) -> None:
        self._sessions.discard(session)
        if not self._sessions:
            log.info("idle")

    def uid_in_use(self, uid: int) -> bool:
        return any(s.active_uid == uid for s in self._sessions)

    async def _on_incoming_sip(self, ic: IncomingCall, call: SipCall) -> None:
        session = self._new_session()
        if session is None:
            log.info("rejecting sip call from %s — busy", ic.caller_id)
            call.reject(486)
            return
        session.start_sip_to_tg(ic, call)

    async def _on_tg_incoming(self, incoming: IncomingTgCall) -> None:
        # Fired from the Pyrogram update handler. Decide quickly; the session
        # runs the (slow) setup in a task so update dispatch isn't blocked.
        session = None if self.uid_in_use(incoming.caller_id) else self._new_session()
        if session is None:
            log.info("rejecting TG call from %s — busy", incoming.caller_id)
            await self._tg_sig.discard_incoming(incoming, busy=True)
            return
        session.start_tg_to_sip(incoming)


def _playback_cap_bytes(bridge_cfg) -> int:
    """Cap the TG→SIP jitter buffer to bound latency (s16le mono)."""
    cap_ms = max(bridge_cfg.jitter_ms * 4, 200)
    return bridge_cfg.tg_sample_rate * 2 * cap_ms // 1000
