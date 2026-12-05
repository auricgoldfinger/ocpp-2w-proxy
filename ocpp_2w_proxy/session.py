"""One connected charger: relays between it, the primary backend and the secondary backends.

Routing rules (OCPP 1.6J):
  charger Call         -> primary (its reply goes back to the charger)
                        -> every secondary whose forward_actions include it
                           (their replies are kept by the proxy)
  backend Call         -> policy -> charger with a proxy-unique id, or answered by the proxy
  charger CallResult/  -> the backend that issued the command, with its original id
           CallError
  charger Call of an   -> no backend; the proxy answers the charger "Invalid" itself
  unauthorized idTag      (withheld_calls)
  secondary remote     -> forwarded as a resume with the stopped session's idTag, when the
  start after its own     policy has resume_own_stops (session_resume); otherwise policy
  remote stop
The session lives as long as the charger is connected. Secondary backends reconnect
independently. The charger mirrors the primary's availability: a call that needs the
primary's own answer and cannot get one closes the charger connection, so the charger
goes offline and keeps and resends the message by its own OCPP offline rules.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from functools import partial
from typing import Any

from websockets.asyncio.server import ServerConnection
from websockets.exceptions import ConnectionClosed

from .backend_link import CONNECT_ERRORS, BackendUnavailable
from .charger_auth import ChargerIdentity
from .charger_context import ChargerContext
from .command_router import CommandRouter, ReplyTarget, RoutedReply
from .config import Config
from .debug_target import ChargerGone, CommandTimeout, FutureReplyTarget
from .ocpp import (
    Call,
    CallError,
    CallResult,
    Message,
    ProtocolError,
    Reply,
    new_message_id,
    now_iso,
    parse,
    protocol_error_reply,
    serialize,
    substitute_reply,
)
from .policy import CANNED_ANSWERS, answer_reason, canned_answer
from .primary_channel import PrimaryUnavailable
from .primary_outage import outlast_grace
from .reasons import Reason
from .secondary_channel import SecondaryChannel
from .traffic_log import CHARGER
from .withheld_calls import Withheld, withhold

logger = logging.getLogger(__name__)

CLOSE_PRIMARY_UNAVAILABLE = 1011
# A normal session end (charger gone, replaced, or proxy shutting down): not an error.
SESSION_ENDED = 1001

Translate = Callable[[Call], Call | None]
Decide = Callable[[Call], Call | Reply]


@dataclass(frozen=True)
class CommandReply:
    """The outcome of send_command: what went out, what came back (both with the wire id)."""

    sent: Call
    reply: Reply
    latency_ms: int


class ChargerSession:
    def __init__(
        self,
        ws: ServerConnection,
        identity: ChargerIdentity,
        config: Config,
        charger: ChargerContext,
    ):
        self._ws = ws
        self._identity = identity
        self._config = config
        self._primary = charger.primary
        self.charger_id = identity.charger.id
        self._traffic = charger.traffic
        self._transactions = charger.transactions
        self._resumes = charger.resumes
        self._secondaries = dict(charger.secondaries)
        self._router = CommandRouter(charger.traffic)
        self._relays: set[asyncio.Task] = set()
        self._debug_targets: set[FutureReplyTarget] = set()
        self.connected_since = now_iso()
        address = ws.remote_address
        self.remote = f"{address[0]}:{address[1]}" if address else None

    async def run(self) -> None:
        self._traffic.link_changed(CHARGER, True)
        try:
            await self._serve()
        finally:
            self._traffic.link_changed(CHARGER, False)

    async def _serve(self) -> None:
        try:
            token = await self._primary.attach(self._identity, self._on_primary_call)
        except CONNECT_ERRORS as exc:
            logger.error("%s primary backend unavailable (%s); closing charger connection", self.charger_id, exc)
            await self._close_primary_unavailable()
            return

        # The secondary channels are owned by the charger context; this session only
        # hooks its command routing into them.
        secondary_tokens = {
            name: channel.attach(self._identity, partial(self._on_secondary_call, channel))
            for name, channel in self._secondaries.items()
        }
        reader = asyncio.create_task(self._read_charger(), name="charger")
        outage = asyncio.create_task(outlast_grace(self._primary, self._config.primary.outage_grace), name="outage")
        essential = {reader, outage}
        try:
            await asyncio.wait(essential, return_when=asyncio.FIRST_COMPLETED)
            if outage.done():
                logger.warning(
                    "%s primary backend unavailable for over %ss; closing charger connection",
                    self.charger_id,
                    self._config.primary.outage_grace,
                )
                await self._close_primary_unavailable()
            else:
                logger.info("%s charger disconnected; ending session", self.charger_id)
        finally:
            for target in self._debug_targets:
                target.fail(ChargerGone())
            tasks = essential | self._relays
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for name, secondary_token in secondary_tokens.items():
                self._secondaries[name].detach(secondary_token)
            self._primary.detach(token)
            await self._ws.close(SESSION_ENDED, "proxy session ended")

    # --- charger -> backends --------------------------------------------------------------

    async def _read_charger(self) -> None:
        try:
            async for text in self._ws:
                try:
                    message = parse(text)
                except ProtocolError as exc:
                    # Answer the malformed frame with a ProtocolError CallError so the
                    # charger stops waiting for an answer it will never get.
                    logger.warning("%s charger sent a malformed frame (%s)", self.charger_id, exc)
                    if (error := protocol_error_reply(exc)) is not None:
                        await self._send_to_charger(error)
                    elif (substitute := substitute_reply(exc)) is not None:
                        # The backend that issued the command must not wait for it forever.
                        await self._route_malformed_reply(substitute, exc)
                    continue
                self._traffic.received(CHARGER, message)
                if isinstance(message, Call):
                    self._spawn(self._relay_charger_call(message))
                else:
                    await self._route_charger_reply(message)
        except ConnectionClosed as exc:
            logger.info("%s charger disconnected: %s", self.charger_id, exc)

    def _spawn(self, coroutine: Coroutine[Any, Any, None]) -> None:
        # Relays run concurrently so the charger's replies to backend commands keep flowing
        # while a call waits for the primary's answer.
        task = asyncio.create_task(coroutine)
        self._relays.add(task)
        task.add_done_callback(self._relay_finished)

    def _relay_finished(self, task: asyncio.Task) -> None:
        self._relays.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.error("%s relaying a charger call failed", self.charger_id, exc_info=task.exception())

    async def _relay_charger_call(self, call: Call) -> None:
        if call.action == "StatusNotification":
            self._resumes.status_changed(call)
        if (withheld := withhold(call, self._transactions)) is not None:
            await self._relay_withheld(call, withheld)
            return
        try:
            if call.action == "StartTransaction":
                await self._relay_start_transaction(call)
                return
            for channel in self._secondaries.values():
                channel.submit(call)
            reply = await self._primary.call(call, self._config.primary.call_timeout)
            await self._send_to_charger(reply)
        except PrimaryUnavailable as exc:
            # Unanswered, the charger keeps the message and resends it once back online
            # (OCPP 1.6 section 3.7); a substitute answer would make it act on a guess.
            logger.warning("%s %s; closing charger connection", self.charger_id, exc)
            self._traffic.decided(self._primary.name, call, Reason.PRIMARY_UNAVAILABLE_CLOSE)
            await self._close_primary_unavailable()

    async def _relay_withheld(self, call: Call, withheld: Withheld) -> None:
        """An unauthorized idTag's call: no backend sees it, so none can accept or start it."""
        logger.info("%s %s of an unauthorized idTag withheld from every backend", self.charger_id, call.action)
        self._traffic.decided(self._primary.name, call, Reason.WITHHELD_UNAUTHORIZED)
        for channel in self._secondaries.values():
            if channel.forwards(call.action):
                self._traffic.decided(channel.name, call, Reason.WITHHELD_UNAUTHORIZED)
        await self._send_to_charger(withheld.reply)

    async def _close_primary_unavailable(self) -> None:
        await self._ws.close(CLOSE_PRIMARY_UNAVAILABLE, "primary backend unavailable")

    async def _relay_start_transaction(self, call: Call) -> None:
        """A start goes to the primary first and only then to the secondaries.

        The secondaries may only open their sessions for a transaction the primary
        confirmed: its transactionId is the one the charger will use. A start the
        primary refused (or answered while unavailable) would otherwise leave a
        phantom session in every secondary, and the charger's retry would open yet
        another one per attempt (UC-003 step 3).
        """
        reply = await self._primary.call(call, self._config.primary.call_timeout)
        transaction_id = reply.payload.get("transactionId") if isinstance(reply, CallResult) else None
        # Not the charger's message id: chargers restart their ids after a reboot, and the
        # records kept under this reference outlive the session.
        start_ref = new_message_id()
        if isinstance(transaction_id, int):
            # Record the primary's answer first: each secondary's own answer links
            # through it, however long it takes to arrive.
            self._transactions.primary_started(start_ref, transaction_id)
            for channel in self._secondaries.values():
                channel.submit(call, start_ref=start_ref)
        else:
            self._transactions.primary_start_failed(start_ref)
            for channel in self._secondaries.values():
                if channel.forwards(call.action):
                    self._traffic.decided(channel.name, call, Reason.START_NOT_CONFIRMED)
        self._resumes.start_answered(call, reply)
        await self._send_to_charger(reply)

    async def _route_charger_reply(self, reply: Reply) -> None:
        if (routed := self._take_charger_reply(reply)) is not None:
            await self._return_reply(routed)

    async def _route_malformed_reply(self, substitute: Reply, error: ProtocolError) -> None:
        if (routed := self._take_charger_reply(substitute)) is not None:
            self._traffic.decided(CHARGER, routed.sent, Reason.MALFORMED_FRAME, error)
            await self._return_reply(routed)

    def _take_charger_reply(self, reply: Reply) -> RoutedReply | None:
        routed = self._router.take(reply)
        if routed is None:
            logger.warning("%s charger replied to unknown message id %s; ignored", self.charger_id, reply.id)
        return routed

    async def _return_reply(self, routed: RoutedReply) -> None:
        self._resumes.command_answered(routed.target.name, routed.sent, routed.reply)
        try:
            await routed.target.reply(routed.reply)
        except BackendUnavailable:
            logger.warning(
                "%s %s backend gone; reply to %s dropped", self.charger_id, routed.target.name, routed.sent.action
            )
            self._traffic.decided(routed.target.name, routed.sent, Reason.BACKEND_GONE_REPLY_LOST)

    # --- backends -> charger --------------------------------------------------------------

    async def _on_primary_call(self, call: Call) -> None:
        await self._handle_backend_call(self._primary, self._config.primary.policy.decide, _unchanged, call)

    async def _on_secondary_call(self, channel: SecondaryChannel, call: Call) -> None:
        translate = partial(self._transactions.rewrite_for_charger, backend_name=channel.name)
        await self._handle_backend_call(channel, partial(self._secondary_decision, channel), translate, call)

    def _secondary_decision(self, channel: SecondaryChannel, call: Call) -> Call | Reply:
        """The policy's decision, unless the call resumes a session this backend stopped."""
        if channel.policy.resume_own_stops and (resumed := self._resumes.resume(call, channel.name)) is not None:
            self._traffic.decided(channel.name, call, Reason.RESUMED)
            return resumed
        return channel.policy.decide(call)

    async def _handle_backend_call(self, origin: ReplyTarget, decide: Decide, translate: Translate, call: Call) -> None:
        decision = decide(call)
        if isinstance(decision, Call):
            translated = translate(decision)
            if translated is None:
                logger.warning(
                    "%s %s from %s refers to an unknown transaction", self.charger_id, call.action, origin.name
                )
                self._traffic.decided(origin.name, call, Reason.UNKNOWN_TRANSACTION)
                decision = _rejection(call)
            else:
                outbound = self._router.outbound(origin, translated)
                if await self._send_to_charger(outbound):
                    return
                # The charger's socket closed under us: tell the backend now rather than
                # leaving it to wait out its own timeout.
                self._router.discard(outbound.id)
                self._traffic.decided(CHARGER, outbound, Reason.CHARGER_DISCONNECTED)
                decision = CallError(call.id, "GenericError", "charger is disconnected")
        else:
            logger.info("%s %s from %s answered by proxy (policy)", self.charger_id, call.action, origin.name)
            self._traffic.decided(origin.name, call, answer_reason(decision))
        await origin.reply(decision)

    async def send_command(self, action: str, payload: dict, timeout: float) -> CommandReply:
        """Send a Call of our own to the charger, bypassing policy, and wait for its answer.

        Raises ChargerGone if the socket is or goes away, CommandTimeout if no answer comes in time.
        """
        target = FutureReplyTarget()
        sent = self._router.outbound(target, Call(new_message_id(), action, payload))
        self._debug_targets.add(target)
        started = time.monotonic()
        self._traffic.decided(CHARGER, sent, Reason.DEBUG_COMMAND)
        try:
            if not await self._send_to_charger(sent):
                raise ChargerGone
            reply = await target.wait(timeout)
        except ChargerGone:
            self._traffic.decided(CHARGER, sent, Reason.CHARGER_DISCONNECTED)
            raise
        except TimeoutError:
            self._traffic.decided(CHARGER, sent, Reason.CHARGER_NO_REPLY)
            raise CommandTimeout(sent) from None
        finally:
            self._debug_targets.discard(target)
            self._router.discard(sent.id)
        return CommandReply(sent, reply.with_id(sent.id), round((time.monotonic() - started) * 1000))

    async def _send_to_charger(self, message: Message) -> bool:
        """True if the message was handed to the charger's socket."""
        self._traffic.sent(CHARGER, message)
        try:
            await self._ws.send(serialize(message))
        except ConnectionClosed:
            logger.warning("%s charger gone; message %s dropped", self.charger_id, message.id)
            return False
        return True


def _unchanged(call: Call) -> Call:
    return call


def _rejection(call: Call) -> Reply:
    if call.action in CANNED_ANSWERS:
        return canned_answer(call)
    return CallError(call.id, "GenericError", "rejected by proxy")
