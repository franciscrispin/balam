import asyncio
import contextlib
from types import SimpleNamespace

from balam.agent.opencode_backend import OpenCodeBackend, _plan_path_from_question
from balam.approvals import Choice, PendingApprovals, PendingQuestions
from balam.attachments import PromptFile
from balam.markdown import EXPANDABLE_QUOTE_MARKER
from balam.stream_render import (
    _format_approval_request,
    _render_todos,
    _render_tool_group,
)
from balam.streamer import (
    DraftSession,
    _make_transport,
    stream_reply,
)

# The plan-path helper moved to the OpenCode backend; keep the old name for tests.
plan_path_from_question = _plan_path_from_question


class FakeTransport:
    """Records draft/message/edit/delete calls; can simulate failures.

    ``send_message`` hands back an incrementing id so the live-edit fallback has a
    message to edit, mirroring the real transport.
    """

    def __init__(self, *, fail_drafts: bool = False, fail_delete: bool = False) -> None:
        self.fail_drafts = fail_drafts
        self.fail_delete = fail_delete
        self.ops: list[tuple[str, int | None, str]] = []
        self._next_id = 100

    async def send_draft(self, draft_id: int, text: str) -> None:
        if self.fail_drafts:
            raise RuntimeError("Textdraft_peer_invalid")
        self.ops.append(("draft", draft_id, text))

    async def send_message(self, text: str) -> int | None:
        self.ops.append(("message", None, text))
        mid = self._next_id
        self._next_id += 1
        return mid

    async def edit_message(self, message_id: int, text: str) -> None:
        self.ops.append(("edit", message_id, text))

    async def delete_message(self, message_id: int) -> None:
        if self.fail_delete:
            raise RuntimeError("message can't be deleted")
        self.ops.append(("delete", message_id, ""))


# Identity-ish renderer so DraftSession tests are independent of markdown.
def _identity(text: str) -> list[str]:
    return [text] if text else []


# Renderer that splits into fixed-size chunks, to test multi-message finalize.
def _chunk5(text: str) -> list[str]:
    return [text[i : i + 5] for i in range(0, len(text), 5)] if text else []


async def test_flush_sends_draft_only_when_dirty_reusing_one_id() -> None:
    t = FakeTransport()
    session = DraftSession(t, draft_id=42, render=_identity)

    await session.flush_draft()  # not dirty yet → nothing
    assert t.ops == []

    session.set_text("hel")
    await session.flush_draft()
    await session.flush_draft()  # still clean → no duplicate
    session.set_text("hello")
    await session.flush_draft()

    assert t.ops == [("draft", 42, "hel"), ("draft", 42, "hello")]


async def test_set_text_to_same_value_does_not_redirty() -> None:
    t = FakeTransport()
    session = DraftSession(t, draft_id=1, render=_identity)
    session.set_text("same")
    await session.flush_draft()
    session.set_text("same")
    await session.flush_draft()
    assert t.ops == [("draft", 1, "same")]


async def test_failing_draft_falls_back_to_live_edit_streaming() -> None:
    # A group chat rejects sendMessageDraft → switch to live-edit: send one
    # message, then edit it in place as the text grows (no silent gap).
    t = FakeTransport(fail_drafts=True)
    session = DraftSession(t, draft_id=7, render=_identity)

    session.set_text("hi")
    await session.flush_draft()  # draft fails → send the live-edit message now
    assert session.drafts_disabled is True

    session.set_text("hi there")
    await session.flush_draft()  # edits the same message in place
    session.set_text("hi there friend")
    await session.flush_draft()

    assert t.ops == [
        ("message", None, "hi"),
        ("edit", 100, "hi there"),
        ("edit", 100, "hi there friend"),
    ]


async def test_native_drafts_off_streams_live_edit_without_a_draft_attempt() -> None:
    # A group/supergroup caller disables drafts up front: live-edit from the
    # first flush, with no doomed sendMessageDraft call to fail first.
    t = FakeTransport(fail_drafts=True)  # would raise if a draft were attempted
    session = DraftSession(t, draft_id=7, render=_identity, native_drafts=False)
    assert session.drafts_disabled is True

    session.set_text("hi")
    await session.flush_draft()
    session.set_text("hi there")
    await session.flush_draft()

    assert t.ops == [
        ("message", None, "hi"),
        ("edit", 100, "hi there"),
    ]


async def test_live_edit_skips_unchanged_render() -> None:
    # Different raw text that renders identically must not trigger a redundant edit.
    def collapse(text: str) -> list[str]:
        return [text.strip()] if text.strip() else []

    t = FakeTransport(fail_drafts=True)
    session = DraftSession(t, draft_id=7, render=collapse)
    session.set_text("hi")
    await session.flush_draft()  # sends ("message", 100, "hi")
    session.set_text("hi ")  # dirty, but renders to "hi" → no redundant edit
    await session.flush_draft()
    assert t.ops == [("message", None, "hi")]


async def test_finalize_reuses_live_edit_message_for_first_chunk() -> None:
    # After live-edit streaming, finalize edits the streamed bubble (no duplicate)
    # and sends overflow chunks as new messages.
    t = FakeTransport(fail_drafts=True)
    session = DraftSession(t, draft_id=7, render=_chunk5)
    session.set_text("abc")  # one chunk → starts live-edit, shows "abc"
    await session.flush_draft()
    assert t.ops == [("message", None, "abc")]

    session.set_text("abcdefgh")  # final text, now two chunks
    await session.finalize()
    # first chunk edits the existing bubble (text changed); overflow is a new message.
    assert t.ops == [
        ("message", None, "abc"),
        ("edit", 100, "abcde"),
        ("message", None, "fgh"),
    ]


async def test_finalize_skips_redundant_edit_when_unchanged() -> None:
    # If the streamed bubble already shows the final first chunk, finalize must not
    # re-edit it (Telegram 400 "message is not modified").
    t = FakeTransport(fail_drafts=True)
    session = DraftSession(t, draft_id=7, render=_identity)
    session.set_text("done")
    await session.flush_draft()  # live-edit message shows "done"
    await session.finalize()  # same text → no edit
    assert t.ops == [("message", None, "done")]


async def test_live_edit_defers_while_text_overflows_one_chunk() -> None:
    # While streaming text spans >1 chunk, live-edit holds off (finalize handles
    # the split) rather than thrashing the single edited message.
    t = FakeTransport(fail_drafts=True)
    session = DraftSession(t, draft_id=7, render=_chunk5)
    session.set_text("abcdefghij")  # two chunks immediately
    await session.flush_draft()
    assert t.ops == []  # nothing streamed yet


async def test_finalize_reuses_bubble_when_it_is_still_the_latest_message() -> None:
    # Nothing landed below the streamed bubble → edit it in place, no delete.
    t = FakeTransport(fail_drafts=True)
    session = DraftSession(t, draft_id=7, render=_identity)
    session.set_text("hi")
    await session.flush_draft()  # live-edit bubble id 100
    session.set_text("the answer")
    await session.finalize(latest_message_id=100)
    assert t.ops == [("message", None, "hi"), ("edit", 100, "the answer")]


async def test_finalize_resends_at_bottom_when_bubble_is_stale() -> None:
    # Another message (id 101) landed after the streamed bubble (id 100): the
    # bubble is deleted and the text re-sent so it ends the turn.
    t = FakeTransport(fail_drafts=True)
    session = DraftSession(t, draft_id=7, render=_identity)
    session.set_text("hi")
    await session.flush_draft()  # live-edit bubble id 100
    session.set_text("the answer")
    await session.finalize(latest_message_id=101)
    assert t.ops == [
        ("message", None, "hi"),
        ("delete", 100, ""),
        ("message", None, "the answer"),
    ]


async def test_finalize_edits_in_place_when_stale_bubble_delete_fails() -> None:
    # A failed delete must not duplicate the text — fall back to editing the
    # streamed bubble in place (the pre-fix behavior).
    t = FakeTransport(fail_drafts=True, fail_delete=True)
    session = DraftSession(t, draft_id=7, render=_identity)
    session.set_text("hi")
    await session.flush_draft()  # live-edit bubble id 100
    session.set_text("the answer")
    await session.finalize(latest_message_id=101)
    assert t.ops == [("message", None, "hi"), ("edit", 100, "the answer")]


async def test_live_edit_reanchors_below_the_topic_tail_mid_stream() -> None:
    # A message (id 999) landed below the streamed bubble mid-turn: the next flush
    # deletes the stale bubble and re-sends the current text so the stream
    # continues below the intervening prompt, never editing in place above it.
    t = FakeTransport(fail_drafts=True)
    session = DraftSession(t, draft_id=7, render=_identity)
    session.set_text("partial")
    await session.flush_draft()  # live-edit bubble id 100, no tail → no re-anchor
    session.set_text("partial and more")
    await session.flush_draft(latest_message_id=999)  # 999 is now the tail, below 100
    assert t.ops == [
        ("message", None, "partial"),
        ("delete", 100, ""),
        ("message", None, "partial and more"),  # re-sent as bubble id 101
    ]
    # Once it is the tail again (id 101), it is edited in place as text grows.
    session.set_text("partial and more still")
    await session.flush_draft(latest_message_id=101)
    assert t.ops[-1] == ("edit", 101, "partial and more still")


async def test_live_edit_edits_in_place_when_still_the_topic_tail() -> None:
    # Nothing landed below the bubble (it is still the tail) → edit in place, no
    # churn. This is the common case and the reasoning stream's only case.
    t = FakeTransport(fail_drafts=True)
    session = DraftSession(t, draft_id=7, render=_identity)
    session.set_text("partial")
    await session.flush_draft()  # bubble id 100
    session.set_text("partial and more")
    await session.flush_draft(latest_message_id=100)  # still the tail
    assert t.ops == [("message", None, "partial"), ("edit", 100, "partial and more")]


async def test_live_edit_without_a_tail_never_reanchors() -> None:
    # The reasoning stream flushes with no tail: it keeps its position and edits
    # in place regardless of what else the turn sent.
    t = FakeTransport(fail_drafts=True)
    session = DraftSession(t, draft_id=7, render=_identity)
    session.set_text("thinking")
    await session.flush_draft()  # bubble id 100
    session.set_text("thinking harder")
    await session.flush_draft()  # latest_message_id defaults to None
    assert t.ops == [("message", None, "thinking"), ("edit", 100, "thinking harder")]


async def test_live_edit_defers_reanchor_while_text_overflows_one_chunk() -> None:
    # Can't re-anchor a multi-chunk render as a single live-edit bubble → leave it
    # for finalize (which re-sends the stale bubble at the bottom).
    t = FakeTransport(fail_drafts=True)
    session = DraftSession(t, draft_id=7, render=_chunk5)
    session.set_text("hi")
    await session.flush_draft()  # live-edit bubble id 100
    session.set_text("a much longer answer")  # renders to several chunks
    await session.flush_draft(latest_message_id=999)
    assert not any(op[0] == "delete" for op in t.ops)


async def test_finalize_sends_real_message() -> None:
    t = FakeTransport()
    session = DraftSession(t, draft_id=1, render=_identity)
    session.set_text("the answer")
    await session.finalize()
    assert t.ops == [("message", None, "the answer")]


async def test_finalize_splits_into_multiple_messages() -> None:
    t = FakeTransport()
    session = DraftSession(t, draft_id=1, render=_chunk5)
    session.set_text("abcdefghij")
    await session.finalize()
    assert t.ops == [("message", None, "abcde"), ("message", None, "fghij")]


async def test_finalize_emits_fallback_when_no_text() -> None:
    t = FakeTransport()
    session = DraftSession(t, draft_id=1, render=_identity)
    await session.finalize("(nothing)")
    assert t.ops == [("message", None, "(nothing)")]


# --- the real transport wiring (_make_transport) ------------------------------


class _RecordBot:
    """A bot stub recording PTB calls; can simulate MarkdownV2 parse failures.

    ``do_api_request`` stands in for the Bot API 10.1 rich-message endpoints PTB
    does not wrap yet; ``fail_rich`` makes Telegram reject the rich payload the
    way a malformed one does (``RICH_MESSAGE_EMPTY``).
    """

    def __init__(self, *, fail_markdown: bool = False, fail_rich: bool = False) -> None:
        self.fail_markdown = fail_markdown
        self.fail_rich = fail_rich
        self.calls: list[tuple] = []
        self._id = 500

    async def do_api_request(self, endpoint: str, api_kwargs: dict | None = None):
        if self.fail_rich:
            raise RuntimeError("Bad Request: RICH_MESSAGE_EMPTY")
        self.calls.append((endpoint, api_kwargs or {}))
        self._id += 1
        return {"message_id": self._id}

    async def send_message_draft(self, **kwargs: object) -> None:
        self.calls.append(("draft", kwargs))

    async def send_message(self, *, chat_id: int, text: str, **kwargs: object):
        if self.fail_markdown and kwargs.get("parse_mode") == "MarkdownV2":
            raise RuntimeError("can't parse entities")
        self.calls.append(("send", text, kwargs.get("parse_mode")))
        self._id += 1
        return SimpleNamespace(message_id=self._id)

    async def edit_message_text(
        self, *, chat_id: int, message_id: int, text: str, **kwargs: object
    ) -> None:
        if self.fail_markdown and kwargs.get("parse_mode") == "MarkdownV2":
            raise RuntimeError("can't parse entities")
        self.calls.append(("edit", message_id, text, kwargs.get("parse_mode")))


async def test_transport_falls_back_to_plain_text_on_markdown_error() -> None:
    # The last-resort path: rich rejected AND the escaped fallback fails too.
    bot = _RecordBot(fail_rich=True, fail_markdown=True)
    transport = _make_transport(bot, chat_id=1, thread_id=None)

    # send: rich rejected → MarkdownV2 raises → retried as plain text.
    await transport.send_message("x")
    assert any(c[0] == "send" and c[2] is None for c in bot.calls)

    # edit: rich rejected → MarkdownV2 raises → retried as plain text.
    await transport.edit_message(777, "y")
    assert any(c[0] == "edit" and c[1] == 777 and c[3] is None for c in bot.calls)


# --- rich messages (Bot API 10.1) ---------------------------------------------

#: Exercises what MarkdownV2 cannot express and what its escaper would mangle.
RICH_GFM = "# Report\n\n| Metric | Value |\n|:---|---:|\n| Speed | 42 |\n\n- [x] done\n"


async def test_transport_rich_send_passes_gfm_through_unescaped() -> None:
    bot = _RecordBot()
    transport = _make_transport(bot, chat_id=-100123, thread_id=7)

    mid = await transport.send_message(RICH_GFM)

    assert mid == 501  # the live-edit fallback still needs the real id back
    endpoint, kwargs = bot.calls[0]
    assert endpoint == "sendRichMessage"
    # The whole point: Telegram parses the GFM, so nothing is escaped for it.
    assert kwargs["rich_message"]["markdown"] == RICH_GFM
    assert kwargs["rich_message"]["skip_entity_detection"] is True
    assert kwargs["message_thread_id"] == 7  # still routed to the topic


async def test_transport_rich_edit_uses_rich_message_field() -> None:
    bot = _RecordBot()
    transport = _make_transport(bot, chat_id=-100123, thread_id=None)

    await transport.edit_message(777, RICH_GFM)

    endpoint, kwargs = bot.calls[0]
    assert endpoint == "editMessageText"
    assert kwargs["message_id"] == 777
    assert kwargs["rich_message"]["markdown"] == RICH_GFM
    assert "text" not in kwargs  # rich_message replaces text, never rides alongside


async def test_transport_rich_draft_uses_rich_draft_endpoint() -> None:
    bot = _RecordBot()
    transport = _make_transport(bot, chat_id=42, thread_id=3)

    await transport.send_draft(9, RICH_GFM)

    endpoint, kwargs = bot.calls[0]
    assert endpoint == "sendRichMessageDraft"
    assert kwargs["draft_id"] == 9
    assert kwargs["rich_message"]["markdown"] == RICH_GFM


async def test_rich_send_falls_back_to_markdown_v2_when_rejected() -> None:
    bot = _RecordBot(fail_rich=True)
    transport = _make_transport(bot, chat_id=-100123, thread_id=None)

    mid = await transport.send_message(RICH_GFM)

    # Rejected rich payload → the message still lands, escaped the old way.
    sends = [c for c in bot.calls if c[0] == "send"]
    assert sends and sends[0][2] == "MarkdownV2"
    assert "|:---|---:|" not in sends[0][1]  # went through the GFM renderer
    assert mid is not None


async def test_rich_edit_falls_back_to_markdown_v2_when_rejected() -> None:
    bot = _RecordBot(fail_rich=True)
    transport = _make_transport(bot, chat_id=-100123, thread_id=None)

    await transport.edit_message(777, RICH_GFM)

    edits = [c for c in bot.calls if c[0] == "edit"]
    assert edits and edits[0][1] == 777 and edits[0][3] == "MarkdownV2"


async def test_rich_rejection_does_not_disable_rich_for_later_messages() -> None:
    bot = _RecordBot(fail_rich=True)
    transport = _make_transport(bot, chat_id=-100123, thread_id=None)

    await transport.send_message(RICH_GFM)  # rejected → MarkdownV2 fallback
    bot.fail_rich = False
    await transport.send_message(RICH_GFM)  # next one goes rich again

    assert any(c[0] == "sendRichMessage" for c in bot.calls)


#: Three finished calls — enough to fold into a collapsed group.
GROUP = [
    ("bash", {"command": 'echo <foo> | grep "x" > out.txt'}, "completed", "", None),
    ("read", {"filePath": "/w/streamer.py"}, "completed", "", None),
    ("bash", {"command": "git status --short"}, "completed", "", None),
]


def test_tool_group_uses_native_details_block() -> None:
    kind, text = _render_tool_group(GROUP, active=False, directory="/w")

    assert kind == "toolgroup"
    assert text.startswith("<details><summary>🔧 ")
    assert text.endswith("</details>")
    # The marker only balam.markdown understands must never reach rich output.
    assert EXPANDABLE_QUOTE_MARKER not in text
    assert "&gt;" not in text  # shell metacharacters stay literal in codespans
    # One list marker per call: bare lines collapse into a run-on paragraph.
    assert len([ln for ln in text.splitlines() if ln.startswith("- ")]) == 3


def test_tool_group_active_summary_stays_a_plain_line() -> None:
    # An open group ticks up in place, so it stays a plain line — a <details>
    # block would re-collapse on every edit.
    kind, text = _render_tool_group(GROUP, active=True, directory="/w")
    assert kind == "tool" and "<details>" not in text


def test_chunk_rich_keeps_one_message_well_past_the_4096_cap() -> None:
    from balam.rich_messages import RICH_MAX_LENGTH, chunk_rich

    text = "word " * 1500  # ~7500 chars: two MarkdownV2 messages, one rich message
    assert len(text) > 4096
    assert len(chunk_rich(text)) == 1
    # The cap still applies, so a genuinely huge reply is split rather than 400ing.
    assert len(chunk_rich("x " * RICH_MAX_LENGTH)) > 1


# --- stream_reply event-loop regression tests ---------------------------------
#
# These reproduce OpenCode's real SSE ordering (captured live): the assistant's
# message.updated precedes its text parts, and the user's prompt echoes back as
# a text part that must not be rendered. The original bug was prompting before
# subscribing, which missed the assistant's message.updated entirely.

SID = "ses_test"
UID = "msg_user"
AID = "msg_assistant"


def _ev(etype: str, **props: object) -> dict[str, object]:
    return {"type": etype, "properties": props}


def _msg_updated(role: str, mid: str) -> dict[str, object]:
    return _ev("message.updated", info={"sessionID": SID, "role": role, "id": mid})


def _text_part(mid: str, text: str, pid: str = "prt_1") -> dict[str, object]:
    return _ev(
        "message.part.updated",
        part={"type": "text", "sessionID": SID, "messageID": mid, "id": pid, "text": text},
    )


def _reasoning_part(mid: str, text: str, pid: str = "prt_reasoning") -> dict[str, object]:
    return _ev(
        "message.part.updated",
        part={"type": "reasoning", "sessionID": SID, "messageID": mid, "id": pid, "text": text},
    )


def _metadata_reasoning_text_part(
    mid: str, text: str, pid: str = "prt_metadata_reasoning"
) -> dict[str, object]:
    return _ev(
        "message.part.updated",
        part={
            "type": "text",
            "sessionID": SID,
            "messageID": mid,
            "id": pid,
            "text": text,
            "metadata": {"type": "reasoning"},
        },
    )


def _tool_part(
    call_id: str, tool: str, state: dict[str, object], pid: str = "prt_tool"
) -> dict[str, object]:
    return _ev(
        "message.part.updated",
        part={
            "type": "tool",
            "sessionID": SID,
            "messageID": AID,
            "id": pid,
            "callID": call_id,
            "tool": tool,
            "state": state,
        },
    )


class FakeBot:
    """Accepts both the plain PTB surface (keyboard prompts, MarkdownV2
    fallback) and the Bot API 10.1 rich endpoints every reply now takes;
    ``messages`` records the raw GFM (or fallback text) in send order."""

    def __init__(self) -> None:
        self.messages: list[str] = []
        self.keyboards: list[object] = []
        self._mid = 100

    async def send_chat_action(self, **kwargs: object) -> None:
        pass

    async def do_api_request(self, endpoint: str, api_kwargs: dict | None = None):
        kwargs = api_kwargs or {}
        if endpoint == "sendRichMessage":
            self.messages.append(kwargs["rich_message"]["markdown"])
            if kwargs.get("reply_markup") is not None:
                self.keyboards.append(kwargs["reply_markup"])
            self._mid += 1
            return {"message_id": self._mid}
        return {}  # rich drafts/edits stay invisible, like send_message_draft was

    async def send_message(
        self, *, text: str, reply_markup: object = None, **kwargs: object
    ) -> None:
        self.messages.append(text)
        if reply_markup is not None:
            self.keyboards.append(reply_markup)


class FakeOpenCode:
    """Yields a scripted event list; records that prompt() is called."""

    def __init__(self, events: list[dict[str, object]]) -> None:
        self._events = events
        self.prompted = False
        self.prompt_kwargs: dict[str, object] = {}
        self.events_directory: object = "<unset>"

    async def prompt(self, session_id: str, text: str, **kwargs: object) -> None:
        self.prompted = True
        self.prompt_kwargs = kwargs

    async def events(self, *, directory: str | None = None, ready: asyncio.Event | None = None):
        self.events_directory = directory
        if ready is not None:
            ready.set()
        for event in self._events:
            yield event


async def _run(events: list[dict[str, object]], *, directory: str | None = None) -> FakeBot:
    bot = FakeBot()
    await stream_reply(
        bot=bot,
        backend=OpenCodeBackend(FakeOpenCode(events)),
        session_id=SID,
        chat_id=1,
        thread_id=99,
        prompt="hello",
        directory=directory,
        draft_interval=0.01,  # tiny: finalize waits on the flusher's sleep
    )
    return bot


async def test_stream_reply_in_group_chat_never_attempts_a_native_draft() -> None:
    # Negative chat_id (group/supergroup) → live-edit streaming from the start;
    # sendMessageDraft is private-chat only and must not be tried at all.
    class DraftRecordingBot(FakeBot):
        def __init__(self) -> None:
            super().__init__()
            self.draft_calls = 0

        async def do_api_request(self, endpoint: str, api_kwargs: dict | None = None):
            if endpoint == "sendRichMessageDraft":
                self.draft_calls += 1
            return await super().do_api_request(endpoint, api_kwargs)

    bot = DraftRecordingBot()
    await stream_reply(
        bot=bot,
        backend=OpenCodeBackend(
            FakeOpenCode(
                [
                    _msg_updated("assistant", AID),
                    _text_part(AID, "hey there"),
                    _ev("session.idle", sessionID=SID),
                ]
            )
        ),
        session_id=SID,
        chat_id=-1001234567890,
        thread_id=99,
        prompt="hello",
        draft_interval=0.01,
    )
    assert bot.draft_calls == 0
    assert bot.messages == ["hey there"]


async def test_stream_reply_captures_assistant_text_and_skips_user_echo() -> None:
    bot = await _run(
        [
            _msg_updated("user", UID),
            _text_part(UID, "hello"),  # echoed prompt — skip
            _msg_updated("assistant", AID),
            _text_part(AID, "hey"),
            _text_part(AID, "hey there"),
            _ev("session.idle", sessionID=SID),
        ]
    )
    assert bot.messages == ["hey there"]


def _retry_status(attempt: int, message: str) -> dict[str, object]:
    return _ev(
        "session.status",
        sessionID=SID,
        status={"type": "retry", "attempt": attempt, "message": message, "next": 0},
    )


async def test_stream_reply_posts_single_retry_notice() -> None:
    bot = await _run(
        [
            _msg_updated("assistant", AID),
            _retry_status(1, "Too Many Requests: the usage limit has been reached"),
            _retry_status(2, "Too Many Requests: the usage limit has been reached"),
            _text_part(AID, "recovered"),
            _ev("session.idle", sessionID=SID),
        ]
    )
    notices = [m for m in bot.messages if "rate-limited" in m]
    # One notice per turn even across multiple retry attempts; points at /cancel.
    assert len(notices) == 1
    assert "/cancel" in notices[0]
    assert "the usage limit has been reached" in notices[0]
    # The retry notice is separate from the finalized answer.
    assert "recovered" in bot.messages


async def test_stream_reply_ignores_non_retry_status() -> None:
    bot = await _run(
        [
            _msg_updated("assistant", AID),
            _ev("session.status", sessionID=SID, status={"type": "busy"}),
            _text_part(AID, "hello"),
            _ev("session.idle", sessionID=SID),
        ]
    )
    assert not any("rate-limited" in m for m in bot.messages)


async def test_stream_reply_sends_reasoning_separately_from_answer() -> None:
    bot = await _run(
        [
            _msg_updated("assistant", AID),
            _reasoning_part(AID, "I should be sent as reasoning."),
            _text_part(AID, "the answer"),
            _ev("session.idle", sessionID=SID),
        ]
    )
    assert bot.messages == ["I should be sent as reasoning.", "the answer"]


async def test_stream_reply_sends_metadata_reasoning_separately_from_answer() -> None:
    bot = await _run(
        [
            _msg_updated("assistant", AID),
            _metadata_reasoning_text_part(AID, "I should be sent as reasoning."),
            _text_part(AID, "the answer"),
            _ev("session.idle", sessionID=SID),
        ]
    )
    assert bot.messages == ["I should be sent as reasoning.", "the answer"]


async def test_stream_reply_renders_tool_line_separately_from_answer() -> None:
    fpath = "/work/proj/src/foo.py"
    bot = await _run(
        [
            _msg_updated("assistant", AID),
            _text_part(AID, "Let me look.", "prt_text1"),
            # Tool invoked (running), then completes — renders only at terminal.
            _tool_part("call_1", "read", {"status": "running", "input": {"filePath": fpath}}),
            _tool_part(
                "call_1",
                "read",
                {"status": "completed", "input": {"filePath": fpath}, "output": "..."},
            ),
            _text_part(AID, "Done.", "prt_text2"),
            _ev("session.idle", sessionID=SID),
        ],
        directory="/work/proj",
    )
    assert len(bot.messages) == 2
    reasoning, answer = bot.messages
    # Tool line is progress/reasoning, not part of the answer message. Path is
    # still shown relative to the context directory.
    assert "🔧 Read" in reasoning
    assert "src/foo.py" in reasoning
    assert "/work/proj" not in reasoning
    assert answer == "Let me look.Done."


async def test_stream_reply_demotes_prior_step_text_to_progress() -> None:
    # OpenCode opens a new assistant message per step; the interim narration a
    # step emits before its tool calls is a plain text part just like the final
    # answer. Only the last message's text is the answer — earlier steps' text
    # belongs with the progress stream (regression: the answer bubble glued
    # every step's narration to the real answer).
    aid2 = "msg_assistant_2"
    fpath = "/work/proj/src/foo.py"
    bot = await _run(
        [
            _msg_updated("assistant", AID),
            _text_part(AID, "Checking the repo first.", "prt_s1"),
            _tool_part(
                "call_1",
                "read",
                {"status": "completed", "input": {"filePath": fpath}, "output": "..."},
            ),
            _msg_updated("assistant", aid2),
            _text_part(aid2, "the answer", "prt_s2"),
            _ev("session.idle", sessionID=SID),
        ],
        directory="/work/proj",
    )
    assert len(bot.messages) == 2
    progress, answer = bot.messages
    assert "Checking the repo first" in progress
    assert "🔧 Read" in progress
    assert answer == "the answer"


async def test_stream_reply_separates_demoted_narration_blocks() -> None:
    # Narration demoted from consecutive steps must not concatenate without a
    # separator (they are distinct blocks, not deltas of one message).
    aid2, aid3 = "msg_assistant_2", "msg_assistant_3"
    bot = await _run(
        [
            _msg_updated("assistant", AID),
            _text_part(AID, "step one", "prt_s1"),
            _msg_updated("assistant", aid2),
            _text_part(aid2, "step two", "prt_s2"),
            _msg_updated("assistant", aid3),
            _text_part(aid3, "the answer", "prt_s3"),
            _ev("session.idle", sessionID=SID),
        ]
    )
    assert bot.messages == ["step one\n\nstep two", "the answer"]


class PacedOpenCode(FakeOpenCode):
    """Like FakeOpenCode, but a ``"SLEEP"`` sentinel in the event list yields to
    the flush loop, so live-edit bubbles are created mid-stream (deterministic
    ordering for the answer-ends-the-turn tests)."""

    async def events(self, *, directory: str | None = None, ready: asyncio.Event | None = None):
        self.events_directory = directory
        if ready is not None:
            ready.set()
        for event in self._events:
            if event == "SLEEP":
                await asyncio.sleep(0.05)
                continue
            yield event


class TimelineBot(FakeBot):
    """A bot whose sends return real message ids and which records the full
    send/edit/delete timeline — enough for the live-edit + delete paths.

    ``do_api_request`` accepts the rich-message endpoints the transport uses,
    recording them as plain send/edit entries so the timeline reads the same
    regardless of endpoint; the recorded text is the raw GFM Telegram parses.
    """

    def __init__(self) -> None:
        super().__init__()
        self._id = 100
        self.timeline: list[tuple[str, int, str]] = []

    async def do_api_request(self, endpoint: str, api_kwargs: dict | None = None):
        kwargs = api_kwargs or {}
        markdown = kwargs.get("rich_message", {}).get("markdown", "")
        if endpoint == "sendRichMessage":
            self._id += 1
            self.messages.append(markdown)
            self.timeline.append(("send", self._id, markdown))
            return {"message_id": self._id}
        if endpoint == "editMessageText":
            self.timeline.append(("edit", kwargs["message_id"], markdown))
            return {}
        return {}  # sendRichMessageDraft: drafts stay invisible, like FakeBot's

    async def send_message(self, *, text: str, reply_markup: object = None, **kwargs: object):
        await super().send_message(text=text, reply_markup=reply_markup, **kwargs)
        self._id += 1
        self.timeline.append(("send", self._id, text))
        return SimpleNamespace(message_id=self._id)

    async def edit_message_text(
        self, *, chat_id: int, message_id: int, text: str, **kwargs: object
    ) -> None:
        self.timeline.append(("edit", message_id, text))

    async def delete_message(self, *, chat_id: int, message_id: int) -> None:
        self.timeline.append(("delete", message_id, ""))


async def test_stream_reply_answer_ends_the_turn_after_progress_overflow() -> None:
    # Regression for the trailing-progress quirk: when the reasoning stream
    # overflows one chunk, finalize sends the overflow as new messages — which
    # land below the already-created answer bubble. The answer must end the
    # turn, so its stale bubble is deleted and the answer re-sent at the bottom.
    long_reasoning = "thinking very hard about it " * 1200  # > the 32768 rich cap
    bot = TimelineBot()
    await stream_reply(
        bot=bot,
        backend=OpenCodeBackend(
            PacedOpenCode(
                [
                    _msg_updated("assistant", AID),
                    _reasoning_part(AID, "thinking"),
                    "SLEEP",  # flush → reasoning bubble created
                    _text_part(AID, "the answer"),
                    "SLEEP",  # flush → answer bubble created below it
                    _reasoning_part(AID, long_reasoning),
                    "SLEEP",  # flush defers (overflows one chunk)
                    _ev("session.idle", sessionID=SID),
                ]
            )
        ),
        session_id=SID,
        chat_id=-1001234567890,  # supergroup → live-edit streaming
        thread_id=99,
        prompt="hello",
        draft_interval=0.01,
    )
    sends = [op for op in bot.timeline if op[0] == "send"]
    reasoning_bubble_id = sends[0][1]
    answer_bubble_id = sends[1][1]
    # The reasoning overflow chunk(s) were sent after the answer bubble…
    overflow_sends = [op for op in sends[2:] if op[2] != "the answer"]
    assert overflow_sends, "expected the reasoning overflow to send new messages"
    assert all(op[1] > answer_bubble_id for op in overflow_sends)
    # …so the stale answer bubble is deleted and the answer re-sent last.
    assert ("delete", answer_bubble_id, "") in bot.timeline
    assert bot.timeline[-1][0] == "send"
    assert bot.timeline[-1][2] == "the answer"
    assert reasoning_bubble_id < answer_bubble_id


async def test_stream_reply_answer_bubble_is_reused_when_nothing_landed_below() -> None:
    # The common case must not churn: no overflow, no prompts → the streamed
    # answer bubble is already the last message and is finalized in place.
    bot = TimelineBot()
    await stream_reply(
        bot=bot,
        backend=OpenCodeBackend(
            PacedOpenCode(
                [
                    _msg_updated("assistant", AID),
                    _reasoning_part(AID, "thinking"),
                    "SLEEP",  # flush → reasoning bubble created
                    _text_part(AID, "the answer"),
                    "SLEEP",  # flush → answer bubble created (and stays last)
                    _ev("session.idle", sessionID=SID),
                ]
            )
        ),
        session_id=SID,
        chat_id=-1001234567890,
        thread_id=99,
        prompt="hello",
        draft_interval=0.01,
    )
    assert not any(op[0] == "delete" for op in bot.timeline)
    assert len([op for op in bot.timeline if op[0] == "send"]) == 2


async def test_stream_reply_omits_successful_bash_output() -> None:
    long_output = "\n".join(f"line {i}" for i in range(200))
    bot = await _run(
        [
            _msg_updated("assistant", AID),
            _tool_part(
                "call_b",
                "bash",
                {
                    "status": "completed",
                    "input": {"command": "seq 200", "description": "Print the numbers"},
                    "output": long_output,
                },
            ),
            _ev("session.idle", sessionID=SID),
        ]
    )
    final = bot.messages[0]
    assert "🔧 Bash — Print the numbers" in final  # the description is the reason
    assert "seq 200" in final  # the command is shown
    assert "line 199" not in final  # successful output is omitted (noise)
    assert "line 0" not in final


async def test_stream_reply_keeps_failed_bash_output_tail() -> None:
    long_output = "\n".join(f"line {i}" for i in range(200))
    bot = await _run(
        [
            _msg_updated("assistant", AID),
            _tool_part(
                "call_b",
                "bash",
                {"status": "error", "input": {"command": "seq 200"}, "error": long_output},
            ),
            _ev("session.idle", sessionID=SID),
        ]
    )
    final = bot.messages[0]
    assert "🔧 Bash" in final
    assert "seq 200" in final  # the command is shown
    assert "truncated" in final  # a failed call keeps its (truncated) tail
    assert "line 199" in final  # the tail is kept
    assert "line 0" not in final  # the head is dropped


def test_render_todos_uses_native_task_list() -> None:
    gfm = _render_todos(
        [
            {"content": "Write tests", "status": "completed"},
            {"content": "Run them", "status": "in_progress"},
            {"content": "Ship it", "status": "pending"},
            {"content": "Old idea", "status": "cancelled"},
            {"content": "", "status": "pending"},  # no text → skipped
            "junk",  # not a dict → skipped
            {"text": "fallback field", "status": "surprising"},  # unknown status
        ]
    )
    assert gfm.splitlines() == [
        "### 📋 Progress",
        "",
        "- [x] Write tests",
        # Neither in-progress nor cancelled is done, so both stay unchecked and
        # keep the marker a checkbox can't express.
        "- [ ] 🔄 Run them",
        "- [ ] Ship it",
        "- [ ] ~~Old idea~~",
        "- [ ] fallback field",
    ]


def test_render_todos_nothing_renderable_returns_empty() -> None:
    # The header spans two lines; an empty list must still render as "".
    assert _render_todos([]) == ""
    assert _render_todos([{"content": "  ", "status": "pending"}]) == ""
    assert _render_todos(["junk"]) == ""


def _todowrite_part(call_id: str, status: str, todos: list[dict[str, str]]) -> dict[str, object]:
    return _tool_part(
        call_id, "todowrite", {"status": status, "input": {"todos": todos}}, pid=f"prt_{call_id}"
    )


async def test_stream_reply_todowrite_posts_then_edits_checklist_in_place() -> None:
    # The to-do list is a live checklist message: posted once on the first
    # todowrite, then edited in place as items advance; an identical update
    # is a no-op (no redundant edit).
    bot = TimelineBot()
    advanced = [
        {"content": "Write tests", "status": "completed"},
        {"content": "Run them", "status": "in_progress"},
    ]
    await stream_reply(
        bot=bot,
        backend=OpenCodeBackend(
            FakeOpenCode(
                [
                    _msg_updated("assistant", AID),
                    _todowrite_part(
                        "call_t1",
                        "running",
                        [
                            {"content": "Write tests", "status": "in_progress"},
                            {"content": "Run them", "status": "pending"},
                        ],
                    ),
                    _todowrite_part("call_t2", "completed", advanced),
                    _todowrite_part("call_t3", "completed", advanced),  # duplicate → no-op
                    _text_part(AID, "done"),
                    _ev("session.idle", sessionID=SID),
                ]
            )
        ),
        session_id=SID,
        chat_id=-1001234567890,
        thread_id=99,
        prompt="hello",
        draft_interval=0.01,
    )
    checklist_sends = [op for op in bot.timeline if op[0] == "send" and "Progress" in op[2]]
    assert len(checklist_sends) == 1
    _kind, checklist_id, first = checklist_sends[0]
    assert "🔄 Write tests" in first
    assert "- [ ] Run them" in first
    edits = [op for op in bot.timeline if op[0] == "edit" and op[1] == checklist_id]
    assert len(edits) == 1  # the duplicate update was debounced
    assert "- [x] Write tests" in edits[0][2]
    assert "🔄 Run them" in edits[0][2]


async def test_stream_reply_todowrite_excluded_from_tool_stream() -> None:
    # todowrite never renders as a tool line or joins a collapsed group — it
    # only feeds the checklist message.
    bot = await _run(
        [
            _msg_updated("assistant", AID),
            _tool_part(
                "call_1",
                "bash",
                {"status": "completed", "input": {"command": "ls"}, "output": "ok"},
                pid="prt_t1",
            ),
            _todowrite_part("call_t", "completed", [{"content": "Plan", "status": "pending"}]),
            _tool_part(
                "call_2",
                "bash",
                {"status": "completed", "input": {"command": "pwd"}, "output": "ok"},
                pid="prt_t2",
            ),
            _ev("session.idle", sessionID=SID),
        ]
    )
    checklist = [m for m in bot.messages if "Progress" in m]
    assert len(checklist) == 1
    assert "- [ ] Plan" in checklist[0]
    for message in bot.messages:
        assert "to-do" not in message
        assert "TodoWrite" not in message


async def test_stream_reply_collapses_consecutive_tool_calls() -> None:
    # A burst of consecutive calls folds into one summary line with the
    # per-call detail inside a <details> block (TOOL_STREAM=collapsed,
    # the default) instead of one line per call.
    bot = await _run(
        [
            _msg_updated("assistant", AID),
            _tool_part(
                "call_1",
                "read",
                {"status": "completed", "input": {"filePath": "/work/proj/src/a.py"}},
                pid="prt_t1",
            ),
            _tool_part(
                "call_2",
                "read",
                {"status": "completed", "input": {"filePath": "/work/proj/src/b.py"}},
                pid="prt_t2",
            ),
            _tool_part(
                "call_3",
                "bash",
                {"status": "completed", "input": {"command": "uv run pytest"}, "output": "ok"},
                pid="prt_t3",
            ),
            _ev("session.idle", sessionID=SID),
        ],
        directory="/work/proj",
    )
    (progress,) = bot.messages
    # Native <details> block: summary line up front, detail lines inside.
    assert progress.startswith("<details><summary>")
    assert progress.endswith("</details>")
    assert "Ran a command, read 2 files" in progress
    # The per-call detail lines ride inside the block, paths workspace-relative.
    assert "`src/a.py`" in progress
    assert "`src/b.py`" in progress
    assert "`uv run pytest`" in progress


async def test_stream_reply_answer_text_breaks_tool_groups() -> None:
    # Prose between two bursts seals the first group; the calls after it fold
    # into a second, separate group (mirrors Claude Code's grouping rule).
    bot = await _run(
        [
            _msg_updated("assistant", AID),
            _tool_part(
                "call_1",
                "read",
                {"status": "completed", "input": {"filePath": "/w/a.py"}},
                pid="prt_t1",
            ),
            _tool_part(
                "call_2",
                "read",
                {"status": "completed", "input": {"filePath": "/w/b.py"}},
                pid="prt_t2",
            ),
            _text_part(AID, "Found it."),
            _tool_part(
                "call_3",
                "read",
                {"status": "completed", "input": {"filePath": "/w/c.py"}},
                pid="prt_t3",
            ),
            _tool_part(
                "call_4",
                "read",
                {"status": "completed", "input": {"filePath": "/w/d.py"}},
                pid="prt_t4",
            ),
            _ev("session.idle", sessionID=SID),
        ],
        directory="/w",
    )
    progress, answer = bot.messages
    assert progress.count("<details>") == 2  # two separate collapsed groups
    assert answer == "Found it."


async def test_stream_reply_collapsed_single_call_keeps_plain_line() -> None:
    # A "group" of one call renders exactly like the legacy per-call line —
    # no quote wrapper for something that is already one line.
    bot = await _run(
        [
            _msg_updated("assistant", AID),
            _tool_part(
                "call_1",
                "read",
                {"status": "completed", "input": {"filePath": "/w/a.py"}},
            ),
            _ev("session.idle", sessionID=SID),
        ],
        directory="/w",
    )
    (progress,) = bot.messages
    assert "**>" not in progress
    assert "🔧 Read" in progress and "`a.py`" in progress


async def test_stream_reply_failed_call_breaks_out_of_group() -> None:
    # An error is loud: it renders standalone in the full form (fenced command
    # + output tail), never folded into a quote, and later calls start fresh.
    bot = await _run(
        [
            _msg_updated("assistant", AID),
            _tool_part(
                "call_1",
                "read",
                {"status": "completed", "input": {"filePath": "/w/a.py"}},
                pid="prt_t1",
            ),
            _tool_part(
                "call_2",
                "bash",
                {"status": "error", "input": {"command": "false"}, "error": "boom"},
                pid="prt_t2",
            ),
            _tool_part(
                "call_3",
                "read",
                {"status": "completed", "input": {"filePath": "/w/c.py"}},
                pid="prt_t3",
            ),
            _ev("session.idle", sessionID=SID),
        ],
        directory="/w",
    )
    (progress,) = bot.messages
    assert "**>" not in progress  # 1-call groups stay plain; the error is standalone
    assert "boom" in progress  # the failure keeps its output
    assert "`a.py`" in progress and "`c.py`" in progress


async def test_stream_reply_full_mode_keeps_per_call_lines() -> None:
    # TOOL_STREAM=full: the legacy one-line-per-call stream, no folding.
    bot = FakeBot()
    await stream_reply(
        bot=bot,
        backend=OpenCodeBackend(
            FakeOpenCode(
                [
                    _msg_updated("assistant", AID),
                    _tool_part(
                        "call_1",
                        "read",
                        {"status": "completed", "input": {"filePath": "/w/a.py"}},
                        pid="prt_t1",
                    ),
                    _tool_part(
                        "call_2",
                        "read",
                        {"status": "completed", "input": {"filePath": "/w/b.py"}},
                        pid="prt_t2",
                    ),
                    _ev("session.idle", sessionID=SID),
                ]
            )
        ),
        session_id=SID,
        chat_id=1,
        thread_id=99,
        prompt="hello",
        directory="/w",
        draft_interval=0.01,
        tool_stream="full",
    )
    (progress,) = bot.messages
    assert "**>" not in progress
    assert progress.count("🔧 Read") == 2


async def test_stream_reply_streams_live_group_summary_before_sealing() -> None:
    # While the burst is active the group is a plain, ticking summary line
    # (present tense + ellipsis); the <details> block only appears once the
    # group seals — re-editing it would visibly re-collapse it.
    bot = TimelineBot()
    await stream_reply(
        bot=bot,
        backend=OpenCodeBackend(
            PacedOpenCode(
                [
                    _msg_updated("assistant", AID),
                    _tool_part(
                        "call_1",
                        "read",
                        {"status": "running", "input": {"filePath": "/w/a.py"}},
                        pid="prt_t1",
                    ),
                    "SLEEP",  # flush → live summary line while the call runs
                    _tool_part(
                        "call_1",
                        "read",
                        {"status": "completed", "input": {"filePath": "/w/a.py"}},
                        pid="prt_t1",
                    ),
                    _tool_part(
                        "call_2",
                        "read",
                        {"status": "completed", "input": {"filePath": "/w/b.py"}},
                        pid="prt_t2",
                    ),
                    _ev("session.idle", sessionID=SID),
                ]
            )
        ),
        session_id=SID,
        chat_id=-1001234567890,  # supergroup → live-edit streaming
        thread_id=99,
        prompt="hello",
        directory="/w",
        draft_interval=0.01,
    )
    texts = [op[2] for op in bot.timeline if op[0] in ("send", "edit")]
    assert any("Reading a file…" in t and "<details>" not in t for t in texts)  # live form
    assert texts[-1].startswith("<details>") and "Read 2 files" in texts[-1]  # sealed form


def test_format_approval_request_bash_shows_description_reason() -> None:
    gfm = _format_approval_request(
        "bash",
        {"command": "sudo apt install -y acli", "description": "Install acli via apt repository"},
        directory="/work/proj",
        category="bash",
    )
    assert "Install acli via apt repository" in gfm  # the reason for the call
    assert "sudo apt install -y acli" in gfm  # the command itself


def test_format_approval_request_bash_without_description() -> None:
    gfm = _format_approval_request(
        "bash", {"command": "ls -la"}, directory="/work/proj", category="bash"
    )
    assert "ls -la" in gfm


class PromptGatedOpenCode(FakeOpenCode):
    """Emits events only after prompt() — mirrors OpenCode (the assistant replies
    to the prompt), so the prompt is deterministically sent before the stream
    drains."""

    def __init__(self, events: list[dict[str, object]]) -> None:
        super().__init__(events)
        self._gate = asyncio.Event()

    async def prompt(self, session_id: str, text: str, **kwargs: object) -> None:
        await super().prompt(session_id, text, **kwargs)
        self._gate.set()

    async def events(self, *, directory: str | None = None, ready: asyncio.Event | None = None):
        self.events_directory = directory
        if ready is not None:
            ready.set()
        await self._gate.wait()
        for event in self._events:
            yield event


async def test_stream_reply_forwards_context_to_prompt() -> None:
    bot = FakeBot()
    oc = PromptGatedOpenCode(
        [
            _msg_updated("assistant", AID),
            _text_part(AID, "ok"),
            _ev("session.idle", sessionID=SID),
        ]
    )
    await stream_reply(
        bot=bot,
        backend=OpenCodeBackend(oc),
        session_id=SID,
        chat_id=1,
        thread_id=99,
        prompt="hello",
        directory="/work/proj",
        provider="anthropic",
        model="claude-opus-4-8",
        effort="high",
        draft_interval=0.01,
    )
    assert oc.prompt_kwargs == {
        "directory": "/work/proj",
        "provider": "anthropic",
        "model": "claude-opus-4-8",
        "effort": "high",
        "files": None,
        "agent": None,
    }
    # OpenCode scopes message/session events to the worktree, so the event
    # subscription must carry the same directory or only server.* events arrive
    # and the reply never finalizes (regression: subscribed without directory).
    assert oc.events_directory == "/work/proj"


async def test_stream_reply_forwards_files_to_prompt() -> None:
    bot = FakeBot()
    oc = PromptGatedOpenCode(
        [
            _msg_updated("assistant", AID),
            _text_part(AID, "got it"),
            _ev("session.idle", sessionID=SID),
        ]
    )
    files = [PromptFile(mime="image/jpeg", url="data:image/jpeg;base64,AAAA")]

    await stream_reply(
        bot=bot,
        backend=OpenCodeBackend(oc),
        session_id=SID,
        chat_id=1,
        thread_id=99,
        prompt="see this",
        files=files,
        draft_interval=0.01,
    )

    assert oc.prompt_kwargs["files"] == files


# --- permission.asked handling (interactive approval) -------------------------


def _permission(request_id: str, call_id: str, category: str = "read") -> dict[str, object]:
    return _ev(
        "permission.asked",
        id=request_id,
        sessionID=SID,
        permission=category,
        patterns=[],
        metadata={},
        always=[],
        tool={"messageID": AID, "callID": call_id},
    )


class PermissionOpenCode(FakeOpenCode):
    """Records ``reply_permission`` calls and lets the event script wait for a
    reply before proceeding (``"WAIT_REPLY"`` sentinel), mirroring how OpenCode
    stays busy until a permission is answered."""

    def __init__(self, events: list[object]) -> None:
        super().__init__([])
        self._script = events
        self.replies: list[tuple[str, str, str | None]] = []
        self.question_replies: list[tuple[str, list[list[str]]]] = []
        self.question_rejections: list[str] = []
        self._replied = asyncio.Event()
        self._question_replied = asyncio.Event()

    async def reply_permission(
        self,
        request_id: str,
        reply: str,
        *,
        directory: str | None = None,
        message: str | None = None,
    ) -> None:
        self.replies.append((request_id, reply, message))
        self._replied.set()

    async def reply_question(
        self, request_id: str, answers: list[list[str]], *, directory: str | None = None
    ) -> None:
        self.question_replies.append((request_id, answers))
        self._question_replied.set()

    async def reject_question(self, request_id: str, *, directory: str | None = None) -> None:
        self.question_rejections.append(request_id)
        self._question_replied.set()

    async def events(self, *, directory: str | None = None, ready: asyncio.Event | None = None):
        self.events_directory = directory
        if ready is not None:
            ready.set()
        for event in self._script:
            if event == "WAIT_REPLY":
                await self._replied.wait()
                continue
            if event == "WAIT_QUESTION_REPLY":
                await self._question_replied.wait()
                continue
            yield event


def _token_from_keyboard(markup: object) -> str:
    for row in markup.inline_keyboard:  # type: ignore[attr-defined]
        for button in row:
            if button.callback_data and button.callback_data.startswith("appr:"):
                return button.callback_data.split(":", 2)[2]
    raise AssertionError("no approval button found")


def _question_callback(markup: object, label: str) -> str:
    for row in markup.inline_keyboard:  # type: ignore[attr-defined]
        for button in row:
            if button.text == label:
                return button.callback_data
    raise AssertionError(f"no question button {label!r} found")


def _question(request_id: str, *, multiple: bool = False) -> dict[str, object]:
    return _ev(
        "question.asked",
        id=request_id,
        sessionID=SID,
        questions=[
            {
                "question": "Pick a weather.",
                "header": "Weather",
                "options": [
                    {"label": "Sunny", "description": "Bright."},
                    {"label": "Rainy", "description": "Cozy."},
                ],
                "multiple": multiple,
            },
            {
                "question": "Pick a snack.",
                "header": "Snack",
                "options": [
                    {"label": "Fruit", "description": "Fresh."},
                    {"label": "Chips", "description": "Salty."},
                ],
                "multiple": multiple,
            },
        ],
        tool={"messageID": AID, "callID": "cq"},
    )


async def test_permission_auto_allows_read_in_workspace() -> None:
    pending = PendingApprovals()
    oc = PermissionOpenCode(
        [
            _msg_updated("assistant", AID),
            _tool_part(
                "c1", "read", {"status": "running", "input": {"filePath": "/work/proj/a.py"}}
            ),
            _permission("per_1", "c1", category="read"),
            "WAIT_REPLY",
            _ev("session.idle", sessionID=SID),
        ]
    )
    bot = FakeBot()
    await stream_reply(
        bot=bot,
        backend=OpenCodeBackend(oc),
        session_id=SID,
        chat_id=1,
        thread_id=99,
        prompt="x",
        directory="/work/proj",
        pending=pending,
        allowed_dirs=["/work/proj"],
        draft_interval=0.01,
    )
    # Auto-allowed with reply "once"; no keyboard shown.
    assert oc.replies == [("per_1", "once", None)]
    assert bot.keyboards == []


async def test_permission_asks_and_denies_out_of_scope_read() -> None:
    pending = PendingApprovals()
    oc = PermissionOpenCode(
        [
            _msg_updated("assistant", AID),
            _tool_part("c1", "read", {"status": "running", "input": {"filePath": "/etc/hosts"}}),
            _permission("per_1", "c1", category="read"),
            "WAIT_REPLY",
            _ev("session.idle", sessionID=SID),
        ]
    )
    bot = FakeBot()
    task = asyncio.create_task(
        stream_reply(
            bot=bot,
            backend=OpenCodeBackend(oc),
            session_id=SID,
            chat_id=1,
            thread_id=99,
            prompt="x",
            directory="/work/proj",
            pending=pending,
            allowed_dirs=["/work/proj"],
            draft_interval=0.01,
        )
    )
    # Wait for the approval keyboard, then tap "Deny".
    for _ in range(200):
        if bot.keyboards:
            break
        await asyncio.sleep(0.01)
    assert bot.keyboards, "expected an approval keyboard"
    token = _token_from_keyboard(bot.keyboards[0])
    assert pending.resolve(token, Choice.DENY) is True
    await task
    assert oc.replies == [("per_1", "reject", "Denied by the user.")]


async def test_permission_prompt_includes_category_when_different_from_tool() -> None:
    pending = PendingApprovals()
    oc = PermissionOpenCode(
        [
            _msg_updated("assistant", AID),
            _tool_part(
                "c1",
                "bash",
                {
                    "status": "running",
                    "input": {"command": "git status --short", "workdir": "/work/other"},
                },
            ),
            _permission("per_1", "c1", category="external_directory"),
            "WAIT_REPLY",
            _ev("session.idle", sessionID=SID),
        ]
    )
    bot = FakeBot()
    task = asyncio.create_task(
        stream_reply(
            bot=bot,
            backend=OpenCodeBackend(oc),
            session_id=SID,
            chat_id=1,
            thread_id=99,
            prompt="x",
            directory="/work/proj",
            pending=pending,
            allowed_dirs=["/work/proj"],
            draft_interval=0.01,
        )
    )
    for _ in range(200):
        if bot.keyboards:
            break
        await asyncio.sleep(0.01)
    assert bot.keyboards, "expected an approval keyboard"
    assert "Permission:" in bot.messages[0]
    assert "external_directory" in bot.messages[0]
    token = _token_from_keyboard(bot.keyboards[0])
    assert pending.resolve(token, Choice.DENY) is True
    await task


async def test_permission_accept_all_edits_unblocks_session() -> None:
    pending = PendingApprovals()
    oc = PermissionOpenCode(
        [
            _msg_updated("assistant", AID),
            _tool_part(
                "c1", "edit", {"status": "running", "input": {"filePath": "/work/proj/a.py"}}
            ),
            _permission("per_1", "c1", category="edit"),
            "WAIT_REPLY",
            _ev("session.idle", sessionID=SID),
        ]
    )
    bot = FakeBot()
    task = asyncio.create_task(
        stream_reply(
            bot=bot,
            backend=OpenCodeBackend(oc),
            session_id=SID,
            chat_id=1,
            thread_id=99,
            prompt="x",
            directory="/work/proj",
            pending=pending,
            allowed_dirs=["/work/proj"],
            draft_interval=0.01,
        )
    )
    for _ in range(200):
        if bot.keyboards:
            break
        await asyncio.sleep(0.01)
    assert bot.keyboards, "an in-workspace edit should prompt before accept-all"
    token = _token_from_keyboard(bot.keyboards[0])
    pending.resolve(token, Choice.ALL)
    await task
    # Allowed with "once" for this call, and the session flag is now set so the
    # next in-workspace edit auto-allows.
    assert oc.replies == [("per_1", "once", None)]
    assert pending.is_accept_all_edits(SID) is True


async def test_question_permission_auto_allows_without_keyboard() -> None:
    pending = PendingApprovals()
    oc = PermissionOpenCode(
        [
            _msg_updated("assistant", AID),
            _permission("per_q", "cq", category="question"),
            "WAIT_REPLY",
            _ev("session.idle", sessionID=SID),
        ]
    )
    bot = FakeBot()

    await stream_reply(
        bot=bot,
        backend=OpenCodeBackend(oc),
        session_id=SID,
        chat_id=1,
        thread_id=99,
        prompt="x",
        directory="/work/proj",
        pending=pending,
        allowed_dirs=["/work/proj"],
        draft_interval=0.01,
    )

    assert oc.replies == [("per_q", "once", None)]
    assert bot.keyboards == []


async def test_question_asked_sends_inline_questions_and_replies() -> None:
    pending_questions = PendingQuestions()
    oc = PermissionOpenCode(
        [
            _msg_updated("assistant", AID),
            _question("q_1"),
            "WAIT_QUESTION_REPLY",
            _text_part(AID, "thanks"),
            _ev("session.idle", sessionID=SID),
        ]
    )
    bot = FakeBot()
    task = asyncio.create_task(
        stream_reply(
            bot=bot,
            backend=OpenCodeBackend(oc),
            session_id=SID,
            chat_id=1,
            thread_id=99,
            prompt="x",
            directory="/work/proj",
            pending_questions=pending_questions,
            draft_interval=0.01,
        )
    )

    for _ in range(200):
        if len(bot.keyboards) >= 2:
            break
        await asyncio.sleep(0.01)
    assert len(bot.keyboards) == 2
    assert _question_callback(bot.keyboards[0], "Type your own answer").startswith("qstc:")
    first = _question_callback(bot.keyboards[0], "Sunny")
    second = _question_callback(bot.keyboards[1], "Chips")
    _, token, q_index, o_index = first.split(":")
    assert pending_questions.resolve(token, int(q_index), int(o_index)) is True
    _, token, q_index, o_index = second.split(":")
    assert pending_questions.resolve(token, int(q_index), int(o_index)) is True

    await task
    assert oc.question_replies == [("q_1", [["Sunny"], ["Chips"]])]
    assert oc.question_rejections == []


async def test_question_asked_multi_select_preserves_multiple_answers() -> None:
    pending_questions = PendingQuestions()
    oc = PermissionOpenCode(
        [
            _msg_updated("assistant", AID),
            _question("q_1", multiple=True),
            "WAIT_QUESTION_REPLY",
            _text_part(AID, "thanks"),
            _ev("session.idle", sessionID=SID),
        ]
    )
    bot = FakeBot()
    task = asyncio.create_task(
        stream_reply(
            bot=bot,
            backend=OpenCodeBackend(oc),
            session_id=SID,
            chat_id=1,
            thread_id=99,
            prompt="x",
            directory="/work/proj",
            pending_questions=pending_questions,
            draft_interval=0.01,
        )
    )

    for _ in range(200):
        if len(bot.keyboards) >= 2:
            break
        await asyncio.sleep(0.01)
    assert len(bot.keyboards) == 2
    assert _question_callback(bot.keyboards[0], "☐ Sunny")
    assert _question_callback(bot.keyboards[0], "Done").startswith("qstd:")
    first = _question_callback(bot.keyboards[0], "☐ Sunny")
    second = _question_callback(bot.keyboards[0], "☐ Rainy")
    _, token, q_index, o_index = first.split(":")
    assert pending_questions.toggle(token, int(q_index), int(o_index)) is True
    _, token, q_index, o_index = second.split(":")
    assert pending_questions.toggle(token, int(q_index), int(o_index)) is True
    assert pending_questions.finish_multi(token, 0) is True
    first = _question_callback(bot.keyboards[1], "☐ Chips")
    _, token, q_index, o_index = first.split(":")
    assert pending_questions.toggle(token, int(q_index), int(o_index)) is True
    assert pending_questions.finish_multi(token, 1) is True

    await task
    assert oc.question_replies == [("q_1", [["Sunny", "Rainy"], ["Chips"]])]
    assert oc.question_rejections == []


class PacedQuestionOpenCode(PermissionOpenCode):
    """PermissionOpenCode + the ``"SLEEP"`` sentinel, so answer bubbles are
    created mid-stream and the question posts *below* an already-open bubble."""

    async def events(self, *, directory=None, ready=None):  # type: ignore[override]
        self.events_directory = directory
        if ready is not None:
            ready.set()
        for event in self._script:
            if event == "SLEEP":
                await asyncio.sleep(0.05)
                continue
            if event == "WAIT_QUESTION_REPLY":
                await self._question_replied.wait()
                continue
            yield event


async def test_stream_reply_answer_streamed_before_a_question_re_anchors_below_it() -> None:
    # Regression: an answer bubble opened before a question was edited in place
    # *above* the question as the answer continued, forcing the user to scroll up.
    # The bubble must re-anchor below the question so the stream reads in order.
    pending_questions = PendingQuestions()
    oc = PacedQuestionOpenCode(
        [
            _msg_updated("assistant", AID),
            _text_part(AID, "Here is some context."),
            "SLEEP",  # answer bubble created BEFORE the question
            _question("q_1"),
            "WAIT_QUESTION_REPLY",
            _text_part(AID, "Here is some context. And the answer."),
            "SLEEP",  # continued answer must land below the question, not above
            _ev("session.idle", sessionID=SID),
        ]
    )
    bot = TimelineBot()
    task = asyncio.create_task(
        stream_reply(
            bot=bot,
            backend=OpenCodeBackend(oc),
            session_id=SID,
            chat_id=-1001234567890,  # supergroup → live-edit streaming
            thread_id=99,
            prompt="x",
            directory="/work/proj",
            pending_questions=pending_questions,
            draft_interval=0.01,
        )
    )
    for _ in range(200):
        if len(bot.keyboards) >= 2:
            break
        await asyncio.sleep(0.01)
    for keyboard, label in ((bot.keyboards[0], "Sunny"), (bot.keyboards[1], "Chips")):
        _, token, q_index, o_index = _question_callback(keyboard, label).split(":")
        assert pending_questions.resolve(token, int(q_index), int(o_index)) is True
    await task

    sends = [op for op in bot.timeline if op[0] == "send"]
    answer_bubble_id = sends[0][1]
    question_ids = [op[1] for op in sends if op[2].startswith("❓")]
    # The pre-question bubble is deleted, never edited in place above the question…
    assert ("delete", answer_bubble_id, "") in bot.timeline
    assert not any(op[0] == "edit" and op[1] == answer_bubble_id for op in bot.timeline)
    # …and the final answer is re-sent below the questions (a larger, later id).
    last_send = [op for op in bot.timeline if op[0] == "send"][-1]
    assert last_send[2] == "Here is some context. And the answer."
    assert last_send[1] > max(question_ids)


# --- plan_exit questions ("View plan" Mini App button) ------------------------


def _plan_question(request_id: str, plan_rel: str = ".opencode/plans/1-x.md") -> dict[str, object]:
    return _ev(
        "question.asked",
        id=request_id,
        sessionID=SID,
        questions=[
            {
                "question": (
                    f"Plan at {plan_rel} is complete. Would you like to switch to the "
                    "build agent and start implementing?"
                ),
                "header": "Build Agent",
                "custom": False,
                "options": [
                    {"label": "Yes", "description": "Switch to build agent"},
                    {"label": "No", "description": "Keep planning"},
                ],
            }
        ],
        tool={"messageID": AID, "callID": "cp"},
    )


def test_plan_path_from_question_resolves_relative_path() -> None:
    request = {
        "questions": [{"question": "Plan at .opencode/plans/1-x.md is complete. Switch?"}],
        "tool": {"messageID": AID, "callID": "cp"},
    }
    tool_parts = {"cp": ("plan_exit", {}, "running")}
    assert (
        plan_path_from_question(request, tool_parts, "/work/proj")
        == "/work/proj/.opencode/plans/1-x.md"
    )


def test_plan_path_from_question_resolves_upward_relative_path() -> None:
    # Non-git directories: OpenCode renders the global plans dir relative to the
    # worktree, which goes upward.
    request = {"questions": [{"question": "Plan at ../../.local/x.md is complete."}]}
    assert plan_path_from_question(request, {}, "/home/u/proj") == "/home/.local/x.md"


def test_plan_path_from_question_rejects_other_tools() -> None:
    # The text matches, but the owning tool (by callID) is not plan_exit.
    request = {
        "questions": [{"question": "Plan at foo.md is complete, just quoting docs."}],
        "tool": {"messageID": AID, "callID": "cq"},
    }
    tool_parts = {"cq": ("question", {}, "running")}
    assert plan_path_from_question(request, tool_parts, "/work/proj") is None


def test_plan_path_from_question_none_for_ordinary_questions() -> None:
    request = {"questions": [{"question": "Pick a weather."}]}
    assert plan_path_from_question(request, {}, "/work/proj") is None


async def test_stream_reply_subscribes_before_prompting() -> None:
    # If the stream is never established, we must not prompt into a dead sub.
    bot = FakeBot()

    class NeverReady(FakeOpenCode):
        async def events(self, *, directory: str | None = None, ready: asyncio.Event | None = None):
            raise RuntimeError("stream failed to open")
            yield  # pragma: no cover  (makes this an async generator)

    oc = NeverReady([])
    try:
        await stream_reply(
            bot=bot,
            backend=OpenCodeBackend(oc),
            session_id=SID,
            chat_id=1,
            thread_id=99,
            prompt="hello",
            draft_interval=0.01,
        )
    except RuntimeError:
        pass
    assert oc.prompted is False


# --- sticky plan mode (/plan): agent forwarding + on_plan_approved ------------
async def _run_plan_question_turn(answer_label: str, tmp_path) -> list[str]:
    """Drive a plan_exit question to ``answer_label``; return on_plan_approved calls."""
    plan_file = tmp_path / ".opencode" / "plans" / "1-x.md"
    plan_file.parent.mkdir(parents=True)
    plan_file.write_text("# The plan")

    pending_questions = PendingQuestions()
    oc = PermissionOpenCode(
        [
            _msg_updated("assistant", AID),
            _tool_part("cp", "plan_exit", {"status": "running", "input": {}}),
            _plan_question("q_plan"),
            "WAIT_QUESTION_REPLY",
            _ev("session.idle", sessionID=SID),
        ]
    )
    bot = FakeBot()
    approved: list[str] = []

    task = asyncio.create_task(
        stream_reply(
            bot=bot,
            backend=OpenCodeBackend(oc),
            session_id=SID,
            chat_id=1,
            thread_id=99,
            prompt="x",
            directory=str(tmp_path),
            pending_questions=pending_questions,
            on_plan_approved=lambda: approved.append("cleared"),
            draft_interval=0.01,
        )
    )
    for _ in range(200):
        if bot.keyboards:
            break
        await asyncio.sleep(0.01)
    assert bot.keyboards
    callback = _question_callback(bot.keyboards[0], answer_label)
    _, token, q_index, o_index = callback.split(":")
    assert pending_questions.resolve(token, int(q_index), int(o_index)) is True
    await task
    assert oc.question_replies == [("q_plan", [[answer_label]])]
    return approved


# --- mid-turn follow-up (TurnStepFinished) -----------------------------------


class _ScriptedBackend:
    """Yields a fixed list of normalized events, so the streamer's handling of a
    mid-turn step boundary can be driven directly (no backend translation)."""

    supports_streaming_input = True

    def __init__(self, events: list) -> None:
        self._events = events

    def run_turn(self, turn):
        events = self._events

        async def gen():
            for event in events:
                yield event

        return gen()

    async def reply_permission(self, *a, **k) -> None:  # pragma: no cover - unused
        pass

    async def reply_question(self, *a, **k) -> None:  # pragma: no cover - unused
        pass

    async def reject_question(self, *a, **k) -> None:  # pragma: no cover - unused
        pass

    async def abort(self, *a, **k) -> None:  # pragma: no cover - unused
        pass


async def test_stream_reply_finalizes_each_step_on_turn_step_finished() -> None:
    # A folded-in follow-up arrives as TurnStepFinished between two responses:
    # the first answer must be committed as its own message *before* the second
    # step streams, not demoted to progress narration by the next step's text.
    from balam.agent.events import (
        ReasoningUpdated,
        SessionStarted,
        TextUpdated,
        TurnFinished,
        TurnStepFinished,
    )

    events = [
        SessionStarted(SID),
        TextUpdated(part_id="m1:0", text="first answer", message_id="m1"),
        TurnStepFinished(),
        ReasoningUpdated(part_id="m2:1", text="thinking about second", message_id="m2"),
        TextUpdated(part_id="m2:0", text="second answer", message_id="m2"),
        TurnFinished(),
    ]
    bot = FakeBot()
    await stream_reply(
        bot=bot,
        backend=_ScriptedBackend(events),
        session_id=SID,
        chat_id=1,
        thread_id=99,
        prompt="hello",
        draft_interval=0.01,
    )
    # Three separate messages: step 1's answer, then step 2's reasoning + answer.
    # Without the boundary finalize, "first answer" would be folded into step 2's
    # progress stream and only two messages would land.
    assert bot.messages == ["first answer", "thinking about second", "second answer"]


async def test_stream_reply_show_progress_false_sends_only_the_answer() -> None:
    # A context with show_progress: false keeps thinking and the earlier step's
    # narration (demoted to progress) out of the topic; the answer still lands.
    from balam.agent.events import (
        ReasoningUpdated,
        SessionStarted,
        TextUpdated,
        TurnFinished,
    )

    events = [
        SessionStarted(SID),
        ReasoningUpdated(part_id="m1:0", text="pondering", message_id="m1"),
        TextUpdated(part_id="m1:1", text="Let me check.", message_id="m1"),
        TextUpdated(part_id="m2:0", text="final answer", message_id="m2"),
        TurnFinished(),
    ]
    bot = FakeBot()
    await stream_reply(
        bot=bot,
        backend=_ScriptedBackend(events),
        session_id=SID,
        chat_id=1,
        thread_id=99,
        prompt="hello",
        draft_interval=0.01,
        show_progress=False,
    )
    assert bot.messages == ["final answer"]


async def test_stream_reply_reports_background_tasks_left_running() -> None:
    # A dev server started mid-turn dies with the turn's agent process, so the
    # reply has to say what was still running instead of letting it vanish.
    from balam.agent.events import (
        BackgroundTask,
        BackgroundTasksChanged,
        SessionStarted,
        TextUpdated,
        TurnFinished,
    )

    events = [
        SessionStarted(SID),
        TextUpdated(part_id="m1:0", text="Started the servers.", message_id="m1"),
        BackgroundTasksChanged(
            tasks=(
                BackgroundTask(task_id="b1", description="Start backend uvicorn server"),
                BackgroundTask(task_id="b2", description="Start frontend next dev server"),
            )
        ),
        TurnFinished(),
    ]
    bot = FakeBot()
    await stream_reply(
        bot=bot,
        backend=_ScriptedBackend(events),
        session_id=SID,
        chat_id=1,
        thread_id=99,
        prompt="start the app",
        draft_interval=0.01,
    )
    final = bot.messages[-1]  # MarkdownV2-escaped, so match punctuation-free spans
    assert "Started the servers" in final
    assert "2 background tasks were still running" in final
    assert "Start backend uvicorn server" in final
    assert "Start frontend next dev server" in final


async def test_stream_reply_omits_the_notice_once_tasks_finish() -> None:
    # Full-state semantics: an empty list means everything finished, so there is
    # nothing to warn about.
    from balam.agent.events import (
        BackgroundTask,
        BackgroundTasksChanged,
        SessionStarted,
        TextUpdated,
        TurnFinished,
    )

    events = [
        SessionStarted(SID),
        BackgroundTasksChanged(tasks=(BackgroundTask(task_id="b1", description="sleep 4"),)),
        TextUpdated(part_id="m1:0", text="Done.", message_id="m1"),
        BackgroundTasksChanged(tasks=()),
        TurnFinished(),
    ]
    bot = FakeBot()
    await stream_reply(
        bot=bot,
        backend=_ScriptedBackend(events),
        session_id=SID,
        chat_id=1,
        thread_id=99,
        prompt="run it",
        draft_interval=0.01,
    )
    assert "background task" not in bot.messages[-1]


async def test_stream_reply_background_notice_replaces_the_empty_fallback() -> None:
    # A turn that says nothing but leaves a task running is not "no output" — the
    # notice is the reply, and the fallback must not mask it.
    from balam.agent.events import (
        BackgroundTask,
        BackgroundTasksChanged,
        SessionStarted,
        TurnFinished,
    )

    events = [
        SessionStarted(SID),
        BackgroundTasksChanged(
            tasks=(BackgroundTask(task_id="b1", description="Start dev server"),)
        ),
        TurnFinished(),
    ]
    bot = FakeBot()
    await stream_reply(
        bot=bot,
        backend=_ScriptedBackend(events),
        session_id=SID,
        chat_id=1,
        thread_id=99,
        prompt="start it",
        draft_interval=0.01,
    )
    final = bot.messages[-1]
    assert "1 background task was still running" in final
    assert "Start dev server" in final
    assert "without producing any text" not in final


# --- unattended turns: a scheduled run has nobody to ask (ADR-0016) -----------


async def test_unattended_denies_instead_of_showing_a_keyboard() -> None:
    # The wedge this prevents: the keyboard has no timeout, so at 07:30 the turn
    # would park forever holding the topic's running slot.
    pending = PendingApprovals()
    oc = PermissionOpenCode(
        [
            _msg_updated("assistant", AID),
            _tool_part("c1", "bash", {"status": "running", "input": {"command": "rm -rf /"}}),
            _permission("per_1", "c1", category="bash"),
            "WAIT_REPLY",
            _ev("session.idle", sessionID=SID),
        ]
    )
    bot = FakeBot()
    await stream_reply(
        bot=bot,
        backend=OpenCodeBackend(oc),
        session_id=SID,
        chat_id=1,
        thread_id=99,
        prompt="x",
        directory="/work/proj",
        pending=pending,
        allowed_dirs=["/work/proj"],
        draft_interval=0.01,
        unattended=True,
    )
    # Refused outright, and the agent is told why so it can finish the turn.
    assert len(oc.replies) == 1
    request_id, reply, message = oc.replies[0]
    assert (request_id, reply) == ("per_1", "reject")
    assert "scheduled" in (message or "")
    assert bot.keyboards == []
    # And the owner can read in the morning what it wanted.
    assert any("🚫" in text and "bash" in text.lower() for text in bot.messages)


async def test_unattended_still_auto_allows_an_in_workspace_read() -> None:
    # The Chaska brief's behaviour, preserved exactly.
    pending = PendingApprovals()
    oc = PermissionOpenCode(
        [
            _msg_updated("assistant", AID),
            _tool_part(
                "c1", "read", {"status": "running", "input": {"filePath": "/work/proj/a.py"}}
            ),
            _permission("per_1", "c1", category="read"),
            "WAIT_REPLY",
            _ev("session.idle", sessionID=SID),
        ]
    )
    bot = FakeBot()
    await stream_reply(
        bot=bot,
        backend=OpenCodeBackend(oc),
        session_id=SID,
        chat_id=1,
        thread_id=99,
        prompt="x",
        directory="/work/proj",
        pending=pending,
        allowed_dirs=["/work/proj"],
        draft_interval=0.01,
        unattended=True,
    )
    assert oc.replies == [("per_1", "once", None)]
    assert bot.keyboards == []
    assert not any("🚫" in text for text in bot.messages)


async def test_unattended_rejects_a_question_instead_of_awaiting_an_answer() -> None:
    # asyncio.gather over the question futures has no timeout either.
    pending_questions = PendingQuestions()
    oc = PermissionOpenCode(
        [
            _msg_updated("assistant", AID),
            _question("q_1"),
            "WAIT_QUESTION_REPLY",
            _ev("session.idle", sessionID=SID),
        ]
    )
    bot = FakeBot()
    await stream_reply(
        bot=bot,
        backend=OpenCodeBackend(oc),
        session_id=SID,
        chat_id=1,
        thread_id=99,
        prompt="x",
        directory="/work/proj",
        pending=PendingApprovals(),
        pending_questions=pending_questions,
        allowed_dirs=["/work/proj"],
        draft_interval=0.01,
        unattended=True,
    )
    assert oc.question_rejections == ["q_1"]
    assert oc.question_replies == []
    assert bot.keyboards == []
    assert any("🚫" in text and "question" in text for text in bot.messages)


# --- failure and cancellation paths ------------------------------------------
#
# The agent blocks on a permission or question until Balam answers it. Every way
# the prompt can fail must still send *some* answer, or the turn hangs forever
# holding its session. These cover the paths that do that unblocking.


class _RejectingBot(FakeBot):
    """A bot whose keyboard sends fail — MarkdownV2 first, optionally always."""

    def __init__(self, *, fail_all: bool = False) -> None:
        super().__init__()
        self.fail_all = fail_all
        self.attempts = 0

    async def send_message(
        self, *, text: str, reply_markup: object = None, **kwargs: object
    ) -> None:
        if reply_markup is not None:
            self.attempts += 1
            # The first attempt is the MarkdownV2 one; it always fails here.
            if self.fail_all or self.attempts == 1:
                raise RuntimeError("Bad Request: can't parse entities")
        await super().send_message(text=text, reply_markup=reply_markup, **kwargs)


async def _run_permission(bot: FakeBot, oc: PermissionOpenCode) -> None:
    await stream_reply(
        bot=bot,
        backend=OpenCodeBackend(oc),
        session_id=SID,
        chat_id=1,
        thread_id=99,
        prompt="x",
        directory="/work/proj",
        pending=PendingApprovals(),
        allowed_dirs=["/work/proj"],
        draft_interval=0.01,
    )


def _out_of_scope_permission_script() -> list[object]:
    return [
        _msg_updated("assistant", AID),
        _tool_part("c1", "read", {"status": "running", "input": {"filePath": "/etc/hosts"}}),
        _permission("per_1", "c1", category="read"),
        "WAIT_REPLY",
        _ev("session.idle", sessionID=SID),
    ]


async def test_approval_keyboard_retries_in_plain_text_when_markdown_fails() -> None:
    """A MarkdownV2 parse failure must not lose the prompt — retry it plain."""
    oc = PermissionOpenCode(_out_of_scope_permission_script())
    bot = _RejectingBot()
    task = asyncio.create_task(_run_permission(bot, oc))
    for _ in range(300):
        if bot.keyboards:
            break
        await asyncio.sleep(0.01)
    assert bot.keyboards, "expected the plain-text retry to deliver a keyboard"
    assert bot.attempts == 2, "MarkdownV2 attempt then a plain retry"
    # The retry still carries a usable approval token, so the owner can answer.
    assert _token_from_keyboard(bot.keyboards[0])
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await task


async def test_approval_denies_when_the_keyboard_cannot_be_sent_at_all() -> None:
    """If even the plain retry fails there is no way to ask, so deny rather than
    leave the agent blocked on a permission that will never be answered.

    The timeout is the point of the test, not boilerplate: without the deny the
    turn does not fail, it *hangs* on a permission nobody can answer. Bounding it
    makes that regression fail fast instead of stalling the suite.
    """
    oc = PermissionOpenCode(_out_of_scope_permission_script())
    bot = _RejectingBot(fail_all=True)
    async with asyncio.timeout(10):
        await _run_permission(bot, oc)
    assert oc.replies == [("per_1", "reject", "Could not prompt the user.")]
    assert bot.keyboards == []


async def test_cancelling_a_turn_answers_the_pending_permission() -> None:
    """/cancel tears the turn down while the owner has not answered. The agent is
    still blocked on that permission, so cancellation must reply too."""
    pending = PendingApprovals()
    oc = PermissionOpenCode(_out_of_scope_permission_script())
    bot = FakeBot()
    task = asyncio.create_task(
        stream_reply(
            bot=bot,
            backend=OpenCodeBackend(oc),
            session_id=SID,
            chat_id=1,
            thread_id=99,
            prompt="x",
            directory="/work/proj",
            pending=pending,
            allowed_dirs=["/work/proj"],
            draft_interval=0.01,
        )
    )
    for _ in range(300):
        if bot.keyboards:
            break
        await asyncio.sleep(0.01)
    assert bot.keyboards, "expected an approval keyboard"

    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task

    assert oc.replies == [("per_1", "reject", "Cancelled.")]


async def test_cancelling_a_turn_rejects_a_pending_question() -> None:
    """Same contract for the question tool: a cancelled turn must not leave the
    agent waiting on an answer that can no longer arrive."""
    pending_questions = PendingQuestions()
    oc = PermissionOpenCode(
        [
            _msg_updated("assistant", AID),
            _question("q_1"),
            "WAIT_QUESTION_REPLY",
            _ev("session.idle", sessionID=SID),
        ]
    )
    bot = FakeBot()
    task = asyncio.create_task(
        stream_reply(
            bot=bot,
            backend=OpenCodeBackend(oc),
            session_id=SID,
            chat_id=1,
            thread_id=99,
            prompt="x",
            directory="/work/proj",
            pending=PendingApprovals(),
            pending_questions=pending_questions,
            allowed_dirs=["/work/proj"],
            draft_interval=0.01,
        )
    )
    for _ in range(300):
        if bot.keyboards:
            break
        await asyncio.sleep(0.01)
    assert bot.keyboards, "expected a question keyboard"

    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task

    assert oc.question_rejections == ["q_1"]
    assert oc.question_replies == []


# --- the boundary through an out-of-process agent host (ADR-0019) ---------------


class _ResolvingHost:
    in_process = False

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[list[str]] = []

    async def resolve_paths(self, paths):
        paths = list(paths)
        self.calls.append(paths)
        if self.fail:
            raise RuntimeError("helper timed out")
        return {p: p for p in paths}


def _read_events(*paths: str) -> list:
    events: list = [_msg_updated("assistant", AID)]
    for i, path in enumerate(paths):
        events += [
            _tool_part(f"c{i}", "read", {"status": "running", "input": {"filePath": path}}),
            _permission(f"per_{i}", f"c{i}", category="read"),
            "WAIT_REPLY",
        ]
    return [*events, _ev("session.idle", sessionID=SID)]


async def test_boundary_resolves_through_the_host() -> None:
    host = _ResolvingHost()
    oc = PermissionOpenCode(_read_events("/work/proj/a.py"))
    await stream_reply(
        bot=FakeBot(),
        backend=OpenCodeBackend(oc),
        session_id=SID,
        chat_id=1,
        thread_id=99,
        prompt="x",
        directory="/work/proj",
        pending=PendingApprovals(),
        allowed_dirs=["/work/proj"],
        draft_interval=0.01,
        unattended=True,
        host=host,
    )
    assert [reply for _, reply, _ in oc.replies] == ["once"]
    assert host.calls == [["/work/proj/a.py", "/work/proj"]]


async def test_boundary_host_error_is_denied_when_unattended() -> None:
    oc = PermissionOpenCode(_read_events("/work/proj/a.py"))
    bot = FakeBot()
    await stream_reply(
        bot=bot,
        backend=OpenCodeBackend(oc),
        session_id=SID,
        chat_id=1,
        thread_id=99,
        prompt="x",
        directory="/work/proj",
        pending=PendingApprovals(),
        allowed_dirs=["/work/proj"],
        draft_interval=0.01,
        unattended=True,
        host=_ResolvingHost(fail=True),
    )
    assert [reply for _, reply, _ in oc.replies] == ["reject"]


async def test_backend_notice_is_posted() -> None:
    from balam.agent.events import Notice, TurnFinished

    bot = FakeBot()
    await stream_reply(
        bot=bot,
        backend=_ScriptedBackend([Notice("Attachments could not be saved"), TurnFinished()]),
        session_id=SID,
        chat_id=1,
        thread_id=99,
        prompt="x",
        draft_interval=0.01,
    )
    assert any("Attachments could not be saved" in text for text in bot.messages)
