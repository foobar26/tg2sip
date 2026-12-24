"""Telegram P2P call signaling via Pyrogram raw API.

Thin MTProto layer: it shuttles the `phone.requestCall` / `phone.confirmCall` /
`phone.discardCall` messages and routes incoming `updatePhoneCall` events. It
deliberately does **not** compute the Diffie-Hellman key — ntgcalls owns the DH
and the call key (see `telegram_media.py`). This module only moves the public
material (`g_a_hash`, `g_b`, `g_a`, `key_fingerprint`, relay connections).
"""
from __future__ import annotations

import asyncio
import logging
import random
import re
from dataclasses import dataclass
from typing import Optional

from pyrogram import Client
from pyrogram.handlers import RawUpdateHandler
from pyrogram.raw import functions, types

from .config import TelegramConfig

log = logging.getLogger(__name__)


# Bound teardown when SIP hangs up while Telegram is assigning a call ID.
_CANCEL_GRACE_S = 5.0


class CallDiscardedError(RuntimeError):
    pass


@dataclass
class IncomingTgCall:
    """An inbound Telegram call (phoneCallRequested), for the TG→SIP direction."""
    call_id: int
    access_hash: int
    caller_id: int       # admin_id — the Telegram user placing the call
    g_a_hash: bytes      # caller's g_a hash; fed to ntgcalls to derive g_b
    video: bool
    first_name: str = ""
    last_name: str = ""
    username: str = ""
    phone: str = ""


# First name the gateway gives contacts it imports to look up a phone number.
_IMPORT_NAME = "tg2sip"


def _is_import_leftover(u) -> bool:
    """A contact named exactly like our imports (and nothing else) was left
    behind by the gateway itself, e.g. by a version that didn't clean up."""
    return (bool(getattr(u, "contact", False))
            and (getattr(u, "first_name", "") or "") == _IMPORT_NAME
            and not getattr(u, "last_name", ""))


def _protocol_tl(protocol: dict) -> types.PhoneCallProtocol:
    """Build a TL PhoneCallProtocol from the config's call_protocol dict.
    Telegram negotiates a library_version from the intersection of both sides'
    offers; ntgcalls then picks one it actually implements when ``connect()``
    is called. So config controls what we OFFER — what runs is still capped
    by what the installed ntgcalls supports."""
    return types.PhoneCallProtocol(
        min_layer=int(protocol["min_layer"]),
        max_layer=int(protocol["max_layer"]),
        udp_p2p=bool(protocol["udp_p2p"]),
        udp_reflector=bool(protocol["udp_reflector"]),
        library_versions=list(protocol["library_versions"]),
    )


class TgCall:
    """Signaling state of one Telegram call. Created by
    :meth:`TelegramSignaling.new_call` / :meth:`TelegramSignaling.adopt_incoming`."""

    def __init__(self, sig: "TelegramSignaling", on_signaling_in, on_remote_hangup):
        self._sig = sig
        self._on_signaling_in = on_signaling_in      # async cb(data: bytes)
        self._on_remote_hangup = on_remote_hangup    # async cb()
        self._call_id: Optional[int] = None
        self._access_hash: Optional[int] = None
        self._accepted: Optional[asyncio.Future] = None    # -> g_b bytes (outgoing)
        self._established: Optional[asyncio.Future] = None  # -> PhoneCall (incoming)
        self._discarded: Optional[asyncio.Future] = None    # -> reason name
        self._sig_out_logged = False
        self._sig_in_logged = False
        self._ringing_logged = False

    def _forget(self) -> None:
        """Stop receiving updates for this call."""
        self._sig._calls.pop(self._call_id, None)
        self._call_id = None
        self._access_hash = None

    async def send_signaling_out(self, user_id: int, data: bytes) -> None:
        """Forward ntgcalls' outgoing ICE/handshake blob to the peer."""
        if self._call_id is None:
            return
        try:
            await self._sig._client.invoke(
                functions.phone.SendSignalingData(
                    peer=types.InputPhoneCall(id=self._call_id, access_hash=self._access_hash),
                    data=data,
                )
            )
            if not self._sig_out_logged:
                self._sig_out_logged = True
                log.debug("phone.sendSignalingData OK (first, %d bytes)", len(data))
        except Exception as e:  # noqa: BLE001
            log.warning("sendSignalingData failed: %s", e)

    async def request_call(self, input_user: "types.InputUser", g_a_hash: bytes,
                           protocol, video: bool = False) -> None:
        """Send phone.requestCall to an already-resolved peer. Arms the
        accepted/discarded futures."""
        if self._call_id is not None:
            raise RuntimeError("this call was already requested")

        loop = asyncio.get_running_loop()
        self._accepted = loop.create_future()
        self._discarded = loop.create_future()

        request = functions.phone.RequestCall(
            user_id=input_user,
            random_id=random.randint(0, 0x7FFFFFFF - 1),
            g_a_hash=g_a_hash,
            protocol=_protocol_tl(protocol),
            video=video,
        )

        sig = self._sig
        # From here until the reply arrives, updates for unknown call IDs are
        # kept: they can beat the RPC result that tells us which ID is ours.
        sig._requests_in_flight += 1
        pending = asyncio.create_task(sig._client.invoke(request))
        try:
            result = await asyncio.shield(pending)
            early = sig._register(self, result.phone_call.id, result.phone_call.access_hash)
        except asyncio.CancelledError:
            # The peer may already be ringing. The call never gets registered,
            # so just discard it once its ID is known.
            cleanup = asyncio.create_task(sig._discard_pending(pending))
            sig._late_discards.add(cleanup)
            cleanup.add_done_callback(sig._late_discards.discard)
            await asyncio.wait({cleanup}, timeout=_CANCEL_GRACE_S)
            raise
        finally:
            sig._requests_in_flight -= 1
            if not sig._requests_in_flight:
                sig._early_updates.clear()
        log.info("phone.requestCall sent id=%s", self._call_id)
        for update in early:
            await self._handle_update(update)

    async def wait_accepted(self, timeout: float) -> bytes:
        """Block until the callee accepts (returns g_b) or the call is discarded."""
        assert self._accepted is not None and self._discarded is not None
        done, _ = await asyncio.wait(
            {self._accepted, self._discarded},
            timeout=timeout,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if not done:
            raise CallDiscardedError("timeout waiting for answer")
        fut = done.pop()
        if fut is self._discarded:
            raise CallDiscardedError(self._discarded.result())
        return self._accepted.result()

    async def confirm_call(self, g_a: bytes, key_fingerprint: int, protocol):
        """Send phone.confirmCall. Returns (connections, library_versions, p2p_allowed)."""
        if self._call_id is None:
            raise RuntimeError("no active call to confirm")
        confirmed = await self._sig._client.invoke(
            functions.phone.ConfirmCall(
                peer=types.InputPhoneCall(id=self._call_id, access_hash=self._access_hash),
                g_a=g_a,
                key_fingerprint=key_fingerprint,
                protocol=_protocol_tl(protocol),
            )
        )
        pc = confirmed.phone_call
        log.info("phone.confirmCall ok, fingerprint=%x", key_fingerprint & 0xFFFFFFFFFFFFFFFF)
        return pc.connections, pc.protocol.library_versions, pc.p2p_allowed

    # ---- incoming call (TG→SIP): we are the callee ------------------------

    async def received_call(self) -> None:
        """Tell Telegram we're ringing (caller's UI shows 'ringing', and it keeps
        the call alive while the SIP side is dialed)."""
        if self._call_id is None:
            return
        try:
            await self._sig._client.invoke(functions.phone.ReceivedCall(
                peer=types.InputPhoneCall(id=self._call_id, access_hash=self._access_hash),
            ))
        except Exception as e:  # noqa: BLE001
            log.debug("receivedCall failed: %s", e)

    async def accept_call(self, g_b: bytes, protocol) -> None:
        """Send phone.acceptCall with our g_b. Arms the established waiter (the
        caller then confirms, arriving as an updatePhoneCall(phoneCall))."""
        if self._call_id is None:
            raise RuntimeError("no incoming call to accept")
        loop = asyncio.get_running_loop()
        self._established = loop.create_future()
        await self._sig._client.invoke(functions.phone.AcceptCall(
            peer=types.InputPhoneCall(id=self._call_id, access_hash=self._access_hash),
            g_b=g_b,
            protocol=_protocol_tl(protocol),
        ))
        log.info("phone.acceptCall sent for %s", self._call_id)

    async def wait_established(self, timeout: float):
        """Block until the caller confirms (returns the established PhoneCall:
        g_a_or_b, key_fingerprint, connections, protocol, p2p_allowed) or the
        call is discarded."""
        assert self._established is not None and self._discarded is not None
        done, _ = await asyncio.wait(
            {self._established, self._discarded},
            timeout=timeout, return_when=asyncio.FIRST_COMPLETED,
        )
        if not done:
            raise CallDiscardedError("timeout waiting for caller to confirm")
        fut = done.pop()
        if fut is self._discarded:
            raise CallDiscardedError(self._discarded.result())
        return self._established.result()

    async def discard(self) -> None:
        if self._call_id is None:
            return
        call_id, access_hash = self._call_id, self._access_hash
        self._forget()
        self._accepted = self._established = self._discarded = None
        await self._sig._discard_by_id(call_id, access_hash)

    async def _handle_update(self, update) -> None:
        """Process an update that belongs to this call."""
        if self._call_id is None:
            return
        if isinstance(update, types.UpdatePhoneCallSignalingData):
            if not self._sig_in_logged:
                self._sig_in_logged = True
                log.debug("recv updatePhoneCallSignalingData (first, %d bytes)", len(update.data))
            await self._on_signaling_in(update.data)
            return
        pc = update.phone_call
        if isinstance(pc, types.PhoneCallWaiting):
            # receive_date is set once a device of the callee got the call.
            if getattr(pc, "receive_date", None) and not self._ringing_logged:
                self._ringing_logged = True
                log.info("TG call %s is ringing at the callee", self._call_id)
        elif isinstance(pc, types.PhoneCallAccepted):
            if self._accepted and not self._accepted.done():
                self._accepted.set_result(pc.g_b)
        elif isinstance(pc, types.PhoneCall):
            # Established: the caller confirmed our acceptCall (incoming/TG→SIP).
            if self._established is not None and not self._established.done():
                self._established.set_result(pc)
        elif isinstance(pc, types.PhoneCallDiscarded):
            reason = type(pc.reason).__name__ if pc.reason else "unknown"
            # If a setup waiter (wait_accepted / wait_established) is pending, let
            # it surface the discard; otherwise the call was live → it's a hangup.
            pending = ((self._accepted is not None and not self._accepted.done())
                       or (self._established is not None and not self._established.done()))
            if pending and self._discarded is not None and not self._discarded.done():
                self._discarded.set_result(reason)
            else:
                log.info("remote discarded call %s (%s)", self._call_id, reason)
                self._forget()
                await self._on_remote_hangup()


class TelegramSignaling:
    """One signaling session. Wraps a Pyrogram Client and routes call updates
    to the :class:`TgCall` they belong to."""

    def __init__(self, cfg: TelegramConfig):
        self._cfg = cfg
        self._client = Client(
            name=cfg.session_name,
            api_id=cfg.api_id,
            api_hash=cfg.api_hash,
            workdir=str(cfg.session_dir),
            no_updates=False,
        )
        self._calls: dict[int, TgCall] = {}
        self._requests_in_flight = 0
        self._early_updates: dict[int, list] = {}  # call id → updates before its RPC reply
        self._late_discards: set[asyncio.Task] = set()
        self._on_incoming_call = None
        self._peer_cache: dict[str, types.InputUser] = {}

    async def start(self) -> None:
        await self._client.start()
        self._client.add_handler(RawUpdateHandler(self._on_update))
        me = await self._client.get_me()
        log.info("telegram signed in as %s (id=%s)", me.username or me.phone_number, me.id)

    async def stop(self) -> None:
        if self._late_discards:
            _, pending = await asyncio.wait(self._late_discards.copy(), timeout=_CANCEL_GRACE_S)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        await self._client.stop()

    def set_incoming_call_callback(self, cb) -> None:
        """cb(IncomingTgCall) — async; fired when someone calls us (TG→SIP)."""
        self._on_incoming_call = cb

    def new_call(self, on_signaling_in, on_remote_hangup) -> TgCall:
        """An outgoing call; place it with :meth:`TgCall.request_call`."""
        return TgCall(self, on_signaling_in, on_remote_hangup)

    def adopt_incoming(self, incoming: IncomingTgCall, on_signaling_in,
                       on_remote_hangup) -> TgCall:
        """Track an inbound call and arm its discard waiter. Call this once the
        gateway commits to handling it (before ringing SIP), so a caller cancel
        during SIP ringing is noticed."""
        call = TgCall(self, on_signaling_in, on_remote_hangup)
        call._discarded = asyncio.get_running_loop().create_future()
        self._register(call, incoming.call_id, incoming.access_hash)
        return call

    def _register(self, call: TgCall, call_id: int, access_hash: int) -> list:
        """Route updates for call_id to call; returns those that came early."""
        call._call_id, call._access_hash = call_id, access_hash
        self._calls[call_id] = call
        return self._early_updates.pop(call_id, [])

    async def send_text(self, user_id: int, text: str) -> None:
        try:
            await self._client.send_message(user_id, text)
        except Exception as e:  # noqa: BLE001
            log.warning("send_message failed: %s", e)

    async def get_dh_config(self) -> tuple[int, bytes, bytes]:
        dh = await self._client.invoke(
            functions.messages.GetDhConfig(version=0, random_length=256)
        )
        if not isinstance(dh, types.messages.DhConfig):
            raise RuntimeError(f"unexpected DhConfig response: {type(dh).__name__}")
        return dh.g, dh.p, dh.random

    async def resolve_target(self, target) -> tuple[int, "types.InputUser"]:
        """Resolve a call target to (user_id, InputUser). Accepts an int TG user
        id, a '+<digits>' phone number (looked up / imported as a contact), or a
        '@username'. Results are cached for the session."""
        key = str(target).strip()
        if key in self._peer_cache:
            iu = self._peer_cache[key]
            return iu.user_id, iu

        if isinstance(target, str) and re.fullmatch(r"\+\d{5,15}", key):
            iu = await self._resolve_phone(key)
        else:
            peer = await self._client.resolve_peer(target)  # int id or @username
            if not isinstance(peer, types.InputPeerUser):
                raise RuntimeError(f"target {target!r} is not a user ({type(peer).__name__})")
            iu = types.InputUser(user_id=peer.user_id, access_hash=peer.access_hash)

        self._peer_cache[key] = iu
        return iu.user_id, iu

    async def _drop_contact(self, iu: "types.InputUser") -> None:
        try:
            await self._client.invoke(functions.contacts.DeleteContacts(id=[iu]))
        except Exception as e:  # noqa: BLE001
            log.debug("deleteContacts failed: %s", e)

    async def _resolve_phone(self, phone: str) -> "types.InputUser":
        """Find the Telegram user behind an E.164 number without leaving the
        gateway account's contact list changed."""
        digits = phone.lstrip("+")

        # 1. Already a contact? Use it as is: importing would rename it and the
        #    cleanup below would delete it. Only our own leftovers get removed.
        contacts = await self._client.invoke(functions.contacts.GetContacts(hash=0))
        for u in getattr(contacts, "users", []):
            if isinstance(u, types.User) and u.phone == digits:
                iu = types.InputUser(user_id=u.id, access_hash=u.access_hash)
                if _is_import_leftover(u):
                    log.info("removing leftover %r contact for %s", _IMPORT_NAME, phone)
                    await self._drop_contact(iu)
                log.info("resolved %s → user %s (existing contact)", phone, u.id)
                return iu

        # 2. contacts.resolvePhone: a read-only lookup, touches no contacts.
        try:
            resolved = await self._client.invoke(
                functions.contacts.ResolvePhone(phone=digits))
            for u in resolved.users:
                if isinstance(u, types.User) and u.access_hash is not None:
                    log.info("resolved %s → user %s (resolvePhone)", phone, u.id)
                    return types.InputUser(user_id=u.id, access_hash=u.access_hash)
        except Exception as e:  # noqa: BLE001
            log.debug("resolvePhone %s failed (%s); trying contact import", phone, e)

        # 3. Import the number to discover the user, then delete the temporary
        #    contact: while it sits in our list, Telegram substitutes the import
        #    name into User objects, poisoning X-TG-FirstName/LastName.
        imported = await self._client.invoke(
            functions.contacts.ImportContacts(
                contacts=[types.InputPhoneContact(
                    client_id=random.getrandbits(63),
                    phone=phone, first_name=_IMPORT_NAME, last_name="",
                )]
            )
        )
        for u in imported.users:
            iu = types.InputUser(user_id=u.id, access_hash=u.access_hash)
            await self._drop_contact(iu)
            log.info("resolved %s → user %s (temporary contact import)", phone, u.id)
            return iu
        raise RuntimeError(f"phone {phone} is not a Telegram user")

    async def _discard_pending(self, pending: asyncio.Task) -> None:
        try:
            result = await pending
        except Exception as exc:
            log.warning("cancelled requestCall has no result: %s", type(exc).__name__)
            return
        await self._discard_by_id(result.phone_call.id, result.phone_call.access_hash)

    async def discard_incoming(self, call: "IncomingTgCall", busy: bool = False) -> None:
        """Decline an inbound call we won't handle (busy / not whitelisted),
        without touching the active-call state."""
        reason = types.PhoneCallDiscardReasonBusy() if busy \
            else types.PhoneCallDiscardReasonHangup()
        try:
            await self._client.invoke(functions.phone.DiscardCall(
                peer=types.InputPhoneCall(id=call.call_id, access_hash=call.access_hash),
                duration=0, reason=reason, connection_id=0,
            ))
            log.info("declined inbound TG call %s (busy=%s)", call.call_id, busy)
        except Exception as e:  # noqa: BLE001
            log.warning("discard_incoming failed: %s", e)

    async def username_of(self, user_id: int) -> Optional[str]:
        """Return '@username' for a user id (for route matching), or None."""
        try:
            u = await self._client.get_users(user_id)
            return f"@{u.username}" if getattr(u, "username", None) else None
        except Exception as e:  # noqa: BLE001
            log.debug("username_of(%s) failed: %s", user_id, e)
            return None

    async def _discard_by_id(self, call_id: int, access_hash: int) -> None:
        try:
            await self._client.invoke(
                functions.phone.DiscardCall(
                    peer=types.InputPhoneCall(id=call_id, access_hash=access_hash),
                    duration=0,
                    reason=types.PhoneCallDiscardReasonHangup(),
                    connection_id=0,
                )
            )
            log.info("phone.discardCall sent for %s", call_id)
        except Exception as e:  # noqa: BLE001
            log.warning("discardCall failed: %s", e)

    async def _on_update(self, _client, update, _users, _chats) -> None:
        if isinstance(update, types.UpdatePhoneCallSignalingData):
            await self._route_update(update.phone_call_id, update)
            return
        if not isinstance(update, types.UpdatePhoneCall):
            return
        pc = update.phone_call
        if isinstance(pc, types.PhoneCallRequested):
            users = _users.values() if hasattr(_users, "values") else (_users or [])
            caller = next((u for u in users if getattr(u, "id", None) == pc.admin_id), None)
            if (caller is not None and _is_import_leftover(caller)
                    and getattr(caller, "access_hash", None) is not None):
                # Our own leftover import masks the caller's real name: remove it
                # and fetch the user again so this call already carries it.
                log.info("removing leftover %r contact for user %s", _IMPORT_NAME, caller.id)
                iu = types.InputUser(user_id=caller.id, access_hash=caller.access_hash)
                await self._drop_contact(iu)
                try:
                    fresh = await self._client.invoke(functions.users.GetUsers(id=[iu]))
                    caller = next((u for u in fresh if isinstance(u, types.User)), caller)
                except Exception as e:  # noqa: BLE001
                    log.debug("getUsers after contact cleanup failed: %s", e)
            incoming = IncomingTgCall(
                call_id=pc.id, access_hash=pc.access_hash, caller_id=pc.admin_id,
                g_a_hash=pc.g_a_hash, video=bool(getattr(pc, "video", False)),
                first_name=getattr(caller, "first_name", "") or "",
                last_name=getattr(caller, "last_name", "") or "",
                username=getattr(caller, "username", "") or "",
                phone=getattr(caller, "phone", "") or "",
            )
            log.info("incoming TG call from user %s (call_id=%s, video=%s)",
                     incoming.caller_id, incoming.call_id, incoming.video)
            if self._on_incoming_call:
                await self._on_incoming_call(incoming)
            return
        await self._route_update(pc.id, update)

    async def _route_update(self, call_id: int, update) -> None:
        call = self._calls.get(call_id)
        if call is not None:
            await call._handle_update(update)
        elif self._requests_in_flight:
            self._early_updates.setdefault(call_id, []).append(update)
