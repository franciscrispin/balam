"""Interactive tool approval: the directory-boundary decision plus the registry
that bridges OpenCode permission requests to Telegram inline keyboards (ADR-0012,
adapted from the open-shrimp reference).

OpenCode is configured (see :data:`balam.opencode.ASK_ALL_PERMISSIONS`) to raise
a ``permission.asked`` SSE event before each tool call. The streamer runs
:func:`decide` on it and either replies to OpenCode directly (auto-allow) or
sends an inline keyboard and awaits the user's choice via :class:`PendingApprovals`.

Decisions key on OpenCode's **permission category** (the event's ``permission``
field — ``read``, ``edit``, ``bash``, …), not on tool names: OpenCode owns that
taxonomy, and the ``edit`` category covers *every* file mutation (edit, write,
and the multi-file ``apply_patch``), so we can't miss a mutating tool. Target
paths come from the request itself (``metadata`` for edits — authoritative for
apply_patch — and the tool input for reads).

This is the **boundary** half of the hybrid model: reads inside the workspace
auto-allow; mutations inside it auto-allow only once the user has chosen "accept
all edits" for the session; everything else — out-of-scope paths, Bash, network,
unknown categories — prompts. The *opt-in* half (translating ``allowed_tools`` /
``additional_directories`` into native OpenCode ``allow`` rules) lives in
:mod:`balam.permissions`; tools pre-approved there never reach this layer. Human
approval is the backstop for everything else.

That backstop assumes a human. A **scheduled** turn (ADR-0016) has none, and the
prompt has no timeout, so :func:`decide` takes an ``unattended`` flag that turns
every would-be prompt into a hard :attr:`Verdict.DENY` instead of a wait nobody
will ever end.
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum, StrEnum
from typing import TYPE_CHECKING, Any

from balam.agent_helper import resolve_fail_closed
from balam.tools import Permission

if TYPE_CHECKING:
    from balam.agent_host import AgentHost

logger = logging.getLogger(__name__)

#: Resolves a path for the boundary check; ``None`` means "could not be
#: resolved safely", which never counts as inside a directory.
Resolver = Callable[[str], str | None]

#: We classify a permission request by OpenCode's own **permission category** (the
#: ``permission`` field on the ``permission.asked`` event), *not* by tool name.
#: This is the authoritative axis: OpenCode maps every tool to one of these
#: categories (see :class:`balam.tools.Permission`), and crucially the
#: ``edit`` category covers *all* file mutations — the ``edit`` and ``write``
#: tools and the multi-file ``apply_patch`` — so we can't miss a mutating tool the
#: way a hand-maintained tool-name set does (verified live; see
#: ``docs/balam-tier1-implementation-plan.md``).

#: The single category covering edit/write/apply_patch — offers "accept all edits".
EDIT_CATEGORY = Permission.EDIT

#: Read-only categories Balam auto-allows inside the workspace.
READ_CATEGORIES = frozenset(
    {Permission.READ, Permission.GLOB, Permission.GREP, Permission.LIST, Permission.LSP}
)


def is_edit(category: str) -> bool:
    """Whether a permission category is a file mutation (so the prompt should
    offer "accept all edits")."""
    return category == EDIT_CATEGORY


def is_within(
    path: str, directories: list[str], *, resolve: Resolver = resolve_fail_closed
) -> bool:
    """True if *path* resolves inside any of *directories*.

    Resolves both sides with ``resolve`` (default
    :func:`~balam.agent_helper.resolve_fail_closed`) so symlinks and ``..`` can't
    escape the boundary, and guards against prefix false positives
    (``/home/user2`` is not within ``/home/user``) by requiring an exact match or
    a trailing separator. A side that does not resolve (``None``) is never inside
    anything: the check fails closed (ADR-0019 Part 0).
    """
    if not path:
        return False
    real = resolve(path)
    if real is None:
        return False
    for directory in directories:
        if not directory:
            continue
        real_dir = resolve(directory)
        if real_dir is None:
            continue
        if real == real_dir or real.startswith(real_dir + os.sep):
            return True
    return False


async def boundary_resolver(
    host: AgentHost | None,
    paths: list[str],
    allowed_dirs: list[str],
    cache: dict[str, str | None],
) -> Resolver:
    """The resolver :func:`decide` should use for one permission request.

    In process this is :func:`~balam.agent_helper.resolve_fail_closed`, run
    here, as before ADR-0019. Out of process the agent user resolves them
    through the helper in one batch: the request's paths, plus whichever
    ``allowed_dirs`` are not in ``cache`` yet (they are resolved once per turn).
    A helper error or timeout leaves every path of the batch unresolved — so
    the request asks, or is denied when unattended.
    """
    if host is None or host.in_process:
        return resolve_fail_closed
    wanted = list(dict.fromkeys([*paths, *(d for d in allowed_dirs if d and d not in cache)]))
    lookup: dict[str, str | None] = {}
    if wanted:
        try:
            lookup = await host.resolve_paths(wanted)
        except Exception as exc:
            logger.warning("could not resolve paths through the agent helper: %s", exc)
            lookup = {}
        else:
            for directory in allowed_dirs:
                if directory in lookup and lookup[directory] is not None:
                    cache[directory] = lookup[directory]

    def resolve(path: str) -> str | None:
        if path in lookup:
            return lookup[path]
        return cache.get(path)

    return resolve


class Verdict(Enum):
    """The outcome of :func:`decide`."""

    ALLOW = "allow"  # auto-approve without asking (reply "once")
    ASK = "ask"  # prompt the user with an inline keyboard
    DENY = "deny"  # refuse outright — nobody is watching to be asked (ADR-0016)


def _resolve(path: str, cwd: str | None) -> str:
    """Make a (possibly relative) path absolute against the workspace, so the
    boundary check resolves it against ``cwd`` — not the bot's process cwd."""
    return path if (os.path.isabs(path) or not cwd) else os.path.join(cwd, path)


def request_target_paths(
    category: str, metadata: dict[str, Any], tool_input: dict[str, Any], cwd: str | None
) -> list[str]:
    """The absolute paths a request touches, for the directory-boundary check.

    Prefers OpenCode's permission ``metadata`` — for an ``edit`` it lists every
    file in the (possibly multi-file ``apply_patch``) envelope as
    ``metadata["files"][i]["filePath"]``, which is authoritative and saves us
    re-parsing the patch. Reads fall back to the tool input's ``filePath`` /
    ``path`` (glob/grep/list default to the workspace). Returns ``[]`` when no
    path can be determined — the caller treats that as "ask", never auto-allow.
    """
    if category == EDIT_CATEGORY:
        files = metadata.get("files")
        if isinstance(files, list):
            paths = [
                f["filePath"]
                for f in files
                if isinstance(f, dict) and isinstance(f.get("filePath"), str)
            ]
            if paths:
                return [_resolve(p, cwd) for p in paths]
        filepath = metadata.get("filepath")
        if isinstance(filepath, str) and filepath:
            return [_resolve(filepath, cwd)]
        # Fall back to a plain edit/write tool input shape.
        file_path = tool_input.get("filePath")
        return [_resolve(str(file_path), cwd)] if file_path else []

    if category in READ_CATEGORIES:
        for key in ("filePath", "path"):
            value = tool_input.get(key)
            if value:
                return [_resolve(str(value), cwd)]
        # glob/grep/list without an explicit path run against the workspace.
        return [cwd] if cwd else []

    return []


def decide(
    category: str,
    target_paths: list[str],
    *,
    allowed_dirs: list[str],
    accept_all_edits: bool,
    unattended: bool = False,
    resolve: Resolver = resolve_fail_closed,
) -> Verdict:
    """The directory-boundary policy, keyed on OpenCode's permission *category*.

    Reads inside the workspace auto-allow; edits inside it auto-allow only once
    the user has chosen "accept all edits" for the session, and only when *every*
    target is in-workspace (one out-of-scope path still asks); Bash, network, and
    everything else always asks. ``target_paths`` are the absolute paths the
    request touches (see :func:`request_target_paths`).

    ``unattended`` marks a turn no human started — a scheduled run at 07:30
    (ADR-0016). There is nobody to tap the keyboard, and the prompt has no
    timeout, so every :attr:`Verdict.ASK` would park the turn forever and wedge
    the topic behind it. Such a turn keeps the in-workspace read and gets
    :attr:`Verdict.DENY` for everything else: the agent receives a refusal it can
    reason about and still finish, and the owner can read what it wanted and
    re-run it by hand.

    ``resolve`` turns each path into its real location, or ``None`` when that
    cannot be established (a component it may not read, a dangling link, a
    helper that failed): such a path is outside the workspace, so the request
    asks, or is denied when unattended.
    """
    #: A request we would normally hand to the user. With nobody watching, the
    #: only safe answer is "no" — see the ``unattended`` note above.
    blocked = Verdict.DENY if unattended else Verdict.ASK
    in_workspace = bool(target_paths) and all(
        is_within(p, allowed_dirs, resolve=resolve) for p in target_paths
    )

    if category in READ_CATEGORIES:
        if in_workspace:
            return Verdict.ALLOW
        return blocked

    if category == EDIT_CATEGORY:
        # Never auto-allow an edit unattended, even in-workspace: "accept all
        # edits" is a choice a human made for a session they were watching.
        if unattended:
            return Verdict.DENY
        if not accept_all_edits:
            return Verdict.ASK
        return Verdict.ALLOW if in_workspace else Verdict.ASK

    # Bash, network, subagents, unknown/MCP categories: always ask.
    return blocked


class Choice(StrEnum):
    """A user's answer to an approval prompt, carried in the callback token."""

    ALLOW = "allow"  # allow this one call (reply "once")
    ALL = "all"  # allow + auto-allow edits in-workspace for the session
    DENY = "deny"  # reject the call


@dataclass
class _Pending:
    future: asyncio.Future[Choice]
    session_id: str


class PendingApprovals:
    """App-level registry of outstanding approval prompts and per-session state.

    Maps a short callback token → an :class:`asyncio.Future` the callback handler
    resolves when the user taps a button, and tracks which sessions have switched
    into "accept all edits" so :func:`decide` can auto-allow in-workspace edits.
    Lives for the bot's lifetime (one instance in ``bot_data``) so the flag
    persists across turns within a session.
    """

    def __init__(self) -> None:
        self._pending: dict[str, _Pending] = {}
        self._accept_all_edits: set[str] = set()

    def is_accept_all_edits(self, session_id: str) -> bool:
        return session_id in self._accept_all_edits

    def register(self, session_id: str) -> tuple[str, asyncio.Future[Choice]]:
        """Create a pending prompt for ``session_id``; return its callback token
        and the future to await."""
        token = uuid.uuid4().hex[:16]
        future: asyncio.Future[Choice] = asyncio.get_event_loop().create_future()
        self._pending[token] = _Pending(future=future, session_id=session_id)
        return token, future

    def discard(self, token: str) -> None:
        """Forget a prompt once it has been resolved or abandoned."""
        self._pending.pop(token, None)

    def resolve(self, token: str, choice: Choice) -> bool:
        """Resolve a pending prompt from its callback token.

        Records the session's accept-all-edits flag when chosen. Returns ``False``
        if the token is unknown or already resolved (a stale/expired button).
        """
        pending = self._pending.get(token)
        if pending is None or pending.future.done():
            return False
        if choice is Choice.ALL:
            self._accept_all_edits.add(pending.session_id)
        pending.future.set_result(choice)
        return True


@dataclass
class _PendingQuestion:
    futures: list[asyncio.Future[list[str]]]
    labels: list[list[str]]
    multiples: list[bool]
    customs: list[bool]
    session_id: str
    chat_id: int | None = None
    thread_id: int | None = None
    awaiting_custom: set[int] = field(default_factory=set)
    selected: list[set[int]] = field(default_factory=list)
    custom_answers: list[list[str]] = field(default_factory=list)
    # The Telegram message id and rendered (MarkdownV2) prompt text of each
    # question, recorded once sent, so a typed custom answer can be shown back on
    # the original question message (replacing its "Reply with your answer" note).
    message_ids: list[int | None] = field(default_factory=list)
    texts: list[str | None] = field(default_factory=list)


@dataclass
class CustomAnswer:
    """The outcome of resolving a typed custom answer to a pending question.

    ``status`` is ``"resolved"`` (a single-select question is now answered) or
    ``"added"`` (a multi-select accumulated the answer; the keyboard stays open).
    ``message_id``/``text`` are the question message to edit and its base prompt
    text, populated only when the answer resolves the question and the message is
    known — so the caller can show the answer on the original question message."""

    status: str
    answer: str
    message_id: int | None = None
    text: str | None = None


class PendingQuestions:
    """Outstanding OpenCode question-tool prompts.

    OpenCode's ``question`` tool is not a permission approval. It emits a
    ``question.asked`` event and expects answers via ``/question/{id}/reply``.
    This registry lets Telegram inline button callbacks resolve each question's
    future while the streamer waits to reply to OpenCode.
    """

    def __init__(self) -> None:
        self._pending: dict[str, _PendingQuestion] = {}

    def register(
        self,
        session_id: str,
        questions: list[list[str]],
        *,
        multiples: list[bool] | None = None,
        customs: list[bool] | None = None,
        chat_id: int | None = None,
        thread_id: int | None = None,
    ) -> tuple[str, list[asyncio.Future[list[str]]]]:
        token = uuid.uuid4().hex[:16]
        futures = [asyncio.get_event_loop().create_future() for _ in questions]
        multiples = multiples or [False] * len(questions)
        customs = customs or [True] * len(questions)
        self._pending[token] = _PendingQuestion(
            futures=futures,
            labels=questions,
            multiples=multiples,
            customs=customs,
            session_id=session_id,
            chat_id=chat_id,
            thread_id=thread_id,
            selected=[set() for _ in questions],
            custom_answers=[[] for _ in questions],
            message_ids=[None for _ in questions],
            texts=[None for _ in questions],
        )
        return token, futures

    def set_message(
        self, token: str, question_index: int, message_id: int | None, text: str
    ) -> None:
        """Record the Telegram message a question was sent as, so a later typed
        answer can be shown back on it."""
        pending = self._pending.get(token)
        if pending is None or question_index < 0 or question_index >= len(pending.message_ids):
            return
        pending.message_ids[question_index] = message_id
        pending.texts[question_index] = text

    def discard(self, token: str) -> None:
        self._pending.pop(token, None)

    def resolve(self, token: str, question_index: int, option_index: int) -> bool:
        pending = self._pending.get(token)
        if pending is None:
            return False
        if question_index < 0 or question_index >= len(pending.futures):
            return False
        if pending.multiples[question_index]:
            return False
        labels = pending.labels[question_index]
        if option_index < 0 or option_index >= len(labels):
            return False
        future = pending.futures[question_index]
        if future.done():
            return False
        future.set_result([labels[option_index]])
        if all(f.done() for f in pending.futures):
            self.discard(token)
        return True

    def labels(self, token: str, question_index: int) -> list[str] | None:
        pending = self._pending.get(token)
        if pending is None or question_index < 0 or question_index >= len(pending.labels):
            return None
        return pending.labels[question_index]

    def is_multiple(self, token: str, question_index: int) -> bool:
        pending = self._pending.get(token)
        if pending is None or question_index < 0 or question_index >= len(pending.multiples):
            return False
        return pending.multiples[question_index]

    def allows_custom(self, token: str, question_index: int) -> bool:
        pending = self._pending.get(token)
        if pending is None or question_index < 0 or question_index >= len(pending.customs):
            return True
        return pending.customs[question_index]

    def selected_indexes(self, token: str, question_index: int) -> set[int] | None:
        pending = self._pending.get(token)
        if pending is None or question_index < 0 or question_index >= len(pending.selected):
            return None
        return set(pending.selected[question_index])

    def toggle(self, token: str, question_index: int, option_index: int) -> bool | None:
        pending = self._pending.get(token)
        if pending is None:
            return None
        if question_index < 0 or question_index >= len(pending.futures):
            return None
        if not pending.multiples[question_index] or pending.futures[question_index].done():
            return None
        labels = pending.labels[question_index]
        if option_index < 0 or option_index >= len(labels):
            return None
        selected = pending.selected[question_index]
        if option_index in selected:
            selected.remove(option_index)
            return False
        selected.add(option_index)
        return True

    def selected_answers(self, token: str, question_index: int) -> list[str] | None:
        """The labels (plus any typed custom answers) currently chosen for a
        multi-select question, in reply order. Read this before ``finish_multi``
        resolves and discards the token, so the outcome can be shown back."""
        pending = self._pending.get(token)
        if pending is None or question_index < 0 or question_index >= len(pending.selected):
            return None
        labels = pending.labels[question_index]
        selected = sorted(pending.selected[question_index])
        return [labels[index] for index in selected] + pending.custom_answers[question_index]

    def finish_multi(self, token: str, question_index: int) -> bool | None:
        pending = self._pending.get(token)
        if pending is None:
            return None
        if question_index < 0 or question_index >= len(pending.futures):
            return None
        if not pending.multiples[question_index]:
            return None
        future = pending.futures[question_index]
        if future.done():
            return None
        selected = sorted(pending.selected[question_index])
        custom_answers = pending.custom_answers[question_index]
        if not selected and not custom_answers:
            return False
        labels = pending.labels[question_index]
        future.set_result([labels[index] for index in selected] + custom_answers)
        if all(f.done() for f in pending.futures):
            self.discard(token)
        return True

    def await_custom(
        self, token: str, question_index: int, chat_id: int, thread_id: int | None
    ) -> bool:
        pending = self._pending.get(token)
        if pending is None:
            return False
        if pending.chat_id is not None and pending.chat_id != chat_id:
            return False
        if pending.thread_id != thread_id:
            return False
        if question_index < 0 or question_index >= len(pending.futures):
            return False
        if not pending.customs[question_index]:
            return False
        if pending.futures[question_index].done():
            return False
        pending.awaiting_custom.add(question_index)
        return True

    def resolve_custom(
        self, chat_id: int, thread_id: int | None, answer: str
    ) -> CustomAnswer | None:
        for token, pending in list(self._pending.items()):
            if pending.chat_id != chat_id or pending.thread_id != thread_id:
                continue
            for question_index in sorted(pending.awaiting_custom):
                future = pending.futures[question_index]
                if future.done():
                    pending.awaiting_custom.discard(question_index)
                    continue
                if pending.multiples[question_index]:
                    pending.custom_answers[question_index].append(answer)
                    pending.awaiting_custom.discard(question_index)
                    return CustomAnswer(status="added", answer=answer)
                future.set_result([answer])
                pending.awaiting_custom.discard(question_index)
                message_id = pending.message_ids[question_index]
                text = pending.texts[question_index]
                if all(f.done() for f in pending.futures):
                    self.discard(token)
                return CustomAnswer(
                    status="resolved", answer=answer, message_id=message_id, text=text
                )
        return None


@dataclass
class _PendingPick:
    chat_id: int
    item_ids: list[int]
    labels: list[str]
    selected: set[int] = field(default_factory=set)
    page: int = 0


class PendingPicks:
    """Outstanding paged multi-select picker state, keyed by callback token.

    Two commands use this shape: ``/delete`` picks forum topics (by thread id) and
    ``/schedule cancel`` picks schedules (by schedule id, ADR-0016). Both are a
    checklist over ``(id, label)`` pairs, so both share this class rather than
    growing a second picker idiom; only the callback prefixes and what confirm
    *does* with the ids differ.

    Unlike :class:`PendingApprovals` / :class:`PendingQuestions` there is no future
    to resolve — the picker is a purely Telegram-side multi-select, and the confirm
    callback reads the chosen ids and acts on them itself. One instance per command
    lives in ``bot_data`` for the bot's lifetime; tokens are discarded on confirm or
    cancel.

    The full list is snapshotted when the command runs and paged one
    :data:`PAGE_SIZE`-sized window at a time; selection is tracked by id across the
    whole snapshot, so items chosen on different pages are all acted on together.
    """

    #: Items shown per picker page. Small enough that the keyboard stays tappable
    #: and Prev/Next is meaningful, well under Telegram's ~100-button cap.
    PAGE_SIZE = 8

    def __init__(self) -> None:
        self._pending: dict[str, _PendingPick] = {}

    def register(
        self, chat_id: int, items: list[tuple[int, str]], *, selected: list[int] | None = None
    ) -> str:
        """Open a picker over ``items`` (``(id, label)`` pairs); return its
        callback token. The full list is kept and paged, and the picker opens on
        the first page. Nothing is selected initially unless ``selected`` names
        ids to pre-tick (the agent's ``delete_topics``, :mod:`balam.topic_tools`);
        ids not among ``items`` are ignored."""
        token = uuid.uuid4().hex[:16]
        item_ids = [item_id for item_id, _ in items]
        self._pending[token] = _PendingPick(
            chat_id=chat_id,
            item_ids=item_ids,
            labels=[label for _, label in items],
            selected=set(selected or ()) & set(item_ids),
        )
        return token

    def discard(self, token: str) -> None:
        self._pending.pop(token, None)

    def chat_id(self, token: str) -> int | None:
        pending = self._pending.get(token)
        return pending.chat_id if pending else None

    def _page_count(self, pending: _PendingPick) -> int:
        return max(1, -(-len(pending.item_ids) // self.PAGE_SIZE))

    def entries(self, token: str) -> list[tuple[int, str, bool]] | None:
        """``(id, label, is_selected)`` for the current page's window, in display
        order. Selection state reflects the whole snapshot, not just this page.
        ``None`` if the token expired."""
        pending = self._pending.get(token)
        if pending is None:
            return None
        start = pending.page * self.PAGE_SIZE
        window = list(zip(pending.item_ids, pending.labels, strict=True))[
            start : start + self.PAGE_SIZE
        ]
        return [(item_id, label, item_id in pending.selected) for item_id, label in window]

    def page_info(self, token: str) -> tuple[int, int, int, int] | None:
        """``(page, page_count, total_items, selected_count)`` for the picker, or
        ``None`` if the token expired. ``page`` is zero-based."""
        pending = self._pending.get(token)
        if pending is None:
            return None
        return (
            pending.page,
            self._page_count(pending),
            len(pending.item_ids),
            len(pending.selected),
        )

    def set_page(self, token: str, page: int) -> int | None:
        """Move to ``page`` (zero-based, clamped to the valid range); return the
        resulting page, or ``None`` if the token expired."""
        pending = self._pending.get(token)
        if pending is None:
            return None
        pending.page = max(0, min(page, self._page_count(pending) - 1))
        return pending.page

    def toggle(self, token: str, item_id: int) -> bool | None:
        """Flip an item's selection; ``True``/``False`` for the new state, or
        ``None`` if the token expired or the item isn't in this picker."""
        pending = self._pending.get(token)
        if pending is None or item_id not in pending.item_ids:
            return None
        if item_id in pending.selected:
            pending.selected.discard(item_id)
            return False
        pending.selected.add(item_id)
        return True

    def selected_ids(self, token: str) -> list[int] | None:
        """Selected ids across the whole snapshot, in display order, or ``None``
        if the token expired."""
        pending = self._pending.get(token)
        if pending is None:
            return None
        return [i for i in pending.item_ids if i in pending.selected]
