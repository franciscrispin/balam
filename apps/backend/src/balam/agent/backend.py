"""The :class:`AgentBackend` protocol both agent runtimes implement (ADR-0013).

One forum topic ↔ one agent session. The streamer drives a turn through
:meth:`AgentBackend.run_turn`, consuming the normalized :mod:`balam.agent.events`
stream and answering permission/question prompts via the reply methods. Two
implementations satisfy this contract:

* :class:`balam.agent.opencode_backend.OpenCodeBackend` — wraps the long-lived
  OpenCode server (HTTP/SSE); session config (permissions, MCP) is applied at
  session creation by the router, so ``run_turn`` mostly forwards the prompt.
* :class:`balam.agent.claude_sdk_backend.ClaudeSdkBackend` — drives the Claude
  Agent SDK with a fresh stateless ``query(resume=…)`` per turn, so *every* turn
  re-supplies the context's capabilities; that's why :class:`TurnRequest` carries
  the full context (``allowed_tools`` / ``additional_directories`` / ``mcp``), not
  just the prompt.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from balam.agent.events import AgentEvent, BackgroundTask
from balam.attachments import PromptFile


@dataclass
class FollowUp:
    """A message that arrived mid-turn, handed to a running turn's follow-up
    channel for a streaming-input backend to fold into the live session."""

    prompt: str
    files: list[PromptFile] = field(default_factory=list)
    #: Called (synchronously, once) when the channel hands this message on —
    #: :meth:`FollowUpChannel.take` forwarding it to the agent, or
    #: :meth:`FollowUpChannel.drain` handing it back to run as the next turn.
    #: The bot uses it to lift the "seen, not yet read" reaction. Must not raise
    #: or await: it runs inside the channel's atomic take/close block.
    on_taken: Callable[[], None] | None = field(default=None, repr=False, compare=False)

    def mark_taken(self) -> None:
        callback, self.on_taken = self.on_taken, None
        if callback is not None:
            try:
                callback()
            except Exception:
                logging.getLogger(__name__).debug("follow-up on_taken failed", exc_info=True)


class FollowUpChannel:
    """Race-free hand-off of mid-turn messages from the bot into a running turn
    (Claude Code-style follow-ups, ADR-0013).

    The bot ``offer``s a message; the backend ``take``s pending messages and
    ``close``s the channel when the turn goes idle. All three are synchronous,
    single-block operations, so under the event loop's cooperative scheduling (no
    ``await`` inside) they never interleave: a message is either accepted into the
    live turn or bounced (``offer`` → ``False``) once the backend has closed,
    never both. A bounced message falls back to the bot's normal turn queue and
    runs as the next turn.

    The backend takes from two places (ADR-0017). At a step boundary it takes
    one, atomically deciding "forward next vs close". While the turn is *held*
    open for background work no step boundary is coming — the model has already
    answered — so it also waits on :meth:`wait` and forwards as soon as a message
    lands. Without that second path a message offered during a hold sits here
    until a background task happens to finish.

    Accepted is not delivered: a turn can end (hold timeout, error) with messages
    still pending. :meth:`drain` hands those back so the bot can re-queue them
    rather than lose what it already acknowledged.

    Deliberately not an ``asyncio.Queue``: the backend must be the *only*
    consumer, and both of its take paths must be able to decide "forward vs
    close" without an ``await`` in the middle. A queue whose items are
    ``get()``-en by a separate input-stream task would drain behind the backend's
    back and reopen the very race this closes.
    """

    def __init__(self) -> None:
        self._pending: deque[FollowUp] = deque()
        self._closed = False
        # Set whenever something is waiting (or the channel closed), so a held
        # turn can await an arrival instead of polling. Constructed without a
        # running loop on purpose — asyncio.Event has had no loop affinity since
        # 3.10, and the channel is built by the bot before the turn task starts.
        self._arrival = asyncio.Event()

    def offer(self, follow_up: FollowUp) -> bool:
        """Bot side: hand a mid-turn message to the running turn. Returns
        ``False`` if the turn is already closing (the caller must fall back to
        the normal turn queue). Never awaits — safe against ``take``/``close``."""
        if self._closed:
            return False
        self._pending.append(follow_up)
        self._arrival.set()
        return True

    def take(self) -> FollowUp | None:
        """Backend side: pop the next pending follow-up, or ``None`` if none is
        waiting. Never awaits."""
        if not self._pending:
            self._arrival.clear()
            return None
        follow_up = self._pending.popleft()
        if not self._pending:
            self._arrival.clear()
        follow_up.mark_taken()
        return follow_up

    async def wait(self) -> None:
        """Backend side: block until a follow-up is pending or the channel closes.

        Returning does not guarantee a message — :meth:`take` may still find the
        queue empty (the closing wake-up carries none), so callers must re-check.
        """
        await self._arrival.wait()

    def drain(self) -> list[FollowUp]:
        """Take every still-pending follow-up at once, for a caller that is
        giving up on delivering them into this turn."""
        pending = list(self._pending)
        self._pending.clear()
        self._arrival.clear()
        for follow_up in pending:
            follow_up.mark_taken()
        return pending

    def close(self) -> None:
        """Backend side: refuse further offers (the turn is ending). Never
        awaits, so the ``take``-empty → ``close`` decision is one atomic block.
        Wakes any :meth:`wait` so a held turn's waiter can unwind."""
        self._closed = True
        self._arrival.set()

    @property
    def closed(self) -> bool:
        return self._closed


@dataclass
class TurnRequest:
    """Everything a backend needs to run one turn of a topic's session.

    ``session_id`` is ``None`` for a session's first turn on a backend that mints
    the id lazily (the SDK); the real id arrives as a
    :class:`~balam.agent.events.SessionStarted` event.

    The context-capability fields (``allowed_tools`` / ``additional_directories``
    / ``mcp``) and the per-topic identity (``chat_id`` / ``thread_id``, used to
    bind the ``send_file`` tool) let a stateless backend configure each ``query``;
    the OpenCode backend ignores them here because the router already applied them
    at session creation.
    """

    directory: str
    prompt: str
    session_id: str | None = None
    provider: str | None = None
    model: str | None = None
    effort: str | None = None
    files: list[PromptFile] | None = None
    allowed_tools: list[str] = field(default_factory=list)
    additional_directories: list[str] = field(default_factory=list)
    mcp: dict[str, Any] = field(default_factory=dict)
    chat_id: int | None = None
    thread_id: int | None = None
    #: Channel for messages that arrive mid-turn (Claude Code-style). Only a
    #: streaming-input backend (``supports_streaming_input``) drains it — folding
    #: each :class:`FollowUp` into the live session so the agent picks it up at
    #: its next step. ``None`` means the turn accepts no mid-turn input.
    follow_ups: FollowUpChannel | None = None


@runtime_checkable
class AgentBackend(Protocol):
    """A coding-agent runtime Balam can drive (OpenCode or the Claude Agent SDK)."""

    #: Whether the backend can fold a message that arrives mid-turn into the
    #: running turn's live session (``TurnRequest.follow_ups``). The SDK backend
    #: holds its stdin channel open for the whole turn, so it can; OpenCode runs
    #: one prompt per session (ADR-0009), so the bot queues instead.
    supports_streaming_input: bool = False

    async def wait_for_ready(self) -> None:
        """Block until the backend can serve traffic (or raise on misconfig)."""
        ...

    async def aclose(self) -> None:
        """Release any held resources (HTTP clients, subprocesses)."""
        ...

    async def session_exists(self, session_id: str, *, directory: str) -> bool:
        """Whether a previously mapped session is still resumable. A ``False``
        tells the router to recreate the session rather than drop the message."""
        ...

    def run_turn(self, turn: TurnRequest) -> AsyncIterator[AgentEvent]:
        """Run one turn, yielding the normalized event stream.

        The backend subscribes/streams and prompts internally; consuming the
        iterator to exhaustion (or breaking out of it) ends the turn. Permission
        and question prompts surface as events and are answered out-of-band via
        the reply methods below while iteration continues.
        """
        ...

    async def reply_permission(
        self,
        request_id: str,
        *,
        allow: bool,
        message: str | None = None,
        directory: str | None = None,
    ) -> None:
        """Answer a :class:`~balam.agent.events.PermissionRequested`. ``allow``
        runs the call; otherwise it is rejected with an optional ``message`` for
        the agent. Best-effort — a failure must never tear the turn down."""
        ...

    async def reply_question(
        self, request_id: str, answers: list[list[str]], *, directory: str | None = None
    ) -> None:
        """Answer a :class:`~balam.agent.events.QuestionAsked` (one list of
        selected option labels per question)."""
        ...

    async def reject_question(self, request_id: str, *, directory: str | None = None) -> None:
        """Reject a :class:`~balam.agent.events.QuestionAsked`."""
        ...

    async def abort(self, session_id: str, *, directory: str) -> None:
        """Cancel the turn running in ``session_id`` (best-effort)."""
        ...

    def background_tasks(self, chat_id: int, thread_id: int | None) -> tuple[BackgroundTask, ...]:
        """What the topic's turn currently has running in the background.

        Empty when the topic has no turn, or on a backend with no background-task
        concept (OpenCode). Synchronous and read-only: ``/tasks`` reads the live
        set the running turn keeps updated, so it must not have to interrupt it.
        """
        ...
