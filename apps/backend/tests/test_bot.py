import asyncio
import contextlib
from datetime import UTC, datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from telegram import Chat, Message, MessageEntity, PhotoSize, Update, User
from telegram.error import BadRequest
from telegram.ext import CallbackQueryHandler, CommandHandler, JobQueue, MessageHandler

from balam import schedules
from balam.agent.events import BackgroundTask
from balam.agent.opencode_backend import OpenCodeBackend
from balam.approvals import Choice, PendingApprovals, PendingPicks, PendingQuestions
from balam.auth import is_allowed_user
from balam.bot import (
    BOT_COMMANDS,
    _handle_message,
    build_application,
    register_commands,
)
from balam.callbacks import (
    handle_approval_callback,
    handle_question_callback,
    handle_question_custom_callback,
    handle_question_done_callback,
)
from balam.commands.delete import (
    handle_delete_confirm_callback,
    handle_delete_page_callback,
)
from balam.commands.schedule import (
    handle_schedule,
    handle_schedule_confirm_callback,
    handle_schedule_dismiss_callback,
    handle_schedule_toggle_callback,
)
from balam.commands.session import (
    handle_cancel,
    handle_context,
    handle_effort,
    handle_model,
    handle_new,
    handle_rename,
    handle_reset,
    handle_status,
)
from balam.commands.tasks import handle_tasks
from balam.commands.views import handle_artifacts
from balam.contexts import ContextConfig, ContextsConfig
from balam.media_groups import DEBOUNCE_SECONDS, MediaGroupBuffer
from balam.message_text import (
    addresses_bot,
    forward_reply_prefix,
    forwarded_slash_command,
    mentions_bot,
    replies_to_bot,
    sender_prefix,
    strip_bot_mention,
    strip_bot_mention_from_command,
)
from balam.router import Router, TopicRef
from balam.store import SessionStore
from balam.topics import (
    MENTION_ONLY_RULE,
    auto_name_topic,
    open_topic_in_context,
    topic_link,
    topic_name,
)
from balam.turns import FOLLOW_UP_REACTION, TurnJob, TurnRegistry

OWNER = 424242
#: A second person on the allowlist (ADDITIONAL_TELEGRAM_USER_IDS).
GUEST = 515151
SUPERGROUP = -1001234567890


def test_accepts_owner_id() -> None:
    assert is_allowed_user(OWNER, (OWNER,)) is True


def test_rejects_other_id() -> None:
    assert is_allowed_user(999, (OWNER,)) is False


def test_rejects_missing_sender() -> None:
    assert is_allowed_user(None, (OWNER,)) is False


def test_does_not_treat_zero_as_wildcard() -> None:
    assert is_allowed_user(0, (OWNER,)) is False


def test_accepts_a_second_allowed_user() -> None:
    assert is_allowed_user(GUEST, (OWNER, GUEST)) is True


def test_rejects_a_stranger_when_more_than_one_user_is_allowed() -> None:
    assert is_allowed_user(GUEST + 1, (OWNER, GUEST)) is False


def test_strip_bot_mention_removes_own_mention() -> None:
    assert strip_bot_mention_from_command("/goal@balambot do it", "balambot") == "/goal do it"
    assert strip_bot_mention_from_command("/goal@BalamBot", "balambot") == "/goal"


def test_strip_bot_mention_leaves_other_text_untouched() -> None:
    # Non-commands, other bots' mentions, and missing username are all passed through.
    assert strip_bot_mention_from_command("/goal do it", "balambot") == "/goal do it"
    assert strip_bot_mention_from_command("email me @ work", "balambot") == "email me @ work"
    assert strip_bot_mention_from_command("/goal@otherbot", "balambot") == "/goal@otherbot"
    assert strip_bot_mention_from_command("/goal@balambot", None) == "/goal@balambot"


def _cmd_entity(offset: int = 0, length: int = 5):
    return MessageEntity(type=MessageEntity.BOT_COMMAND, offset=offset, length=length)


def test_forwarded_slash_command_detects_leading_command() -> None:
    msg = SimpleNamespace(text="/goal do it", entities=[_cmd_entity()])
    assert forwarded_slash_command(msg) is True


def test_forwarded_slash_command_ignores_plain_text_and_mid_text_slash() -> None:
    # Plain text, no entities, and a slash that isn't a leading BOT_COMMAND entity.
    assert forwarded_slash_command(SimpleNamespace(text="hello", entities=[])) is False
    assert forwarded_slash_command(SimpleNamespace(text="use /goal here", entities=None)) is False
    # A mention entity at offset 0 (e.g. "@someone") is not a command.
    mention = MessageEntity(type=MessageEntity.MENTION, offset=0, length=8)
    assert forwarded_slash_command(SimpleNamespace(text="@someone", entities=[mention])) is False
    # A command not at the start of the message doesn't route as a command.
    assert (
        forwarded_slash_command(SimpleNamespace(text="hi /goal", entities=[_cmd_entity(3)]))
        is False
    )


def _plain_msg(**overrides):
    """A message double with every forward/reply field absent by default."""
    base = dict(
        text="hi",
        caption=None,
        forward_origin=None,
        reply_to_message=None,
        quote=None,
        message_thread_id=5,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_forward_reply_prefix_plain_message_is_empty() -> None:
    assert forward_reply_prefix(_plain_msg()) == ""


def test_forward_reply_prefix_from_visible_user() -> None:
    origin = SimpleNamespace(sender_user=SimpleNamespace(full_name="Alice Tan", username="alice"))
    assert forward_reply_prefix(_plain_msg(forward_origin=origin)) == (
        "[Forwarded from Alice Tan (@alice)]\n"
    )


def test_forward_reply_prefix_from_hidden_user_has_no_handle() -> None:
    # A sender who hides their account exposes only a name, never a @username.
    origin = SimpleNamespace(sender_user=None, sender_user_name="Bob (hidden)")
    assert forward_reply_prefix(_plain_msg(forward_origin=origin)) == (
        "[Forwarded from Bob (hidden)]\n"
    )


def test_forward_reply_prefix_from_channel_uses_title_and_signature() -> None:
    origin = SimpleNamespace(
        sender_user=None,
        sender_user_name=None,
        sender_chat=None,
        chat=SimpleNamespace(title="Daily News", username="dailynews"),
        author_signature="Editor",
    )
    assert forward_reply_prefix(_plain_msg(forward_origin=origin)) == (
        "[Forwarded from Daily News (Editor)]\n"
    )


def test_forward_reply_prefix_reply_uses_who_and_snippet() -> None:
    reply = SimpleNamespace(
        from_user=SimpleNamespace(full_name="Bob Lee", username="bob"),
        message_id=41,
        text="let's finish the deck tomorrow",
        caption=None,
        forum_topic_created=None,
    )
    assert forward_reply_prefix(_plain_msg(reply_to_message=reply)) == (
        '[Replying to Bob Lee (@bob): "let\'s finish the deck tomorrow"]\n'
    )


# --- sender attribution: which of the chat's people is speaking (ADR-0008) ----


def test_sender_prefix_is_empty_for_the_owner() -> None:
    # A single-user deployment's prompts must be unchanged.
    msg = _plain_msg(from_user=SimpleNamespace(id=OWNER, full_name="Owner", username="owner"))
    assert sender_prefix(msg, owner_id=OWNER) == ""


def test_sender_prefix_names_a_second_user() -> None:
    msg = _plain_msg(from_user=SimpleNamespace(id=GUEST, full_name="Bob Lee", username="bob"))
    assert sender_prefix(msg, owner_id=OWNER) == "[From Bob Lee (@bob)]\n"


def test_sender_prefix_falls_back_to_the_id_when_there_is_no_name() -> None:
    msg = _plain_msg(from_user=SimpleNamespace(id=GUEST, full_name=None, username=None))
    assert sender_prefix(msg, owner_id=OWNER) == f"[From Telegram user {GUEST}]\n"


def test_sender_prefix_is_empty_without_a_sender() -> None:
    # Service messages and anonymous admins carry no usable user.
    assert sender_prefix(_plain_msg(), owner_id=OWNER) == ""


def test_forward_reply_prefix_prefers_highlighted_quote_over_full_message() -> None:
    reply = SimpleNamespace(
        from_user=SimpleNamespace(full_name="Bob Lee", username="bob"),
        message_id=41,
        text="a very long message with lots of unrelated context around it",
        caption=None,
        forum_topic_created=None,
    )
    quote = SimpleNamespace(text="9pm tomorrow")
    line = forward_reply_prefix(_plain_msg(reply_to_message=reply, quote=quote))
    assert line == '[Replying to Bob Lee (@bob): "9pm tomorrow"]\n'


def test_forward_reply_prefix_skips_forum_topic_anchor_and_service_message() -> None:
    # Replying to the topic's own opening message (id == thread id) is threading
    # bookkeeping, not a real reply.
    anchor = SimpleNamespace(
        from_user=SimpleNamespace(full_name="Owner", username=None),
        message_id=5,
        text="topic root",
        caption=None,
        forum_topic_created=None,
    )
    assert forward_reply_prefix(_plain_msg(reply_to_message=anchor, message_thread_id=5)) == ""
    # A forum service message (topic created) is skipped regardless of its id.
    service = SimpleNamespace(
        from_user=None,
        message_id=99,
        text=None,
        caption=None,
        forum_topic_created=SimpleNamespace(name="scratch"),
    )
    assert forward_reply_prefix(_plain_msg(reply_to_message=service)) == ""


def test_forward_reply_prefix_combines_forward_and_reply() -> None:
    origin = SimpleNamespace(sender_user=SimpleNamespace(full_name="Alice Tan", username="alice"))
    reply = SimpleNamespace(
        from_user=SimpleNamespace(full_name="Bob Lee", username="bob"),
        message_id=41,
        text="the deck",
        caption=None,
        forum_topic_created=None,
    )
    assert forward_reply_prefix(_plain_msg(forward_origin=origin, reply_to_message=reply)) == (
        '[Forwarded from Alice Tan (@alice)]\n[Replying to Bob Lee (@bob): "the deck"]\n'
    )


# --- /context opens a new topic -----------------------------------------------


BOT_ID = 7000000042


def test_topic_link_for_private_supergroup() -> None:
    # -100<internal> → t.me/c/<internal>/<thread> (official, all clients).
    assert topic_link(SUPERGROUP, 42) == "https://t.me/c/1234567890/42"


def test_topic_link_for_private_chat_uses_web_address() -> None:
    # Private chat with topics has no documented deep link → Telegram Web URL.
    assert topic_link(55555555, 42, bot_id=BOT_ID) == f"https://web.telegram.org/a/#{BOT_ID}_42"


def test_topic_link_none_for_private_chat_without_bot_id() -> None:
    assert topic_link(55555555, 42) is None


class _FakeOpenCode:
    def __init__(self) -> None:
        self._n = 0
        self.aborted: list[tuple[str, str | None]] = []

    async def create_session(
        self,
        title: str,
        *,
        directory: str | None = None,
        permission: list[dict[str, str]] | None = None,
        mcp: dict | None = None,
    ) -> str:
        self._n += 1
        return f"ses_{self._n}"

    async def session_exists(self, session_id: str, *, directory: str | None = None) -> bool:
        return True

    async def update_session_permission(
        self,
        session_id: str,
        *,
        directory: str | None = None,
        permission: list[dict[str, str]],
    ) -> None:
        return None

    async def abort_session(self, session_id: str, *, directory: str | None = None) -> None:
        self.aborted.append((session_id, directory))


def _router() -> Router:
    contexts = ContextsConfig(
        default_context="balam",
        contexts={
            "balam": ContextConfig(
                directory="/work/balam",
                description="Balam",
                model="anthropic/claude-opus-4-8",
                effort="high",
            ),
            "scratch": ContextConfig(directory="/work/scratch", description="Scratch"),
        },
    )
    return Router(SessionStore(":memory:"), _FakeOpenCode(), contexts)


class _FakeBot:
    def __init__(self, *, new_thread_id: int = 777, bot_id: int = BOT_ID) -> None:
        self._new_thread_id = new_thread_id
        self.id = bot_id
        self.username = "balambot"
        self.created_topics: list[tuple[int, str]] = []
        self.deleted_topics: list[tuple[int, int]] = []
        self.edited_topics: list[tuple[int, int, str]] = []
        self.sent: list[tuple[int, str, int | None]] = []

    async def create_forum_topic(self, *, chat_id: int, name: str) -> SimpleNamespace:
        self.created_topics.append((chat_id, name))
        return SimpleNamespace(message_thread_id=self._new_thread_id, name=name)

    async def send_message(
        self,
        *,
        chat_id: int,
        text: str,
        message_thread_id: int | None = None,
        **_: object,
    ) -> None:
        self.sent.append((chat_id, text, message_thread_id))

    async def edit_forum_topic(self, *, chat_id: int, message_thread_id: int, name: str) -> None:
        self.edited_topics.append((chat_id, message_thread_id, name))

    async def delete_forum_topic(self, *, chat_id: int, message_thread_id: int) -> None:
        self.deleted_topics.append((chat_id, message_thread_id))


class _FakeMessage:
    def __init__(
        self,
        chat_id: int,
        thread_id: int | None,
        *,
        is_forum: bool = False,
        text: str | None = None,
    ) -> None:
        self.chat_id = chat_id
        self.message_thread_id = thread_id
        self.chat = SimpleNamespace(is_forum=is_forum)
        self.text = text
        self.reply_to_message = None
        self.replies: list[str] = []
        self.reply_markups: list[object] = []
        self.reactions: list[object] = []

    async def reply_text(self, text: str, *, reply_markup: object = None, **_: object) -> None:
        self.replies.append(text)
        self.reply_markups.append(reply_markup)

    async def set_reaction(self, reaction: object = None, **_: object) -> None:
        self.reactions.append(reaction)


def _button_urls(message: _FakeMessage) -> list[str]:
    """Every URL carried by an inline-keyboard button across the message's replies."""
    urls: list[str] = []
    for markup in message.reply_markups:
        if markup is None:
            continue
        for row in markup.inline_keyboard:
            urls.extend(button.url for button in row if button.url)
    return urls


def _update_context(
    bot: _FakeBot,
    router: Router,
    message: _FakeMessage,
    args: list[str],
    *,
    turns: TurnRegistry | None = None,
):
    """An (update, context) pair for a command handler. ``turns`` wires the turn
    machinery too, for commands that also run a prompt (``/new <ctx> <prompt>``)."""
    update = SimpleNamespace(message=message)
    bot_data: dict[str, object] = {"router": router}
    if turns is not None:
        bot_data.update(
            {
                "turns": turns,
                "backend": OpenCodeBackend(_FakeOpenCode()),
                "pending": PendingApprovals(),
            }
        )
    context = SimpleNamespace(
        application=SimpleNamespace(bot_data=bot_data),
        bot=bot,
        args=args,
    )
    return update, context


async def test_context_switch_opens_new_topic_and_links_to_it() -> None:
    router = _router()
    bot = _FakeBot(new_thread_id=777)
    message = _FakeMessage(SUPERGROUP, thread_id=5)
    update, context = _update_context(bot, router, message, ["scratch"])

    await handle_context(update, context)

    # A new topic is created for the context (not a rebind of thread 5).
    assert bot.created_topics == [(SUPERGROUP, "scratch")]
    # Its session is bound to the new thread, in the scratch workspace.
    assert router.current_context_name(TopicRef(SUPERGROUP, 777, "t")) == "scratch"
    # The new topic is greeted (a message into thread 777).
    assert any(thread == 777 for _chat, _text, thread in bot.sent)
    # A one-tap link to the new topic is handed back as an inline URL button.
    assert "https://t.me/c/1234567890/777" in _button_urls(message)


async def test_context_switch_in_private_chat_links_via_web() -> None:
    # The real environment: a private bot↔owner DM (positive chat id), where the
    # one-tap link is the Telegram Web address built from the bot's id.
    router = _router()
    bot = _FakeBot(new_thread_id=723639, bot_id=BOT_ID)
    message = _FakeMessage(55555555, thread_id=723626)  # fake owner user id
    update, context = _update_context(bot, router, message, ["scratch"])

    await handle_context(update, context)

    assert bot.created_topics == [(55555555, "scratch")]
    assert f"https://web.telegram.org/a/#{BOT_ID}_723639" in _button_urls(message)


async def test_context_switch_from_general_also_opens_a_topic() -> None:
    router = _router()
    bot = _FakeBot(new_thread_id=900)
    message = _FakeMessage(SUPERGROUP, thread_id=None)  # General
    update, context = _update_context(bot, router, message, ["scratch"])

    await handle_context(update, context)

    assert bot.created_topics == [(SUPERGROUP, "scratch")]
    assert router.current_context_name(TopicRef(SUPERGROUP, 900, "t")) == "scratch"


async def test_unknown_context_is_rejected_without_creating_a_topic() -> None:
    router = _router()
    bot = _FakeBot()
    message = _FakeMessage(SUPERGROUP, thread_id=5)
    update, context = _update_context(bot, router, message, ["nope"])

    await handle_context(update, context)

    assert bot.created_topics == []
    assert any("Unknown context" in reply for reply in message.replies)


# --- /new, /status, /cancel ---------------------------------------------------


def _session_cmd_env(message: _FakeMessage, args: list[str] | None = None):
    """An (update, context) pair wired with router + opencode + turns, plus the
    bare opencode/turns/router handles for assertions."""
    opencode = _FakeOpenCode()
    contexts = ContextsConfig(
        default_context="balam",
        contexts={
            "balam": ContextConfig(
                directory="/work/balam",
                description="Balam",
                model="anthropic/claude-opus-4-8",
                effort="high",
            ),
        },
    )
    router = Router(SessionStore(":memory:"), opencode, contexts)
    turns = TurnRegistry()
    update = SimpleNamespace(message=message)
    context = SimpleNamespace(
        application=SimpleNamespace(
            bot_data={
                "router": router,
                "backend": OpenCodeBackend(opencode),
                "turns": turns,
                "config": SimpleNamespace(agent_backend="opencode"),
            }
        ),
        args=args or [],
    )
    return update, context, router, opencode, turns


def _sleeping_turn(turns: TurnRegistry, chat_id: int, thread_id: int | None, session_id: str):
    """Register a never-finishing turn (a parked task) for a topic; return it."""
    task = asyncio.ensure_future(asyncio.Event().wait())
    turns.register(chat_id, thread_id, task, session_id, "/work/balam")
    return task


async def test_new_opens_a_new_topic_in_the_current_context() -> None:
    # /new mirrors /context <name>, but reuses the current topic's context.
    router = _router()
    bot = _FakeBot(new_thread_id=900)
    await router.create_topic_session(SUPERGROUP, 5, "scratch", "scratch")  # current topic
    message = _FakeMessage(SUPERGROUP, thread_id=5)
    update, context = _update_context(bot, router, message, [])

    await handle_new(update, context)

    # A brand-new topic is created, bound to the same context as the current one.
    assert bot.created_topics == [(SUPERGROUP, "scratch")]
    assert router.current_context_name(TopicRef(SUPERGROUP, 900, "t")) == "scratch"
    # The current topic is left untouched — its session is preserved.
    assert router.current_session_id(TopicRef(SUPERGROUP, 5, "t")) is not None
    # A one-tap link to the new topic is handed back.
    assert "https://t.me/c/1234567890/900" in _button_urls(message)


# --- topic naming -------------------------------------------------------------


async def test_first_message_auto_names_existing_topic(monkeypatch) -> None:
    async def fake_stream_reply(**_: object) -> None:
        return None

    monkeypatch.setattr("balam.turns.stream_reply", fake_stream_reply)

    router = _router()
    bot = _FakeBot()
    message = SimpleNamespace(
        chat_id=SUPERGROUP,
        message_thread_id=5,
        chat=SimpleNamespace(is_forum=True),
        photo=[],
        document=None,
        text="Please inspect the failing backend tests and fix them",
        caption=None,
        reply_to_message=None,
    )
    update, context, turns = _message_env(message, bot, router=router)

    await _handle_message(update, context)
    turn = turns.get(SUPERGROUP, 5)
    assert turn is not None
    await turn.task

    assert bot.edited_topics == [
        (SUPERGROUP, 5, "balam: Please inspect the failing backend tests and fix them")
    ]
    assert router.topic_auto_named(TopicRef(SUPERGROUP, 5, "t")) is True


async def test_first_message_does_not_auto_name_twice(monkeypatch) -> None:
    async def fake_stream_reply(**_: object) -> None:
        return None

    monkeypatch.setattr("balam.turns.stream_reply", fake_stream_reply)

    router = _router()
    bot = _FakeBot()
    message = SimpleNamespace(
        chat_id=SUPERGROUP,
        message_thread_id=5,
        chat=SimpleNamespace(is_forum=True),
        photo=[],
        document=None,
        text="first",
        caption=None,
        reply_to_message=None,
    )
    update, context, turns = _message_env(message, bot, router=router)

    await _handle_message(update, context)
    first_turn = turns.get(SUPERGROUP, 5)
    assert first_turn is not None
    await first_turn.task
    message.text = "second"
    await _handle_message(update, context)
    second_turn = turns.get(SUPERGROUP, 5)
    assert second_turn is not None
    await second_turn.task

    assert bot.edited_topics == [(SUPERGROUP, 5, "balam: first")]


async def test_general_message_creates_named_topic_in_current_context(monkeypatch) -> None:
    captured: dict[str, object] = {}

    async def fake_stream_reply(**kwargs: object) -> None:
        captured.update(kwargs)

    monkeypatch.setattr("balam.turns.stream_reply", fake_stream_reply)

    router = _router()
    bot = _FakeBot(new_thread_id=901)
    message = SimpleNamespace(
        chat_id=SUPERGROUP,
        message_thread_id=None,
        chat=SimpleNamespace(is_forum=True),
        photo=[],
        document=None,
        text="Start a focused topic from General",
        caption=None,
        reply_to_message=None,
        replies=[],
        reply_markups=[],
    )

    async def reply_text(text: str, *, reply_markup: object = None, **_: object) -> None:
        message.replies.append(text)
        message.reply_markups.append(reply_markup)

    message.reply_text = reply_text
    update, context, turns = _message_env(message, bot, router=router)

    await _handle_message(update, context)
    turn = turns.get(SUPERGROUP, 901)
    assert turn is not None
    await turn.task

    assert bot.created_topics == [(SUPERGROUP, "balam: Start a focused topic from General")]
    assert router.current_context_name(TopicRef(SUPERGROUP, 901, "t")) == "balam"
    assert router.topic_auto_named(TopicRef(SUPERGROUP, 901, "t")) is True
    assert captured["thread_id"] == 901
    assert "https://t.me/c/1234567890/901" in _button_urls(message)


async def test_rename_changes_current_topic_and_blocks_auto_name() -> None:
    router = _router()
    bot = _FakeBot()
    await router.create_topic_session(SUPERGROUP, 5, "balam", "balam")
    message = _FakeMessage(SUPERGROUP, thread_id=5)
    update, context = _update_context(bot, router, message, ["Build", "fix"])

    await handle_rename(update, context)

    assert bot.edited_topics == [(SUPERGROUP, 5, "Build fix")]
    assert router.topic_auto_named(TopicRef(SUPERGROUP, 5, "t")) is True
    assert "Renamed topic" in message.replies[-1]


async def test_rename_requires_name() -> None:
    router = _router()
    bot = _FakeBot()
    message = _FakeMessage(SUPERGROUP, thread_id=5)
    update, context = _update_context(bot, router, message, [])

    await handle_rename(update, context)

    assert bot.edited_topics == []
    assert "Usage" in message.replies[-1]


def test_topic_name_truncates_to_telegram_limit() -> None:
    name = topic_name("balam", "x" * 200)

    assert len(name) == 128
    assert name.startswith("balam: ")
    assert name.endswith("...")


def test_topic_name_renders_the_contexts_template() -> None:
    assert topic_name("jambo", "fix the login bug", template="{summary}") == "fix the login bug"
    assert (
        topic_name("jambo", "fix the login bug", template="[{context}] {summary}")
        == "[jambo] fix the login bug"
    )
    # The empty-message fallbacks still apply.
    assert topic_name("jambo", "   ", template="{summary}") == "message"
    assert topic_name("jambo", "", has_files=True, template="{summary}") == "attachment"


def test_topic_name_truncates_a_custom_template_to_the_limit() -> None:
    # The ellipsis eats the message, not the template around it.
    name = topic_name("jambo", "x" * 200, template="{summary}")
    assert len(name) == 128
    assert name == "x" * 125 + "..."

    wrapped = topic_name("jambo", "x" * 200, template="[{context}] {summary} ★")
    assert len(wrapped) == 128
    assert wrapped.startswith("[jambo] x")
    assert wrapped.endswith("... ★")

    # Even a template whose fixed parts alone overflow stays inside the cap.
    assert len(topic_name("j" * 200, "hello", template="{context}: {summary}")) == 128


def _jambo_router() -> Router:
    """A router whose ``jambo`` context titles its topics with the message alone."""
    contexts = ContextsConfig(
        default_context="balam",
        contexts={
            "balam": ContextConfig(directory="/work/balam", description="Balam"),
            "jambo": ContextConfig(
                directory="/work/jambo",
                description="Jambo",
                topic_title="{summary}",
            ),
        },
    )
    return Router(SessionStore(":memory:"), _FakeOpenCode(), contexts)


async def test_auto_naming_uses_the_bound_contexts_template() -> None:
    router = _jambo_router()
    bot = _FakeBot()
    await router.create_topic_session(SUPERGROUP, 11, "jambo", "jambo")
    ref = TopicRef(SUPERGROUP, 11, "t")

    await auto_name_topic(bot, router, ref, "jambo", "fix the login bug")

    # No "jambo: " prefix — this context asked for the message alone.
    assert bot.edited_topics == [(SUPERGROUP, 11, "fix the login bug")]
    assert router.list_topics(SUPERGROUP) == [(11, "fix the login bug", "jambo")]


async def test_auto_naming_leaves_other_contexts_prefixed() -> None:
    router = _jambo_router()
    bot = _FakeBot()
    await router.create_topic_session(SUPERGROUP, 12, "balam", "balam")

    await auto_name_topic(bot, router, TopicRef(SUPERGROUP, 12, "t"), "balam", "fix the login bug")

    assert bot.edited_topics == [(SUPERGROUP, 12, "balam: fix the login bug")]


async def test_open_topic_in_context_applies_the_template_to_a_prompt() -> None:
    router = _jambo_router()
    bot = _FakeBot(new_thread_id=913)

    thread_id, title = await open_topic_in_context(
        bot, router, SUPERGROUP, "jambo", prompt="fix the login bug"
    )

    assert (thread_id, title) == (913, "fix the login bug")
    assert bot.created_topics == [(SUPERGROUP, "fix the login bug")]


async def test_open_topic_in_context_without_a_prompt_is_still_the_context_name() -> None:
    # No message to summarize, so no template to render: the topic is the context.
    router = _jambo_router()
    bot = _FakeBot(new_thread_id=914)

    _, title = await open_topic_in_context(bot, router, SUPERGROUP, "jambo")

    assert title == "jambo"
    assert bot.created_topics == [(SUPERGROUP, "jambo")]


async def test_new_with_arg_opens_topic_in_named_context() -> None:
    # /new <name> binds the new topic to <name>, not the current topic's context.
    router = _router()
    bot = _FakeBot(new_thread_id=902)
    await router.create_topic_session(SUPERGROUP, 5, "balam", "balam")  # current topic
    message = _FakeMessage(SUPERGROUP, thread_id=5)
    update, context = _update_context(bot, router, message, ["scratch"])

    await handle_new(update, context)

    assert bot.created_topics == [(SUPERGROUP, "scratch")]
    assert router.current_context_name(TopicRef(SUPERGROUP, 902, "t")) == "scratch"


async def test_new_with_prompt_runs_it_in_the_new_topic(monkeypatch) -> None:
    # /new <ctx> <prompt> is a one-step start: open the topic, then work in it.
    captured: dict[str, object] = {}

    async def fake_stream_reply(**kwargs: object) -> None:
        captured.update(kwargs)

    monkeypatch.setattr("balam.turns.stream_reply", fake_stream_reply)

    router = _router()
    bot = _FakeBot(new_thread_id=904)
    turns = TurnRegistry()
    message = _FakeMessage(SUPERGROUP, thread_id=None, text="/new scratch check last month")
    update, context = _update_context(
        bot, router, message, ["scratch", "check", "last", "month"], turns=turns
    )

    await handle_new(update, context)
    turn = turns.get(SUPERGROUP, 904)
    assert turn is not None
    await turn.task

    # The topic is named after the prompt, like a General message would name it,
    # and bound to the requested context — not the one the command came from.
    assert bot.created_topics == [(SUPERGROUP, "scratch: check last month")]
    assert router.current_context_name(TopicRef(SUPERGROUP, 904, "t")) == "scratch"
    # The prompt runs as the new topic's first turn, in that context's directory.
    assert captured["prompt"] == "check last month"
    assert captured["thread_id"] == 904
    assert captured["directory"] == "/work/scratch"
    # Already named from the prompt, so the first turn doesn't rename it again.
    assert bot.edited_topics == []


async def test_new_with_prompt_keeps_line_breaks(monkeypatch) -> None:
    # context.args is a whitespace split; the prompt comes from the raw text.
    captured: dict[str, object] = {}

    async def fake_stream_reply(**kwargs: object) -> None:
        captured.update(kwargs)

    monkeypatch.setattr("balam.turns.stream_reply", fake_stream_reply)

    router = _router()
    bot = _FakeBot(new_thread_id=905)
    turns = TurnRegistry()
    message = _FakeMessage(SUPERGROUP, thread_id=None, text="/new scratch first line\nsecond line")
    update, context = _update_context(
        bot, router, message, ["scratch", "first", "line", "second", "line"], turns=turns
    )

    await handle_new(update, context)
    turn = turns.get(SUPERGROUP, 905)
    assert turn is not None
    await turn.task

    assert captured["prompt"] == "first line\nsecond line"


async def test_context_with_prompt_runs_it_in_the_new_topic(monkeypatch) -> None:
    captured: dict[str, object] = {}

    async def fake_stream_reply(**kwargs: object) -> None:
        captured.update(kwargs)

    monkeypatch.setattr("balam.turns.stream_reply", fake_stream_reply)

    router = _router()
    bot = _FakeBot(new_thread_id=906)
    turns = TurnRegistry()
    message = _FakeMessage(SUPERGROUP, thread_id=5, text="/context scratch tidy the notes")
    update, context = _update_context(
        bot, router, message, ["scratch", "tidy", "the", "notes"], turns=turns
    )

    await handle_context(update, context)
    turn = turns.get(SUPERGROUP, 906)
    assert turn is not None
    await turn.task

    assert bot.created_topics == [(SUPERGROUP, "scratch: tidy the notes")]
    assert captured["prompt"] == "tidy the notes"
    assert captured["thread_id"] == 906


async def test_new_without_prompt_starts_no_turn(monkeypatch) -> None:
    # The bare form is unchanged: open the topic and wait for a message.
    async def fail_stream_reply(**_: object) -> None:
        raise AssertionError("no turn should run without a prompt")

    monkeypatch.setattr("balam.turns.stream_reply", fail_stream_reply)

    router = _router()
    bot = _FakeBot(new_thread_id=907)
    turns = TurnRegistry()
    message = _FakeMessage(SUPERGROUP, thread_id=5, text="/new scratch")
    update, context = _update_context(bot, router, message, ["scratch"], turns=turns)

    await handle_new(update, context)

    assert bot.created_topics == [(SUPERGROUP, "scratch")]
    assert turns.get(SUPERGROUP, 907) is None
    assert any("Send a message to start." in text for _chat, text, _thread in bot.sent)


async def test_new_with_unknown_context_reports_error() -> None:
    router = _router()
    bot = _FakeBot(new_thread_id=903)
    message = _FakeMessage(SUPERGROUP, thread_id=5)
    update, context = _update_context(bot, router, message, ["nope"])

    await handle_new(update, context)

    assert bot.created_topics == []
    assert "Unknown context" in message.replies[-1]


async def test_new_from_unbound_topic_uses_default_context() -> None:
    router = _router()
    bot = _FakeBot(new_thread_id=901)
    message = _FakeMessage(SUPERGROUP, thread_id=None)  # General — unbound
    update, context = _update_context(bot, router, message, [])

    await handle_new(update, context)

    assert bot.created_topics == [(SUPERGROUP, "balam")]  # default_context
    assert router.current_context_name(TopicRef(SUPERGROUP, 901, "t")) == "balam"


async def test_status_reports_context_session_and_idle() -> None:
    message = _FakeMessage(SUPERGROUP, thread_id=5)
    update, context, router, _opencode, _turns = _session_cmd_env(message)
    session_id = (await router.resolve(TopicRef(SUPERGROUP, 5, "t"))).session_id

    await handle_status(update, context)

    reply = message.replies[-1]
    assert "balam" in reply
    assert session_id in reply
    assert "idle" in reply


async def test_status_reports_running_turn() -> None:
    message = _FakeMessage(SUPERGROUP, thread_id=5)
    update, context, _router, _opencode, turns = _session_cmd_env(message)
    task = _sleeping_turn(turns, SUPERGROUP, 5, "ses_running")

    await handle_status(update, context)

    assert "running" in message.replies[-1]
    task.cancel()


async def test_status_reports_effective_model_and_effort_overrides() -> None:
    message = _FakeMessage(SUPERGROUP, thread_id=5)
    update, context, router, _opencode, _turns = _session_cmd_env(message)
    router.set_model_override(SUPERGROUP, "anthropic", "claude-sonnet-4")
    router.set_effort_override(SUPERGROUP, "medium")

    await handle_status(update, context)

    reply = message.replies[-1]
    assert "Model: anthropic/claude-sonnet-4" in reply
    assert "Effort: medium" in reply


async def test_model_reports_current_effective_value() -> None:
    message = _FakeMessage(SUPERGROUP, thread_id=5)
    update, context, *_ = _session_cmd_env(message)

    await handle_model(update, context)

    reply = message.replies[-1]
    assert "Model: anthropic/claude-opus-4-8" in reply
    assert "Source: context default" in reply


async def test_model_sets_global_override_from_general() -> None:
    message = _FakeMessage(SUPERGROUP, thread_id=None, is_forum=True)  # General
    update, context, router, *_ = _session_cmd_env(message, ["anthropic/claude-sonnet-4"])

    await handle_model(update, context)

    # Applies to an unrelated topic, not just where it was typed.
    resolved = await router.resolve(TopicRef(SUPERGROUP, 5, "t"))
    assert resolved.provider == "anthropic"
    assert resolved.model == "claude-sonnet-4"
    assert "every topic" in message.replies[-1]


async def test_model_set_is_refused_outside_general() -> None:
    message = _FakeMessage(SUPERGROUP, thread_id=5)
    update, context, router, *_ = _session_cmd_env(message, ["anthropic/claude-sonnet-4"])

    await handle_model(update, context)

    assert router.model_override(SUPERGROUP) == (None, None)
    assert "General" in message.replies[-1]


async def test_model_reset_clears_global_override() -> None:
    message = _FakeMessage(SUPERGROUP, thread_id=None, is_forum=True)
    update, context, router, *_ = _session_cmd_env(message, ["reset"])
    router.set_model_override(SUPERGROUP, "anthropic", "claude-sonnet-4")

    await handle_model(update, context)

    resolved = await router.resolve(TopicRef(SUPERGROUP, 5, "t"))
    assert resolved.model == "claude-opus-4-8"
    assert "Model reset" in message.replies[-1]


async def test_model_rejects_unqualified_value() -> None:
    message = _FakeMessage(SUPERGROUP, thread_id=None, is_forum=True)
    update, context, router, *_ = _session_cmd_env(message, ["claude-sonnet-4"])

    await handle_model(update, context)

    assert router.model_override(SUPERGROUP) == (None, None)
    assert "Usage: /model" in message.replies[-1]


async def test_model_rejects_empty_model_part() -> None:
    message = _FakeMessage(SUPERGROUP, thread_id=None, is_forum=True)
    update, context, router, *_ = _session_cmd_env(message, ["anthropic/"])

    await handle_model(update, context)

    assert router.model_override(SUPERGROUP) == (None, None)
    assert "Usage: /model" in message.replies[-1]


async def test_effort_reports_current_effective_value() -> None:
    message = _FakeMessage(SUPERGROUP, thread_id=5)
    update, context, *_ = _session_cmd_env(message)

    await handle_effort(update, context)

    reply = message.replies[-1]
    assert "Effort: high" in reply
    assert "Source: context default" in reply


async def test_effort_sets_global_override_from_general() -> None:
    message = _FakeMessage(SUPERGROUP, thread_id=None, is_forum=True)
    update, context, router, *_ = _session_cmd_env(message, ["medium"])

    await handle_effort(update, context)

    resolved = await router.resolve(TopicRef(SUPERGROUP, 5, "t"))
    assert resolved.effort == "medium"


async def test_effort_set_is_refused_outside_general() -> None:
    message = _FakeMessage(SUPERGROUP, thread_id=5)
    update, context, router, *_ = _session_cmd_env(message, ["medium"])

    await handle_effort(update, context)

    assert router.effort_override(SUPERGROUP) is None
    assert "General" in message.replies[-1]


async def test_effort_reset_clears_global_override() -> None:
    message = _FakeMessage(SUPERGROUP, thread_id=None, is_forum=True)
    update, context, router, *_ = _session_cmd_env(message, ["reset"])
    router.set_effort_override(SUPERGROUP, "medium")

    await handle_effort(update, context)

    resolved = await router.resolve(TopicRef(SUPERGROUP, 5, "t"))
    assert resolved.effort == "high"
    assert "Effort reset" in message.replies[-1]


async def test_effort_rejects_unknown_value() -> None:
    message = _FakeMessage(SUPERGROUP, thread_id=None, is_forum=True)
    update, context, router, *_ = _session_cmd_env(message, ["turbo"])

    await handle_effort(update, context)

    assert router.effort_override(SUPERGROUP) is None
    assert "Unknown effort" in message.replies[-1]
    assert "xhigh" in message.replies[-1]


async def test_cancel_with_no_running_turn() -> None:
    message = _FakeMessage(SUPERGROUP, thread_id=5)
    update, context, *_ = _session_cmd_env(message)

    await handle_cancel(update, context)

    assert any("No running turn" in r for r in message.replies)


async def test_reset_swaps_the_session_and_keeps_the_topic() -> None:
    message = _FakeMessage(SUPERGROUP, thread_id=5)
    update, context, router, _opencode, _turns = _session_cmd_env(message)
    ref = TopicRef(SUPERGROUP, 5, "Invoices")
    old = (await router.resolve(ref)).session_id
    router.set_topic_title(SUPERGROUP, 5, "Invoices")

    await handle_reset(update, context)

    new = router.current_session_id(ref)
    assert new is not None and new != old
    assert router.current_context_name(ref) == "balam"
    assert router.list_topics(SUPERGROUP) == [(5, "Invoices", "balam")]
    assert any("conversation is cleared" in r for r in message.replies)


async def test_reset_on_a_topic_with_no_session_is_a_no_op() -> None:
    message = _FakeMessage(SUPERGROUP, thread_id=5)
    update, context, router, opencode, _turns = _session_cmd_env(message)

    await handle_reset(update, context)

    assert router.current_session_id(TopicRef(SUPERGROUP, 5, "t")) is None
    assert any("already fresh" in r for r in message.replies)


async def test_reset_is_refused_while_a_turn_runs() -> None:
    message = _FakeMessage(SUPERGROUP, thread_id=5)
    update, context, router, _opencode, turns = _session_cmd_env(message)
    ref = TopicRef(SUPERGROUP, 5, "t")
    old = (await router.resolve(ref)).session_id
    task = _sleeping_turn(turns, SUPERGROUP, 5, old)

    await handle_reset(update, context)

    assert router.current_session_id(ref) == old
    assert any("/cancel" in r for r in message.replies)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


def test_reset_is_a_registered_command() -> None:
    from balam.bot import BOT_COMMANDS

    assert "reset" in {c.command for c in BOT_COMMANDS}


async def test_cancel_aborts_running_turn() -> None:
    message = _FakeMessage(SUPERGROUP, thread_id=5)
    update, context, _router, opencode, turns = _session_cmd_env(message)
    task = _sleeping_turn(turns, SUPERGROUP, 5, "ses_running")

    await handle_cancel(update, context)
    await asyncio.sleep(0)  # let the fire-and-forget abort task run

    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert task.cancelled()
    assert opencode.aborted == [("ses_running", "/work/balam")]
    assert any("Cancelled" in r for r in message.replies)


# --- one-turn-per-topic queueing (ADR-0009) -----------------------------------


def _job(prompt: str) -> TurnJob:
    return TurnJob(
        prompt=prompt,
        session_id="ses_x",
        directory="/work/balam",
        provider=None,
        model=None,
        effort=None,
        allowed_dirs=["/work/balam"],
        files=[],
    )


def _text_msg(chat_id: int, thread_id: int | None, text: str) -> _FakeMessage:
    """A forum text message that ``_handle_message`` can consume end to end."""
    msg = _FakeMessage(chat_id, thread_id, is_forum=True)
    msg.photo = []
    msg.document = None
    msg.text = text
    msg.caption = None
    return msg


def test_turn_registry_queue_is_fifo_and_per_topic() -> None:
    turns = TurnRegistry()
    assert turns.queue_len(SUPERGROUP, 5) == 0
    assert turns.pop_next(SUPERGROUP, 5) is None

    assert turns.enqueue(SUPERGROUP, 5, _job("a")) == 1
    assert turns.enqueue(SUPERGROUP, 5, _job("b")) == 2
    assert turns.enqueue(SUPERGROUP, 6, _job("other")) == 1  # different topic, own queue

    assert turns.queue_len(SUPERGROUP, 5) == 2
    assert turns.pop_next(SUPERGROUP, 5).prompt == "a"
    assert turns.pop_next(SUPERGROUP, 5).prompt == "b"
    assert turns.pop_next(SUPERGROUP, 5) is None
    assert turns.queue_len(SUPERGROUP, 6) == 1

    assert turns.clear_queue(SUPERGROUP, 6) == 1
    assert turns.clear_queue(SUPERGROUP, 6) == 0


async def test_message_during_running_turn_is_queued_then_drains(monkeypatch) -> None:
    prompts: list[str] = []
    gate = asyncio.Event()
    first_started = asyncio.Event()

    async def fake_stream_reply(*, prompt: str, **_: object) -> None:
        prompts.append(prompt)
        if prompt == "first":
            first_started.set()
            await gate.wait()

    monkeypatch.setattr("balam.turns.stream_reply", fake_stream_reply)

    router = _router()
    message = _text_msg(SUPERGROUP, 5, "first")
    update, context, turns = _message_env(message, _FakeBot(), router=router)

    # The first message starts a turn straight away.
    await _handle_message(update, context)
    await asyncio.wait_for(first_started.wait(), 1)
    first_task = turns.get(SUPERGROUP, 5).task

    # A second message arriving mid-turn is queued, not run, and acknowledged.
    message.text = "second"
    await _handle_message(update, context)
    assert prompts == ["first"]
    assert turns.queue_len(SUPERGROUP, 5) == 1
    assert any("Queued" in r for r in message.replies)

    # Finishing the first turn drains the queued message onto the same session.
    gate.set()
    await first_task
    while (turn := turns.get(SUPERGROUP, 5)) is not None:
        await turn.task
    assert prompts == ["first", "second"]
    assert turns.queue_len(SUPERGROUP, 5) == 0


async def test_queued_messages_drain_in_fifo_order(monkeypatch) -> None:
    prompts: list[str] = []
    gate = asyncio.Event()
    first_started = asyncio.Event()

    async def fake_stream_reply(*, prompt: str, **_: object) -> None:
        prompts.append(prompt)
        if prompt == "first":
            first_started.set()
            await gate.wait()

    monkeypatch.setattr("balam.turns.stream_reply", fake_stream_reply)

    router = _router()
    message = _text_msg(SUPERGROUP, 5, "first")
    update, context, turns = _message_env(message, _FakeBot(), router=router)

    await _handle_message(update, context)
    await asyncio.wait_for(first_started.wait(), 1)
    first_task = turns.get(SUPERGROUP, 5).task

    message.text = "second"
    await _handle_message(update, context)
    message.text = "third"
    await _handle_message(update, context)
    assert turns.queue_len(SUPERGROUP, 5) == 2

    gate.set()
    await first_task
    while (turn := turns.get(SUPERGROUP, 5)) is not None:
        await turn.task  # each finished turn hands the slot to the next
    assert prompts == ["first", "second", "third"]


async def test_cancel_drops_queued_messages(monkeypatch) -> None:
    gate = asyncio.Event()
    first_started = asyncio.Event()

    async def fake_stream_reply(*, prompt: str, **_: object) -> None:
        if prompt == "first":
            first_started.set()
            await gate.wait()

    monkeypatch.setattr("balam.turns.stream_reply", fake_stream_reply)

    router = _router()
    message = _text_msg(SUPERGROUP, 5, "first")
    update, context, turns = _message_env(message, _FakeBot(), router=router)

    await _handle_message(update, context)
    await asyncio.wait_for(first_started.wait(), 1)
    first_task = turns.get(SUPERGROUP, 5).task
    message.text = "second"
    await _handle_message(update, context)
    assert turns.queue_len(SUPERGROUP, 5) == 1

    # /cancel stops the running turn AND clears anything queued behind it.
    await handle_cancel(update, context)
    await asyncio.sleep(0)  # let the cancellation propagate
    with contextlib.suppress(asyncio.CancelledError):
        await first_task

    assert turns.queue_len(SUPERGROUP, 5) == 0
    assert turns.get(SUPERGROUP, 5) is None  # nothing drained after cancel
    assert any("queued" in r.lower() for r in message.replies)


async def test_status_reports_queue_depth() -> None:
    message = _FakeMessage(SUPERGROUP, thread_id=5)
    update, context, _router, _opencode, turns = _session_cmd_env(message)
    task = _sleeping_turn(turns, SUPERGROUP, 5, "ses_running")
    turns.enqueue(SUPERGROUP, 5, _job("queued one"))
    turns.enqueue(SUPERGROUP, 5, _job("queued two"))

    await handle_status(update, context)

    assert "Queued: 2" in message.replies[-1]
    task.cancel()


# --- chat scoping (ADR-0010): the bot acts only in the workspace supergroup -----


def _config(*, chat_id: int | None, user_ids: tuple[int, ...] = (OWNER,)) -> SimpleNamespace:
    # What build_application reads off the config, plus what the turn path reads
    # when this double is also used as bot_data["config"].
    return SimpleNamespace(
        telegram_bot_token="123456:fake-token-for-tests",
        allowed_telegram_user_id=OWNER,
        allowed_user_ids=user_ids,
        allowed_telegram_chat_id=chat_id,
        tool_stream="collapsed",
        voice_transcription_enabled=False,
    )


def _message_handler(app) -> MessageHandler:
    return next(h for h in app.handlers[0] if isinstance(h, MessageHandler))


def _command_handler(app) -> CommandHandler:
    # All command handlers share the same `allowed` filter; pick /context's.
    return next(
        h for h in app.handlers[0] if isinstance(h, CommandHandler) and "context" in h.commands
    )


def _text_update(chat_id: int, user_id: int, text: str = "hello") -> Update:
    entities = []
    if text.startswith("/"):
        entities = [MessageEntity(type=MessageEntity.BOT_COMMAND, offset=0, length=len(text))]
    message = Message(
        message_id=1,
        date=datetime(2026, 6, 5, tzinfo=UTC),
        chat=Chat(id=chat_id, type=Chat.SUPERGROUP),
        from_user=User(id=user_id, is_bot=False, first_name="o"),
        text=text,
        entities=entities,
    )
    # CommandHandler resolves /cmd@<bot> against the bot's username.
    message.set_bot(SimpleNamespace(username="balambot"))
    return Update(update_id=1, message=message)


def _build(chat_id: int | None, *, user_ids: tuple[int, ...] = (OWNER,)):
    return build_application(_config(chat_id=chat_id, user_ids=user_ids), backend=None, router=None)


def test_message_handler_scoped_accepts_owner_in_target_chat() -> None:
    handler = _message_handler(_build(SUPERGROUP))
    assert handler.check_update(_text_update(SUPERGROUP, OWNER)) is not False


def test_message_handler_scoped_rejects_owner_in_other_chat() -> None:
    handler = _message_handler(_build(SUPERGROUP))
    # Same owner, but the old DM / a different chat — now ignored.
    assert handler.check_update(_text_update(OWNER, OWNER)) is False


def test_message_handler_scoped_rejects_stranger_in_target_chat() -> None:
    handler = _message_handler(_build(SUPERGROUP))
    assert handler.check_update(_text_update(SUPERGROUP, 999)) is False


def test_message_handler_unscoped_accepts_owner_anywhere() -> None:
    # Backward compatible: no chat id → owner-anywhere (legacy DM) behavior.
    handler = _message_handler(_build(None))
    assert handler.check_update(_text_update(OWNER, OWNER)) is not False
    assert handler.check_update(_text_update(SUPERGROUP, OWNER)) is not False


def test_command_handler_scoped_rejects_owner_in_other_chat() -> None:
    handler = _command_handler(_build(SUPERGROUP))
    assert handler.check_update(_text_update(OWNER, OWNER, "/context")) is False


def test_command_handler_scoped_accepts_owner_in_target_chat() -> None:
    handler = _command_handler(_build(SUPERGROUP))
    assert handler.check_update(_text_update(SUPERGROUP, OWNER, "/context")) is not False


# --- a second allowed user in the same chat (ADDITIONAL_TELEGRAM_USER_IDS) -----


def test_message_handler_accepts_second_allowed_user_in_target_chat() -> None:
    handler = _message_handler(_build(SUPERGROUP, user_ids=(OWNER, GUEST)))
    assert handler.check_update(_text_update(SUPERGROUP, GUEST)) is not False


def test_message_handler_rejects_stranger_when_two_users_are_allowed() -> None:
    handler = _message_handler(_build(SUPERGROUP, user_ids=(OWNER, GUEST)))
    assert handler.check_update(_text_update(SUPERGROUP, GUEST + 1)) is False


def test_message_handler_rejects_second_user_outside_the_target_chat() -> None:
    # The chat scope still applies to everyone: no private bot on the side.
    handler = _message_handler(_build(SUPERGROUP, user_ids=(OWNER, GUEST)))
    assert handler.check_update(_text_update(GUEST, GUEST)) is False


def test_command_handler_accepts_second_allowed_user() -> None:
    handler = _command_handler(_build(SUPERGROUP, user_ids=(OWNER, GUEST)))
    assert handler.check_update(_text_update(SUPERGROUP, GUEST, "/context")) is not False


# --- command registration (setMyCommands) makes /context work in groups -------


class _RecordingBot:
    def __init__(self) -> None:
        self.calls: list[tuple[type, int | None, tuple[str, ...]]] = []

    async def set_my_commands(self, commands, *, scope=None, **_: object) -> None:
        chat_id = getattr(scope, "chat_id", None)
        self.calls.append((type(scope), chat_id, tuple(c.command for c in commands)))


async def test_register_commands_sets_default_and_group_scopes() -> None:
    bot = _RecordingBot()
    await register_commands(bot, chat_id=None)
    scopes = [c[0].__name__ for c in bot.calls]
    assert "BotCommandScopeDefault" in scopes
    assert "BotCommandScopeAllGroupChats" in scopes
    # No per-chat scope when none is configured.
    assert all(c[1] is None for c in bot.calls)
    # All registrations carry the /context command.
    assert all("context" in c[2] for c in bot.calls)


async def test_register_commands_adds_chat_scope_when_configured() -> None:
    bot = _RecordingBot()
    await register_commands(bot, chat_id=SUPERGROUP)
    chat_scoped = [c for c in bot.calls if c[0].__name__ == "BotCommandScopeChat"]
    assert chat_scoped and chat_scoped[0][1] == SUPERGROUP


def test_bot_commands_includes_all_commands() -> None:
    names = {c.command for c in BOT_COMMANDS}
    expected = {"new", "rename", "status", "model", "effort", "cancel", "context", "artifacts"}
    assert expected <= names


# --- /artifacts ---------------------------------------------------------------


async def test_artifacts_submits_listing_prompt(monkeypatch) -> None:
    captured: dict[str, object] = {}

    async def fake_stream_reply(**kwargs: object) -> None:
        captured.update(kwargs)

    monkeypatch.setattr("balam.turns.stream_reply", fake_stream_reply)

    message = _text_msg(SUPERGROUP, 5, "/artifacts")
    update, context, turns = _message_env(message, _FakeBot())
    context.args = []

    await handle_artifacts(update, context)
    while (turn := turns.get(SUPERGROUP, 5)) is not None:
        await turn.task

    prompt = str(captured["prompt"])
    assert 'Artifact tool with action "list"' in prompt
    assert 'scope "mine"' in prompt


async def test_artifacts_passes_scope_argument(monkeypatch) -> None:
    captured: dict[str, object] = {}

    async def fake_stream_reply(**kwargs: object) -> None:
        captured.update(kwargs)

    monkeypatch.setattr("balam.turns.stream_reply", fake_stream_reply)

    message = _text_msg(SUPERGROUP, 5, "/artifacts Shared")
    update, context, turns = _message_env(message, _FakeBot())
    context.args = ["Shared"]  # scopes are case-insensitive

    await handle_artifacts(update, context)
    while (turn := turns.get(SUPERGROUP, 5)) is not None:
        await turn.task

    assert 'scope "shared"' in str(captured["prompt"])


async def test_artifacts_rejects_unknown_scope() -> None:
    message = _text_msg(SUPERGROUP, 5, "/artifacts bogus")
    update, context, turns = _message_env(message, _FakeBot())
    context.args = ["bogus"]

    await handle_artifacts(update, context)

    assert turns.get(SUPERGROUP, 5) is None
    assert "Usage: /artifacts" in message.replies[-1]


async def test_artifacts_refused_in_general() -> None:
    # Same rule as /plan: a General message would spawn a topic named after the
    # bare command, so ask for a topic instead.
    message = _text_msg(SUPERGROUP, None, "/artifacts")
    update, context, turns = _message_env(message, _FakeBot())
    context.args = []

    await handle_artifacts(update, context)

    assert turns.get(SUPERGROUP, None) is None
    assert "inside a topic" in message.replies[-1]


# --- approval inline-keyboard callback ----------------------------------------


class _FakeCBMessage:
    def __init__(self, chat_id: int = SUPERGROUP, thread_id: int | None = None) -> None:
        self.text = "🔐 Allow Edit?"
        self.text_markdown_v2 = "🔐 Allow Edit?"
        self.chat = SimpleNamespace(id=chat_id)
        self.message_thread_id = thread_id
        self.edited: list[str] = []
        self.reply_markups: list[object] = []
        self.deleted = 0

    async def edit_text(self, *, text: str, reply_markup=None, **_: object) -> None:
        self.edited.append(text)
        self.reply_markups.append(reply_markup)

    async def edit_reply_markup(self, *, reply_markup=None, **_: object) -> None:
        self.reply_markups.append(reply_markup)

    async def delete(self) -> None:
        self.deleted += 1


class _FakeQuery:
    def __init__(self, data: str, user_id: int, message: _FakeCBMessage | None) -> None:
        self.data = data
        self.from_user = SimpleNamespace(id=user_id)
        self.message = message
        self.answers: list[str | None] = []

    async def answer(self, text: str | None = None, **_: object) -> None:
        self.answers.append(text)


def _callback_env(
    query: _FakeQuery,
    pending: PendingApprovals,
    *,
    chat_id: int | None = None,
    user_ids: tuple[int, ...] = (OWNER,),
):
    config = SimpleNamespace(
        allowed_telegram_user_id=OWNER,
        allowed_user_ids=user_ids,
        allowed_telegram_chat_id=chat_id,
    )
    update = SimpleNamespace(callback_query=query)
    context = SimpleNamespace(
        application=SimpleNamespace(
            bot_data={
                "config": config,
                "pending": pending,
                "background_tasks": set(),
                "approval_delete_delay_s": 0,
            }
        )
    )
    return update, context


def _question_callback_env(
    query: _FakeQuery, pending_questions: PendingQuestions, *, chat_id: int | None = None
):
    config = SimpleNamespace(
        allowed_telegram_user_id=OWNER,
        allowed_user_ids=(OWNER,),
        allowed_telegram_chat_id=chat_id,
    )
    update = SimpleNamespace(callback_query=query)
    context = SimpleNamespace(
        application=SimpleNamespace(
            bot_data={"config": config, "pending_questions": pending_questions}
        )
    )
    return update, context


async def test_approval_callback_owner_allow_resolves_future() -> None:
    pending = PendingApprovals()
    token, future = pending.register("ses_x")
    query = _FakeQuery(f"appr:allow:{token}", OWNER, _FakeCBMessage())
    update, context = _callback_env(query, pending)

    await handle_approval_callback(update, context)

    assert future.done() and future.result() is Choice.ALLOW
    assert query.message.edited  # outcome annotated, keyboard removed
    assert "Approved" in query.message.edited[-1]


async def test_approval_callback_owner_allow_deletes_prompt_after_edit() -> None:
    pending = PendingApprovals()
    token, future = pending.register("ses_x")
    message = _FakeCBMessage()
    query = _FakeQuery(f"appr:allow:{token}", OWNER, message)
    update, context = _callback_env(query, pending)

    await handle_approval_callback(update, context)
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert future.result() is Choice.ALLOW
    assert message.edited and "Approved" in message.edited[-1]
    assert message.deleted == 1


async def test_approval_callback_all_sets_accept_all_edits() -> None:
    pending = PendingApprovals()
    token, future = pending.register("ses_y")
    query = _FakeQuery(f"appr:all:{token}", OWNER, _FakeCBMessage())
    update, context = _callback_env(query, pending)

    await handle_approval_callback(update, context)

    assert future.result() is Choice.ALL
    assert pending.is_accept_all_edits("ses_y") is True
    await asyncio.sleep(0)
    await asyncio.sleep(0)


async def test_approval_callback_deny_does_not_delete_prompt() -> None:
    pending = PendingApprovals()
    token, future = pending.register("ses_x")
    message = _FakeCBMessage()
    query = _FakeQuery(f"appr:deny:{token}", OWNER, message)
    update, context = _callback_env(query, pending)

    await handle_approval_callback(update, context)
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert future.result() is Choice.DENY
    assert message.edited and "Denied" in message.edited[-1]
    assert message.deleted == 0


async def test_approval_callback_ignores_stranger() -> None:
    pending = PendingApprovals()
    token, future = pending.register("ses_x")
    query = _FakeQuery(f"appr:allow:{token}", 999, _FakeCBMessage())
    update, context = _callback_env(query, pending)

    await handle_approval_callback(update, context)

    assert not future.done()  # a stranger's tap never resolves the approval


async def test_approval_callback_accepts_second_allowed_user() -> None:
    # Agreed policy: any allowed user in the chat may answer the agent, because
    # the work runs as the owner either way (ADR-0008).
    pending = PendingApprovals()
    token, future = pending.register("ses_x")
    query = _FakeQuery(f"appr:allow:{token}", GUEST, _FakeCBMessage())
    update, context = _callback_env(query, pending, user_ids=(OWNER, GUEST))

    await handle_approval_callback(update, context)
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert future.result() is Choice.ALLOW


async def test_approval_callback_ignores_stranger_when_two_users_allowed() -> None:
    pending = PendingApprovals()
    token, future = pending.register("ses_x")
    query = _FakeQuery(f"appr:allow:{token}", GUEST + 1, _FakeCBMessage())
    update, context = _callback_env(query, pending, user_ids=(OWNER, GUEST))

    await handle_approval_callback(update, context)

    assert not future.done()


async def test_approval_callback_rejects_owner_in_other_chat() -> None:
    pending = PendingApprovals()
    token, future = pending.register("ses_x")
    # Scoped to SUPERGROUP, but the press comes from a different chat.
    query = _FakeQuery(f"appr:allow:{token}", OWNER, _FakeCBMessage(chat_id=111))
    update, context = _callback_env(query, pending, chat_id=SUPERGROUP)

    await handle_approval_callback(update, context)

    assert not future.done()


async def test_approval_callback_expired_token_is_acknowledged() -> None:
    pending = PendingApprovals()
    query = _FakeQuery("appr:allow:gone", OWNER, _FakeCBMessage())
    update, context = _callback_env(query, pending)

    await handle_approval_callback(update, context)

    assert any("expired" in (a or "").lower() for a in query.answers)
    # The stale keyboard is still stripped (edit with the original text, no buttons).
    assert query.message.edited


def _callback_handler(app) -> CallbackQueryHandler:
    return next(h for h in app.handlers[0] if isinstance(h, CallbackQueryHandler))


def test_callback_handler_is_registered() -> None:
    # The approval keyboard is routed by a CallbackQueryHandler matching appr:*.
    assert _callback_handler(_build(SUPERGROUP)) is not None


# --- question custom-answer callback ------------------------------------------


def _button_texts(markup: object) -> list[str]:
    return [button.text for row in markup.inline_keyboard for button in row]


async def test_question_callback_single_select_resolves_and_clears_keyboard() -> None:
    pending_questions = PendingQuestions()
    token, futures = pending_questions.register(
        "ses_x", [["Coffee", "Tea"]], chat_id=SUPERGROUP, thread_id=7
    )
    query = _FakeQuery(f"qst:{token}:0:1", OWNER, _FakeCBMessage(thread_id=7))
    update, context = _question_callback_env(query, pending_questions)

    await handle_question_callback(update, context)

    assert futures[0].result() == ["Tea"]
    assert "✅ *Answered:* Tea" in query.message.edited[-1]
    assert query.message.reply_markups[-1] is None


async def test_question_callback_multi_select_toggles_without_resolving() -> None:
    pending_questions = PendingQuestions()
    token, futures = pending_questions.register(
        "ses_x", [["Coffee", "Tea"]], multiples=[True], chat_id=SUPERGROUP, thread_id=7
    )
    query = _FakeQuery(f"qst:{token}:0:1", OWNER, _FakeCBMessage(thread_id=7))
    update, context = _question_callback_env(query, pending_questions)

    await handle_question_callback(update, context)

    assert not futures[0].done()
    assert query.answers == ["Selected."]
    assert _button_texts(query.message.reply_markups[-1]) == [
        "☐ Coffee",
        "☑ Tea",
        "Done",
        "Type your own answer",
    ]


async def test_question_callback_multi_select_can_unselect() -> None:
    pending_questions = PendingQuestions()
    token, futures = pending_questions.register(
        "ses_x", [["Coffee", "Tea"]], multiples=[True], chat_id=SUPERGROUP, thread_id=7
    )
    message = _FakeCBMessage(thread_id=7)
    query = _FakeQuery(f"qst:{token}:0:1", OWNER, message)
    update, context = _question_callback_env(query, pending_questions)

    await handle_question_callback(update, context)
    await handle_question_callback(update, context)

    assert not futures[0].done()
    assert query.answers == ["Selected.", "Unselected."]
    assert _button_texts(message.reply_markups[-1]) == [
        "☐ Coffee",
        "☐ Tea",
        "Done",
        "Type your own answer",
    ]


async def test_question_done_callback_requires_selection() -> None:
    pending_questions = PendingQuestions()
    token, futures = pending_questions.register(
        "ses_x", [["Coffee", "Tea"]], multiples=[True], chat_id=SUPERGROUP, thread_id=7
    )
    query = _FakeQuery(f"qstd:{token}:0", OWNER, _FakeCBMessage(thread_id=7))
    update, context = _question_callback_env(query, pending_questions)

    await handle_question_done_callback(update, context)

    assert not futures[0].done()
    assert query.answers == ["Select at least one option."]


async def test_question_done_callback_resolves_multi_select() -> None:
    pending_questions = PendingQuestions()
    token, futures = pending_questions.register(
        "ses_x",
        [["Coffee", "Tea", "Water"]],
        multiples=[True],
        chat_id=SUPERGROUP,
        thread_id=7,
    )
    assert pending_questions.toggle(token, 0, 0) is True
    assert pending_questions.toggle(token, 0, 2) is True
    query = _FakeQuery(f"qstd:{token}:0", OWNER, _FakeCBMessage(thread_id=7))
    update, context = _question_callback_env(query, pending_questions)

    await handle_question_done_callback(update, context)

    assert futures[0].result() == ["Coffee", "Water"]
    assert "✅ *Answered:* Coffee, Water" in query.message.edited[-1]
    assert query.message.reply_markups[-1] is None


async def test_question_done_callback_resolves_multi_select_with_custom_answer() -> None:
    pending_questions = PendingQuestions()
    token, futures = pending_questions.register(
        "ses_x",
        [["Coffee", "Tea", "Water"]],
        multiples=[True],
        chat_id=SUPERGROUP,
        thread_id=7,
    )
    assert pending_questions.toggle(token, 0, 1) is True
    assert pending_questions.await_custom(token, 0, SUPERGROUP, 7) is True
    assert pending_questions.resolve_custom(SUPERGROUP, 7, "kombucha").status == "added"
    query = _FakeQuery(f"qstd:{token}:0", OWNER, _FakeCBMessage(thread_id=7))
    update, context = _question_callback_env(query, pending_questions)

    await handle_question_done_callback(update, context)

    assert futures[0].result() == ["Tea", "kombucha"]


async def test_question_done_callback_allows_custom_only_multi_select() -> None:
    pending_questions = PendingQuestions()
    token, futures = pending_questions.register(
        "ses_x", [["Coffee", "Tea"]], multiples=[True], chat_id=SUPERGROUP, thread_id=7
    )
    assert pending_questions.await_custom(token, 0, SUPERGROUP, 7) is True
    assert pending_questions.resolve_custom(SUPERGROUP, 7, "sparkling water").status == "added"
    query = _FakeQuery(f"qstd:{token}:0", OWNER, _FakeCBMessage(thread_id=7))
    update, context = _question_callback_env(query, pending_questions)

    await handle_question_done_callback(update, context)

    assert futures[0].result() == ["sparkling water"]


async def test_question_custom_callback_arms_next_topic_message() -> None:
    pending_questions = PendingQuestions()
    token, futures = pending_questions.register(
        "ses_x", [["Preset"]], chat_id=SUPERGROUP, thread_id=7
    )
    query = _FakeQuery(f"qstc:{token}:0", OWNER, _FakeCBMessage(thread_id=7))
    update, context = _question_callback_env(query, pending_questions)

    await handle_question_custom_callback(update, context)

    assert not futures[0].done()
    assert query.message.edited
    assert any("next message" in (answer or "") for answer in query.answers)
    assert pending_questions.resolve_custom(SUPERGROUP, 7, "typed answer").status == "resolved"
    assert futures[0].result() == ["typed answer"]


async def test_question_custom_callback_multi_select_keeps_keyboard_visible() -> None:
    pending_questions = PendingQuestions()
    token, futures = pending_questions.register(
        "ses_x", [["Preset"]], multiples=[True], chat_id=SUPERGROUP, thread_id=7
    )
    message = _FakeCBMessage(thread_id=7)
    query = _FakeQuery(f"qstc:{token}:0", OWNER, message)
    update, context = _question_callback_env(query, pending_questions)

    await handle_question_custom_callback(update, context)

    assert not futures[0].done()
    assert not message.edited
    assert query.answers == ["Send your custom answer, then tap Done."]
    assert pending_questions.resolve_custom(SUPERGROUP, 7, "typed answer").status == "added"
    assert not futures[0].done()


async def test_message_resolves_pending_custom_answer_without_starting_turn() -> None:
    pending_questions = PendingQuestions()
    token, futures = pending_questions.register(
        "ses_x", [["Preset"]], chat_id=SUPERGROUP, thread_id=5
    )
    assert pending_questions.await_custom(token, 0, SUPERGROUP, 5)

    replies: list[str] = []
    message = SimpleNamespace(
        chat_id=SUPERGROUP,
        message_thread_id=5,
        text="my typed answer",
        caption=None,
        reply_text=lambda text: replies.append(text),
    )

    async def reply_text(text: str) -> None:
        replies.append(text)

    message.reply_text = reply_text
    update, context, turns = _message_env(message, SimpleNamespace())
    context.application.bot_data["pending_questions"] = pending_questions

    await _handle_message(update, context)

    assert futures[0].result() == ["my typed answer"]
    assert replies == ["✅ Answer sent."]
    assert turns.get(SUPERGROUP, 5) is None


async def test_message_shows_typed_answer_on_the_original_question_message() -> None:
    pending_questions = PendingQuestions()
    token, futures = pending_questions.register(
        "ses_x", [["Preset"]], chat_id=SUPERGROUP, thread_id=5
    )
    pending_questions.set_message(token, 0, 424242, "❓ *Snack*\nPick one\\.")
    assert pending_questions.await_custom(token, 0, SUPERGROUP, 5)

    edits: list[dict[str, object]] = []

    async def edit_message_text(**kwargs: object) -> None:
        edits.append(kwargs)

    async def reply_text(text: str) -> None:
        pass

    bot = SimpleNamespace(edit_message_text=edit_message_text)
    message = SimpleNamespace(
        chat_id=SUPERGROUP,
        message_thread_id=5,
        text="kombucha (please)",
        caption=None,
        reply_text=reply_text,
    )
    update, context, turns = _message_env(message, bot)
    context.application.bot_data["pending_questions"] = pending_questions

    await _handle_message(update, context)

    assert futures[0].result() == ["kombucha (please)"]
    # The original question message is edited to show the answer (its "Reply with
    # your answer" note replaced) with the keyboard stripped and the answer escaped.
    assert len(edits) == 1
    edit = edits[0]
    assert edit["message_id"] == 424242
    assert edit["reply_markup"] is None
    assert "❓ *Snack*" in edit["text"]
    assert "✅ *Answered:* kombucha \\(please\\)" in edit["text"]


async def test_message_adds_pending_multi_select_custom_answer_without_starting_turn() -> None:
    pending_questions = PendingQuestions()
    token, futures = pending_questions.register(
        "ses_x", [["Preset"]], multiples=[True], chat_id=SUPERGROUP, thread_id=5
    )
    assert pending_questions.await_custom(token, 0, SUPERGROUP, 5)

    replies: list[str] = []

    async def reply_text(text: str) -> None:
        replies.append(text)

    message = SimpleNamespace(
        chat_id=SUPERGROUP,
        message_thread_id=5,
        text="my typed answer",
        caption=None,
        reply_text=reply_text,
    )
    update, context, turns = _message_env(message, SimpleNamespace())
    context.application.bot_data["pending_questions"] = pending_questions

    await _handle_message(update, context)

    assert not futures[0].done()
    assert pending_questions.finish_multi(token, 0) is True
    assert futures[0].result() == ["my typed answer"]
    assert replies == ["✅ Custom answer added. Select more options or tap Done."]
    assert turns.get(SUPERGROUP, 5) is None


# --- inbound attachments (§4) -------------------------------------------------


class _AttachmentBot:
    """Serves attachment bytes via get_file → download_as_bytearray."""

    def __init__(self, data: bytes) -> None:
        self._data = data

    async def get_file(self, file_id: str, **timeouts):
        data = self._data

        class _F:
            async def download_as_bytearray(self, **timeouts) -> bytearray:
                return bytearray(data)

        return _F()


def _message_env(message, bot, *, router: Router | None = None, config: object | None = None):
    opencode = _FakeOpenCode()
    contexts = ContextsConfig(
        default_context="balam",
        contexts={"balam": ContextConfig(directory="/work/balam", description="Balam")},
    )
    router = router or Router(SessionStore(":memory:"), opencode, contexts)
    turns = TurnRegistry()
    update = SimpleNamespace(message=message)
    bot_data: dict[str, object] = {
        "router": router,
        "backend": OpenCodeBackend(opencode),
        "turns": turns,
        "pending": PendingApprovals(),
    }
    # Optional, mirroring the code: without a config there is no allowlist to
    # attribute a sender against, so prompts go through unlabelled.
    if config is not None:
        bot_data["config"] = config
    context = SimpleNamespace(
        application=SimpleNamespace(bot_data=bot_data),
        bot=bot,
    )
    return update, context, turns


async def test_message_with_photo_forwards_file_part_and_caption(monkeypatch) -> None:
    captured: dict[str, object] = {}

    async def fake_stream_reply(**kwargs: object) -> None:
        captured.update(kwargs)

    monkeypatch.setattr("balam.turns.stream_reply", fake_stream_reply)

    bot = _AttachmentBot(b"\xff\xd8jpeg")
    message = SimpleNamespace(
        chat_id=SUPERGROUP,
        message_thread_id=5,
        photo=[SimpleNamespace(file_id="large")],
        document=None,
        text=None,
        caption="what is this?",
        reply_to_message=None,
    )
    update, context, turns = _message_env(message, bot)

    await _handle_message(update, context)
    turn = turns.get(SUPERGROUP, 5)
    assert turn is not None
    await turn.task  # let the background turn run to completion

    assert captured["prompt"] == "what is this?"
    files = captured["files"]
    assert [f.mime for f in files] == ["image/jpeg"]
    assert files[0].url.startswith("data:image/jpeg;base64,")


class _FakeTranscriber:
    def __init__(self, text: str = "", *, fail: bool = False) -> None:
        self.text = text
        self.fail = fail
        self.heard: list[bytes] = []

    async def transcribe(self, audio: bytes) -> str:
        self.heard.append(audio)
        if self.fail:
            raise RuntimeError("model exploded")
        return self.text


class _VoiceBot(_AttachmentBot):
    def __init__(self, data: bytes) -> None:
        super().__init__(data)
        self.actions: list[str] = []

    async def send_chat_action(self, *, chat_id: int, action: str, **_: object) -> None:
        self.actions.append(action)


def _voice_msg(caption: str | None = None) -> _FakeMessage:
    msg = _FakeMessage(SUPERGROUP, 5, is_forum=True)
    msg.photo = []
    msg.document = None
    msg.voice = SimpleNamespace(file_id="v1", mime_type="audio/ogg")
    msg.caption = caption
    return msg


async def _run_voice(monkeypatch, message, transcriber) -> tuple[dict[str, object], _VoiceBot]:
    captured: dict[str, object] = {}

    async def fake_stream_reply(**kwargs: object) -> None:
        captured.update(kwargs)

    monkeypatch.setattr("balam.turns.stream_reply", fake_stream_reply)
    bot = _VoiceBot(b"OggS-opus")
    update, context, turns = _message_env(message, bot)
    context.application.bot_data["transcriber"] = transcriber

    await _handle_message(update, context)
    turn = turns.get(SUPERGROUP, 5)
    if turn is not None:
        await turn.task
    return captured, bot


async def test_voice_note_becomes_a_text_prompt_and_is_echoed(monkeypatch) -> None:
    transcriber = _FakeTranscriber("fix the failing tests")
    message = _voice_msg()

    captured, bot = await _run_voice(monkeypatch, message, transcriber)

    assert transcriber.heard == [b"OggS-opus"]
    assert captured["prompt"] == "[Transcribed from voice note] fix the failing tests"
    assert captured["files"] == []  # the recording itself is not passed on
    assert message.replies == ["🎙️ fix the failing tests"]
    assert bot.actions == ["typing"]


async def test_voice_note_caption_comes_before_the_transcript(monkeypatch) -> None:
    captured, _ = await _run_voice(
        monkeypatch, _voice_msg(caption="see below"), _FakeTranscriber("deploy it")
    )

    assert captured["prompt"] == "see below\n\n[Transcribed from voice note] deploy it"


async def test_failed_transcription_falls_back_to_the_audio_file(monkeypatch) -> None:
    message = _voice_msg()

    captured, _ = await _run_voice(monkeypatch, message, _FakeTranscriber(fail=True))

    assert [f.mime for f in captured["files"]] == ["audio/ogg"]
    assert message.replies[0].startswith("⚠️ Couldn't transcribe")


async def test_silent_voice_note_starts_no_turn(monkeypatch) -> None:
    message = _voice_msg()

    captured, _ = await _run_voice(monkeypatch, message, _FakeTranscriber(""))

    assert captured == {}
    assert message.replies == ["🎙️ No speech heard in this voice note."]


async def test_voice_note_is_an_attachment_when_transcription_is_off(monkeypatch) -> None:
    message = _voice_msg()

    captured, bot = await _run_voice(monkeypatch, message, None)

    assert [f.mime for f in captured["files"]] == ["audio/ogg"]
    assert message.replies == []
    assert bot.actions == []


async def test_second_users_message_is_attributed_in_the_prompt(monkeypatch) -> None:
    # One topic is one session, so the agent is told which person is speaking.
    captured: dict[str, object] = {}

    async def fake_stream_reply(**kwargs: object) -> None:
        captured.update(kwargs)

    monkeypatch.setattr("balam.turns.stream_reply", fake_stream_reply)

    message = _text_msg(SUPERGROUP, 5, "deploy the branch")
    message.from_user = SimpleNamespace(id=GUEST, full_name="Bob Lee", username="bob")
    update, context, turns = _message_env(
        message,
        _FakeBot(),
        config=_config(chat_id=SUPERGROUP, user_ids=(OWNER, GUEST)),
    )

    await _handle_message(update, context)
    await turns.get(SUPERGROUP, 5).task

    assert captured["prompt"] == "[From Bob Lee (@bob)]\ndeploy the branch"


async def test_owner_message_is_not_attributed(monkeypatch) -> None:
    # The single-user prompt is unchanged by the multi-user code path.
    captured: dict[str, object] = {}

    async def fake_stream_reply(**kwargs: object) -> None:
        captured.update(kwargs)

    monkeypatch.setattr("balam.turns.stream_reply", fake_stream_reply)

    message = _text_msg(SUPERGROUP, 5, "deploy the branch")
    message.from_user = SimpleNamespace(id=OWNER, full_name="Owner", username="owner")
    update, context, turns = _message_env(
        message,
        _FakeBot(),
        config=_config(chat_id=SUPERGROUP, user_ids=(OWNER, GUEST)),
    )

    await _handle_message(update, context)
    await turns.get(SUPERGROUP, 5).task

    assert captured["prompt"] == "deploy the branch"


async def test_message_prepends_forward_and_reply_header_to_prompt(monkeypatch) -> None:
    # The owner forwards a message *and* replies to another; both gestures survive
    # into the agent-facing prompt as a bracketed header, while the topic is still
    # auto-named from the owner's own text (not the injected header).
    captured: dict[str, object] = {}

    async def fake_stream_reply(**kwargs: object) -> None:
        captured.update(kwargs)

    monkeypatch.setattr("balam.turns.stream_reply", fake_stream_reply)

    bot = _FakeBot()
    message = _text_msg(SUPERGROUP, 5, "please action this")
    message.forward_origin = SimpleNamespace(
        sender_user=SimpleNamespace(full_name="Alice Tan", username="alice")
    )
    message.reply_to_message = SimpleNamespace(
        from_user=SimpleNamespace(full_name="Bob Lee", username="bob"),
        message_id=41,
        text="finish the deck tomorrow",
        caption=None,
        forum_topic_created=None,
    )
    update, context, turns = _message_env(message, bot)

    await _handle_message(update, context)
    turn = turns.get(SUPERGROUP, 5)
    assert turn is not None
    await turn.task

    assert captured["prompt"] == (
        "[Forwarded from Alice Tan (@alice)]\n"
        '[Replying to Bob Lee (@bob): "finish the deck tomorrow"]\n'
        "please action this"
    )
    # The topic name comes from the owner's text, never the injected header.
    assert bot.edited_topics
    topic_name = bot.edited_topics[-1][2]
    assert "please action this" in topic_name
    assert "Forwarded" not in topic_name and "Replying" not in topic_name


async def test_slash_command_posts_forwarding_marker(monkeypatch) -> None:
    # A forwarded slash command posts a deterministic marker into the topic before
    # the turn runs, so the owner can see it was routed to the agent as a command.
    async def fake_stream_reply(**kwargs: object) -> None:
        return None

    monkeypatch.setattr("balam.turns.stream_reply", fake_stream_reply)

    bot = _FakeBot()
    message = SimpleNamespace(
        chat_id=SUPERGROUP,
        message_thread_id=5,
        photo=None,
        document=None,
        text="/goal ship it",
        caption=None,
        entities=[MessageEntity(type=MessageEntity.BOT_COMMAND, offset=0, length=5)],
        reply_to_message=None,
        chat=SimpleNamespace(is_forum=True),
    )
    update, context, turns = _message_env(message, bot)
    await context.application.bot_data["router"].create_topic_session(
        SUPERGROUP, 5, "balam", "balam"
    )

    await _handle_message(update, context)
    turn = turns.get(SUPERGROUP, 5)
    if turn is not None:
        await turn.task

    assert (SUPERGROUP, "⌘ forwarding slash command /goal to the agent", 5) in bot.sent


def _photo_update(chat_id: int, user_id: int) -> Update:
    message = Message(
        message_id=1,
        date=datetime(2026, 6, 5, tzinfo=UTC),
        chat=Chat(id=chat_id, type=Chat.SUPERGROUP),
        from_user=User(id=user_id, is_bot=False, first_name="o"),
        photo=(PhotoSize(file_id="f", file_unique_id="u", width=1, height=1),),
    )
    return Update(update_id=1, message=message)


def test_message_handler_accepts_photo_from_owner() -> None:
    # The broadened filter (§4) lets photos through, not just text.
    handler = _message_handler(_build(SUPERGROUP))
    assert handler.check_update(_photo_update(SUPERGROUP, OWNER)) is not False


class _DeleteBot(_FakeBot):
    """A bot whose ``delete_forum_topic`` rejects the given thread ids the way the
    Telegram API does for a topic that no longer exists."""

    def __init__(self, *, stale: set[int]) -> None:
        super().__init__()
        self._stale = stale

    async def delete_forum_topic(self, *, chat_id: int, message_thread_id: int) -> None:
        if message_thread_id in self._stale:
            raise BadRequest("Topic_id_invalid")
        await super().delete_forum_topic(chat_id=chat_id, message_thread_id=message_thread_id)


def _delete_callback_env(query: _FakeQuery, pending_deletions: PendingPicks, bot: _FakeBot):
    config = SimpleNamespace(
        allowed_telegram_user_id=OWNER,
        allowed_user_ids=(OWNER,),
        allowed_telegram_chat_id=None,
    )
    router = _router()
    update = SimpleNamespace(callback_query=query)
    context = SimpleNamespace(
        application=SimpleNamespace(
            bot_data={
                "config": config,
                "pending_deletions": pending_deletions,
                "router": router,
            }
        ),
        bot=bot,
    )
    return update, context, router


async def test_delete_confirm_purges_topics_already_gone_from_telegram() -> None:
    # A topic deleted straight from the Telegram UI leaves a stale local row
    # (Telegram sends no delete update). Re-deleting it via /delete used to be a
    # permanent failure — the API answers TOPIC_ID_INVALID and the row was never
    # purged, so it kept reappearing in the picker, un-clearable. Now the stale
    # row is purged and the deletion counts as success.
    pending = PendingPicks()
    token = pending.register(SUPERGROUP, [(101, "live"), (202, "stale")])
    assert pending.toggle(token, 101) is True
    assert pending.toggle(token, 202) is True

    bot = _DeleteBot(stale={202})
    message = _FakeCBMessage()
    query = _FakeQuery(f"deld:{token}", OWNER, message)
    update, context, router = _delete_callback_env(query, pending, bot)
    # Seed both rows so we can assert the stale one is purged.
    router._store.set(SUPERGROUP, 101, "ses_live", 1)
    router._store.set(SUPERGROUP, 202, "ses_stale", 2)

    await handle_delete_confirm_callback(update, context)

    # The live topic was deleted via the API; the stale one was not re-attempted
    # past its rejection — but both local rows are gone.
    assert bot.deleted_topics == [(SUPERGROUP, 101)]
    assert router._store.get_row(SUPERGROUP, 101) is None
    assert router._store.get_row(SUPERGROUP, 202) is None
    # Both count as removed; nothing is reported as un-deletable.
    assert message.edited and message.edited[-1] == "🗑 Deleted 2 topic(s)."


def _topics(n: int) -> list[tuple[int, str]]:
    return [(i, f"t{i}") for i in range(1, n + 1)]


def test_delete_picker_pages_the_snapshot() -> None:
    # The picker windows the full snapshot PAGE_SIZE topics at a time.
    pending = PendingPicks()
    size = PendingPicks.PAGE_SIZE
    token = pending.register(SUPERGROUP, _topics(size * 2 + 1))

    page, page_count, total, selected = pending.page_info(token)
    assert (page, page_count, total, selected) == (0, 3, size * 2 + 1, 0)
    # First page shows the first window only.
    assert [tid for tid, _, _ in pending.entries(token)] == list(range(1, size + 1))

    assert pending.set_page(token, 2) == 2
    # Last page holds the remainder.
    assert [tid for tid, _, _ in pending.entries(token)] == [size * 2 + 1]
    # set_page clamps out-of-range requests instead of going blank.
    assert pending.set_page(token, 99) == 2
    assert pending.set_page(token, -5) == 0


def test_delete_picker_selection_persists_across_pages() -> None:
    # A topic checked on one page stays selected after paging away and is included
    # at confirm — the whole point of real pagination over the old cap.
    pending = PendingPicks()
    size = PendingPicks.PAGE_SIZE
    token = pending.register(SUPERGROUP, _topics(size + 2))

    assert pending.toggle(token, 1) is True  # page 0
    pending.set_page(token, 1)
    assert pending.toggle(token, size + 2) is True  # page 1
    # Selection count spans the snapshot, not just the visible page.
    assert pending.page_info(token)[3] == 2
    assert pending.selected_ids(token) == [1, size + 2]


def test_delete_picker_expired_token_is_inert() -> None:
    pending = PendingPicks()
    assert pending.entries("nope") is None
    assert pending.page_info("nope") is None
    assert pending.set_page("nope", 0) is None


async def test_delete_page_callback_flips_page_keeping_selection() -> None:
    pending = PendingPicks()
    size = PendingPicks.PAGE_SIZE
    token = pending.register(SUPERGROUP, _topics(size + 1))
    assert pending.toggle(token, 1) is True

    message = _FakeCBMessage()
    query = _FakeQuery(f"delp:{token}:1", OWNER, message)
    update, context, _ = _delete_callback_env(query, pending, _FakeBot())

    await handle_delete_page_callback(update, context)

    # The picker advanced and re-rendered; the selection survived the page flip.
    assert pending.page_info(token)[0] == 1
    assert pending.selected_ids(token) == [1]
    assert message.reply_markups  # keyboard was refreshed


async def test_delete_page_callback_on_expired_token_clears_keyboard() -> None:
    pending = PendingPicks()
    message = _FakeCBMessage()
    query = _FakeQuery("delp:gone:1", OWNER, message)
    update, context, _ = _delete_callback_env(query, pending, _FakeBot())

    await handle_delete_page_callback(update, context)

    assert query.answers and query.answers[-1] == "This picker has expired."


async def test_mid_turn_message_is_folded_into_live_turn_on_streaming_backend(
    monkeypatch,
) -> None:
    # On a streaming-input backend a message arriving mid-turn is offered to the
    # running turn's live channel (Claude Code-style), not parked in the queue.
    gate = asyncio.Event()
    first_started = asyncio.Event()

    async def fake_stream_reply(*, prompt: str, follow_ups=None, **_: object) -> None:
        if prompt == "first":
            first_started.set()
            await gate.wait()

    monkeypatch.setattr("balam.turns.stream_reply", fake_stream_reply)

    router = _router()
    message = _text_msg(SUPERGROUP, 5, "first")
    update, context, turns = _message_env(message, _FakeBot(), router=router)
    context.application.bot_data["backend"] = SimpleNamespace(supports_streaming_input=True)

    await _handle_message(update, context)
    await asyncio.wait_for(first_started.wait(), 1)
    running = turns.get(SUPERGROUP, 5)
    assert running.follow_ups is not None

    message.text = "second"
    await _handle_message(update, context)

    # Folded into the live turn, not queued. The receipt is a reaction on the
    # follow-up itself — no extra bubble in the topic.
    assert turns.queue_len(SUPERGROUP, 5) == 0
    assert message.reactions == [FOLLOW_UP_REACTION]
    assert not message.replies
    folded = running.follow_ups.take()
    assert folded is not None and folded.prompt == "second"

    # Once the agent has taken (read) it, the 👀 comes off.
    for _ in range(5):
        await asyncio.sleep(0)
    assert message.reactions == [FOLLOW_UP_REACTION, []]

    gate.set()
    await running.task


async def test_follow_up_taken_before_reaction_lands_ends_unreacted() -> None:
    # A held turn can forward the message before set_reaction returns; the
    # receipt must not leave a stale 👀 behind.
    from balam.agent.backend import FollowUp, FollowUpChannel
    from balam.turns import _FollowUpReceipt

    channel = FollowUpChannel()
    message = _text_msg(SUPERGROUP, 5, "x")
    receipt = _FollowUpReceipt(message)
    original = message.set_reaction

    async def slow_set_reaction(reaction: object = None, **kw: object) -> None:
        if reaction == FOLLOW_UP_REACTION:
            channel.take()  # agent consumes it mid-request
        await original(reaction, **kw)

    message.set_reaction = slow_set_reaction
    assert channel.offer(FollowUp(prompt="x", on_taken=receipt.taken))
    await receipt.ack()
    assert message.reactions == [FOLLOW_UP_REACTION, []]


async def test_mid_turn_message_falls_back_to_queue_when_turn_is_closing(monkeypatch) -> None:
    # If the running turn is already closing (its channel refuses offers), the
    # mid-turn message falls back to the normal queue and runs as the next turn.
    gate = asyncio.Event()
    first_started = asyncio.Event()

    async def fake_stream_reply(*, prompt: str, follow_ups=None, **_: object) -> None:
        if prompt == "first":
            first_started.set()
            await gate.wait()

    monkeypatch.setattr("balam.turns.stream_reply", fake_stream_reply)

    router = _router()
    message = _text_msg(SUPERGROUP, 5, "first")
    update, context, turns = _message_env(message, _FakeBot(), router=router)
    context.application.bot_data["backend"] = SimpleNamespace(supports_streaming_input=True)

    await _handle_message(update, context)
    await asyncio.wait_for(first_started.wait(), 1)
    running = turns.get(SUPERGROUP, 5)
    running.follow_ups.close()  # simulate the turn's closing boundary

    message.text = "second"
    await _handle_message(update, context)

    assert turns.queue_len(SUPERGROUP, 5) == 1
    assert any("Queued" in r for r in message.replies)

    gate.set()
    await running.task
    while (turn := turns.get(SUPERGROUP, 5)) is not None:
        await turn.task


# --- /schedule (ADR-0016) -----------------------------------------------------


def _schedule_env(message: _FakeMessage, args: list[str], *, bot: _FakeBot | None = None):
    """An (update, context) pair for /schedule, plus the store/bot/turns handles."""
    bot = bot or _FakeBot(new_thread_id=555)
    store = SessionStore(":memory:")
    contexts = ContextsConfig(
        default_context="chaska",
        contexts={
            "chaska": ContextConfig(directory="/work/chaska", description="Chaska"),
            "balam": ContextConfig(directory="/work/balam", description="Balam"),
        },
    )
    router = Router(store, _FakeOpenCode(), contexts)
    turns = TurnRegistry()
    update = SimpleNamespace(message=message)
    context = SimpleNamespace(
        application=SimpleNamespace(
            bot_data={
                "router": router,
                "store": store,
                "turns": turns,
                "backend": OpenCodeBackend(_FakeOpenCode()),
                "pending": PendingApprovals(),
                "pending_schedule_picks": PendingPicks(),
                "config": SimpleNamespace(
                    timezone=ZoneInfo("Asia/Singapore"),
                    allowed_telegram_user_id=OWNER,
                    allowed_user_ids=(OWNER,),
                    allowed_telegram_chat_id=None,
                    tool_stream="collapsed",
                ),
            },
            job_queue=JobQueue(),
        ),
        bot=bot,
        args=args,
    )
    return update, context, store, bot, turns


def test_bot_commands_includes_schedule() -> None:
    assert "schedule" in {c.command for c in BOT_COMMANDS}


async def test_schedule_create_saves_and_arms_a_timer() -> None:
    message = _FakeMessage(SUPERGROUP, 5, text="/schedule daily 07:30 chaska plan my day")
    update, context, store, _bot, _turns = _schedule_env(
        message, ["daily", "07:30", "chaska", "plan", "my", "day"]
    )

    await handle_schedule(update, context)

    (row,) = store.list_schedules(SUPERGROUP)
    assert (row.context, row.prompt, row.kind) == ("chaska", "plan my day", "daily")
    assert (row.hour, row.minute, row.days) == (7, 30, None)
    # And the timer exists, named after the row, so it actually fires.
    assert len(context.application.job_queue.get_jobs_by_name(f"schedule:{row.id}")) == 1
    assert "every day at 07:30" in message.replies[-1]


async def test_schedule_create_keeps_line_breaks_in_the_prompt() -> None:
    # context.args is a whitespace split; the prompt comes from the raw text.
    message = _FakeMessage(SUPERGROUP, 5, text="/schedule daily 07:30 chaska first line\nsecond")
    update, context, store, _bot, _turns = _schedule_env(
        message, ["daily", "07:30", "chaska", "first", "line", "second"]
    )

    await handle_schedule(update, context)

    assert store.list_schedules(SUPERGROUP)[0].prompt == "first line\nsecond"


async def test_schedule_create_stores_weekdays_in_python_numbering() -> None:
    message = _FakeMessage(SUPERGROUP, 5, text="/schedule weekdays 09:00 balam standup")
    update, context, store, _bot, _turns = _schedule_env(
        message, ["weekdays", "09:00", "balam", "standup"]
    )

    await handle_schedule(update, context)

    assert store.list_schedules(SUPERGROUP)[0].days == "0,1,2,3,4"


async def test_schedule_create_monthly_reads_the_context_after_the_day() -> None:
    message = _FakeMessage(
        SUPERGROUP, 5, text="/schedule monthly last 18:00 chaska close the books"
    )
    update, context, store, _bot, _turns = _schedule_env(
        message, ["monthly", "last", "18:00", "chaska", "close", "the", "books"]
    )

    await handle_schedule(update, context)

    (row,) = store.list_schedules(SUPERGROUP)
    assert (row.context, row.prompt, row.kind) == ("chaska", "close the books", "monthly")
    assert (row.hour, row.minute, row.days) == (18, 0, "-1")
    assert len(context.application.job_queue.get_jobs_by_name(f"schedule:{row.id}")) == 1
    assert "monthly on the last day at 18:00" in message.replies[-1]


async def test_schedule_create_rejects_an_unknown_context_without_saving() -> None:
    message = _FakeMessage(SUPERGROUP, 5, text="/schedule daily 07:30 nope do a thing")
    update, context, store, _bot, _turns = _schedule_env(
        message, ["daily", "07:30", "nope", "do", "a", "thing"]
    )

    await handle_schedule(update, context)

    assert store.list_schedules(SUPERGROUP) == []
    assert "Unknown context" in message.replies[-1]


async def test_schedule_create_rejects_a_bad_time_without_saving() -> None:
    message = _FakeMessage(SUPERGROUP, 5, text="/schedule daily 25:00 chaska x")
    update, context, store, _bot, _turns = _schedule_env(message, ["daily", "25:00", "chaska", "x"])

    await handle_schedule(update, context)

    assert store.list_schedules(SUPERGROUP) == []
    assert "/schedule daily 07:30" in message.replies[-1]


async def test_schedule_create_requires_a_prompt() -> None:
    message = _FakeMessage(SUPERGROUP, 5, text="/schedule daily 07:30 chaska")
    update, context, store, _bot, _turns = _schedule_env(message, ["daily", "07:30", "chaska"])

    await handle_schedule(update, context)

    assert store.list_schedules(SUPERGROUP) == []
    assert "prompt" in message.replies[-1]


async def test_schedule_list_shows_saved_schedules() -> None:
    message = _FakeMessage(SUPERGROUP, 5, text="/schedule")
    update, context, store, _bot, _turns = _schedule_env(message, [])
    store.add_schedule(
        chat_id=SUPERGROUP,
        context="chaska",
        prompt="plan my day",
        kind="daily",
        hour=7,
        minute=30,
        days=None,
        created_at=1,
    )

    await handle_schedule(update, context)

    reply = message.replies[-1]
    assert "#1" in reply and "every day at 07:30" in reply and "chaska" in reply
    # The timezone is named, because 07:30 is meaningless without it.
    assert "Asia/Singapore" in reply


async def test_schedule_create_headless_keyword_sets_the_mode() -> None:
    message = _FakeMessage(SUPERGROUP, 5, text="/schedule daily 07:30 headless chaska sync it")
    update, context, store, _bot, _turns = _schedule_env(
        message, ["daily", "07:30", "headless", "chaska", "sync", "it"]
    )

    await handle_schedule(update, context)

    row = store.list_schedules(SUPERGROUP)[0]
    # The keyword is consumed: it is neither the context nor part of the prompt.
    assert (row.context, row.prompt, row.mode) == ("chaska", "sync it", "headless")
    assert "Headless" in message.replies[-1]


async def test_schedule_create_headless_keyword_follows_a_monthly_day() -> None:
    message = _FakeMessage(SUPERGROUP, 5, text="/schedule monthly 1 09:00 headless chaska sync it")
    update, context, store, _bot, _turns = _schedule_env(
        message, ["monthly", "1", "09:00", "headless", "chaska", "sync", "it"]
    )

    await handle_schedule(update, context)

    row = store.list_schedules(SUPERGROUP)[0]
    # The monthly form takes three tokens, so the keyword sits one further along.
    assert (row.context, row.prompt, row.kind, row.mode) == (
        "chaska",
        "sync it",
        "monthly",
        "headless",
    )


async def test_schedule_create_opens_topics_by_default() -> None:
    message = _FakeMessage(SUPERGROUP, 5, text="/schedule daily 07:30 chaska headless please")
    update, context, store, _bot, _turns = _schedule_env(
        message, ["daily", "07:30", "chaska", "headless", "please"]
    )

    await handle_schedule(update, context)

    row = store.list_schedules(SUPERGROUP)[0]
    assert (row.prompt, row.mode) == ("headless please", "topic")


async def test_schedule_headless_and_topic_switch_the_mode() -> None:
    message = _FakeMessage(SUPERGROUP, 5, text="/schedule headless 1")
    update, context, store, _bot, _turns = _schedule_env(message, ["headless", "1"])
    store.add_schedule(
        chat_id=SUPERGROUP,
        context="chaska",
        prompt="p",
        kind="daily",
        hour=7,
        minute=30,
        days=None,
        created_at=1,
    )

    await handle_schedule(update, context)
    assert store.get_schedule(1).mode == "headless"  # type: ignore[union-attr]

    context.args = ["headless", "1"]
    await handle_schedule(update, context)
    assert "already runs headless" in message.replies[-1]

    context.args = []
    await handle_schedule(update, context)
    assert "#1 · every day at 07:30 · chaska · headless" in message.replies[-1]

    context.args = ["topic", "1"]
    await handle_schedule(update, context)
    assert store.get_schedule(1).mode == "topic"  # type: ignore[union-attr]


async def test_schedule_same_keyword_and_switch() -> None:
    message = _FakeMessage(SUPERGROUP, 5, text="/schedule daily 07:30 same chaska check it")
    update, context, store, _bot, _turns = _schedule_env(
        message, ["daily", "07:30", "same", "chaska", "check", "it"]
    )

    await handle_schedule(update, context)
    row = store.list_schedules(SUPERGROUP)[0]
    assert (row.context, row.prompt, row.mode) == ("chaska", "check it", "same")
    assert "same topic" in message.replies[-1]

    context.args = []
    await handle_schedule(update, context)
    assert "chaska · same topic" in message.replies[-1]

    context.args = ["topic", "1"]
    await handle_schedule(update, context)
    assert store.get_schedule(1).mode == "topic"  # type: ignore[union-attr]

    context.args = ["same", "1"]
    await handle_schedule(update, context)
    assert store.get_schedule(1).mode == "same"  # type: ignore[union-attr]


async def test_schedule_list_is_empty_with_usage() -> None:
    message = _FakeMessage(SUPERGROUP, 5, text="/schedule")
    update, context, _store, _bot, _turns = _schedule_env(message, [])

    await handle_schedule(update, context)

    assert "No schedules yet" in message.replies[-1]


async def test_schedule_off_pauses_and_drops_the_timer() -> None:
    message = _FakeMessage(SUPERGROUP, 5, text="/schedule off 1")
    update, context, store, _bot, _turns = _schedule_env(message, ["off", "1"])
    store.add_schedule(
        chat_id=SUPERGROUP,
        context="chaska",
        prompt="p",
        kind="daily",
        hour=7,
        minute=30,
        days=None,
        created_at=1,
    )
    schedules.register_one(
        context.application.job_queue,
        schedules.Schedule.from_row(store.get_schedule(1)),
        ZoneInfo("Asia/Singapore"),
    )

    await handle_schedule(update, context)

    assert store.get_schedule(1).enabled == 0
    assert context.application.job_queue.get_jobs_by_name("schedule:1") == ()
    assert "Paused" in message.replies[-1]


async def test_schedule_on_resumes_and_rearms_the_timer() -> None:
    message = _FakeMessage(SUPERGROUP, 5, text="/schedule on 1")
    update, context, store, _bot, _turns = _schedule_env(message, ["on", "1"])
    store.add_schedule(
        chat_id=SUPERGROUP,
        context="chaska",
        prompt="p",
        kind="daily",
        hour=7,
        minute=30,
        days=None,
        created_at=1,
    )
    store.set_schedule_enabled(1, False)

    await handle_schedule(update, context)

    assert store.get_schedule(1).enabled == 1
    assert len(context.application.job_queue.get_jobs_by_name("schedule:1")) == 1


async def test_schedule_retime_updates_the_row_and_rearms_the_timer() -> None:
    message = _FakeMessage(SUPERGROUP, 5, text="/schedule retime 1 08:15")
    update, context, store, _bot, _turns = _schedule_env(message, ["retime", "1", "08:15"])
    store.add_schedule(
        chat_id=SUPERGROUP,
        context="chaska",
        prompt="p",
        kind="daily",
        hour=7,
        minute=30,
        days=None,
        created_at=1,
    )
    schedules.register_one(
        context.application.job_queue,
        schedules.Schedule.from_row(store.get_schedule(1)),
        ZoneInfo("Asia/Singapore"),
    )

    await handle_schedule(update, context)

    row = store.get_schedule(1)
    assert (row.hour, row.minute) == (8, 15)
    # Replaced, not duplicated — the one job carries the new time.
    assert len(context.application.job_queue.get_jobs_by_name("schedule:1")) == 1
    assert "every day at 08:15" in message.replies[-1]


async def test_schedule_retime_keeps_the_recurrence_days() -> None:
    message = _FakeMessage(SUPERGROUP, 5, text="/schedule retime 1 10:00")
    update, context, store, _bot, _turns = _schedule_env(message, ["retime", "1", "10:00"])
    store.add_schedule(
        chat_id=SUPERGROUP,
        context="chaska",
        prompt="p",
        kind="weekdays",
        hour=9,
        minute=0,
        days="0,1,2,3,4",
        created_at=1,
    )

    await handle_schedule(update, context)

    row = store.get_schedule(1)
    assert (row.kind, row.days, row.hour, row.minute) == ("weekdays", "0,1,2,3,4", 10, 0)
    assert "Mon–Fri at 10:00" in message.replies[-1]


async def test_schedule_retime_rejects_a_bad_time_without_saving() -> None:
    message = _FakeMessage(SUPERGROUP, 5, text="/schedule retime 1 25:99")
    update, context, store, _bot, _turns = _schedule_env(message, ["retime", "1", "25:99"])
    store.add_schedule(
        chat_id=SUPERGROUP,
        context="chaska",
        prompt="p",
        kind="daily",
        hour=7,
        minute=30,
        days=None,
        created_at=1,
    )

    await handle_schedule(update, context)

    row = store.get_schedule(1)
    assert (row.hour, row.minute) == (7, 30)
    assert "isn't a real time" in message.replies[-1]


async def test_schedule_retime_leaves_a_paused_schedule_paused() -> None:
    message = _FakeMessage(SUPERGROUP, 5, text="/schedule retime 1 08:15")
    update, context, store, _bot, _turns = _schedule_env(message, ["retime", "1", "08:15"])
    store.add_schedule(
        chat_id=SUPERGROUP,
        context="chaska",
        prompt="p",
        kind="daily",
        hour=7,
        minute=30,
        days=None,
        created_at=1,
    )
    store.set_schedule_enabled(1, False)

    await handle_schedule(update, context)

    row = store.get_schedule(1)
    assert (row.hour, row.minute, row.enabled) == (8, 15, 0)
    # No timer armed — the new time applies when it is resumed.
    assert context.application.job_queue.get_jobs_by_name("schedule:1") == ()
    assert "paused" in message.replies[-1]


async def test_schedule_retime_requires_an_id_and_a_time() -> None:
    message = _FakeMessage(SUPERGROUP, 5, text="/schedule retime 1")
    update, context, _store, _bot, _turns = _schedule_env(message, ["retime", "1"])

    await handle_schedule(update, context)

    assert "Usage: /schedule retime" in message.replies[-1]


async def test_schedule_retime_refuses_a_schedule_from_another_chat() -> None:
    message = _FakeMessage(SUPERGROUP, 5, text="/schedule retime 1 08:15")
    update, context, store, _bot, _turns = _schedule_env(message, ["retime", "1", "08:15"])
    store.add_schedule(
        chat_id=999,
        context="chaska",
        prompt="p",
        kind="daily",
        hour=7,
        minute=30,
        days=None,
        created_at=1,
    )

    await handle_schedule(update, context)

    row = store.get_schedule(1)
    assert (row.hour, row.minute) == (7, 30)
    assert "No schedule #1 here" in message.replies[-1]


async def test_schedule_by_id_refuses_a_schedule_from_another_chat() -> None:
    message = _FakeMessage(SUPERGROUP, 5, text="/schedule off 1")
    update, context, store, _bot, _turns = _schedule_env(message, ["off", "1"])
    store.add_schedule(
        chat_id=999,
        context="chaska",
        prompt="p",
        kind="daily",
        hour=7,
        minute=30,
        days=None,
        created_at=1,
    )

    await handle_schedule(update, context)

    assert store.get_schedule(1).enabled == 1
    assert "No schedule #1 here" in message.replies[-1]


async def test_schedule_run_fires_it_now_unattended(monkeypatch) -> None:
    # The point of /schedule run: a 24-hour feedback loop becomes a 5-second one.
    captured: dict[str, object] = {}

    async def fake_stream_reply(**kwargs: object) -> None:
        captured.update(kwargs)

    monkeypatch.setattr("balam.turns.stream_reply", fake_stream_reply)

    message = _FakeMessage(SUPERGROUP, 5, text="/schedule run 1")
    update, context, store, bot, turns = _schedule_env(message, ["run", "1"])
    store.add_schedule(
        chat_id=SUPERGROUP,
        context="chaska",
        prompt="plan my day",
        kind="daily",
        hour=7,
        minute=30,
        days=None,
        created_at=1,
    )

    await handle_schedule(update, context)
    turn = turns.get(SUPERGROUP, 555)
    assert turn is not None
    await turn.task

    assert bot.created_topics == [(SUPERGROUP, "chaska: plan my day")]
    assert captured["prompt"] == "plan my day"
    assert captured["unattended"] is True


async def test_schedule_cancel_opens_a_picker() -> None:
    message = _FakeMessage(SUPERGROUP, 5, text="/schedule cancel")
    update, context, store, _bot, _turns = _schedule_env(message, ["cancel"])
    for hour in (7, 9):
        store.add_schedule(
            chat_id=SUPERGROUP,
            context="chaska",
            prompt="p",
            kind="daily",
            hour=hour,
            minute=0,
            days=None,
            created_at=1,
        )

    await handle_schedule(update, context)

    labels = _button_texts(message.reply_markups[-1])
    assert any("#1" in label for label in labels)
    assert any("#2" in label for label in labels)
    assert any("Cancel selected" in label for label in labels)


async def test_schedule_cancel_with_nothing_to_cancel() -> None:
    message = _FakeMessage(SUPERGROUP, 5, text="/schedule cancel")
    update, context, _store, _bot, _turns = _schedule_env(message, ["cancel"])

    await handle_schedule(update, context)

    assert message.replies[-1] == "No schedules to cancel."


def _schedule_callback_env(query: _FakeQuery, picks: PendingPicks, store: SessionStore):
    config = SimpleNamespace(
        allowed_telegram_user_id=OWNER,
        allowed_user_ids=(OWNER,),
        allowed_telegram_chat_id=None,
    )
    update = SimpleNamespace(callback_query=query)
    context = SimpleNamespace(
        application=SimpleNamespace(
            bot_data={
                "config": config,
                "pending_schedule_picks": picks,
                "store": store,
            },
            job_queue=JobQueue(),
        ),
        bot=_FakeBot(),
    )
    return update, context


async def test_schedule_confirm_deletes_the_selected_rows_and_their_timers() -> None:
    store = SessionStore(":memory:")
    for hour in (7, 9):
        store.add_schedule(
            chat_id=SUPERGROUP,
            context="chaska",
            prompt="p",
            kind="daily",
            hour=hour,
            minute=0,
            days=None,
            created_at=1,
        )
    picks = PendingPicks()
    token = picks.register(SUPERGROUP, [(1, "#1"), (2, "#2")])
    picks.toggle(token, 1)

    cb_message = _FakeCBMessage()
    query = _FakeQuery(f"schd:{token}", OWNER, cb_message)
    update, context = _schedule_callback_env(query, picks, store)
    schedules.register_one(
        context.application.job_queue,
        schedules.Schedule.from_row(store.get_schedule(1)),
        ZoneInfo("Asia/Singapore"),
    )

    await handle_schedule_confirm_callback(update, context)

    assert store.get_schedule(1) is None
    assert store.get_schedule(2) is not None  # unselected, untouched
    assert context.application.job_queue.get_jobs_by_name("schedule:1") == ()
    assert "Cancelled 1 schedule(s)." in cb_message.edited[-1]


async def test_schedule_confirm_requires_a_selection() -> None:
    store = SessionStore(":memory:")
    picks = PendingPicks()
    token = picks.register(SUPERGROUP, [(1, "#1")])
    query = _FakeQuery(f"schd:{token}", OWNER, _FakeCBMessage())
    update, context = _schedule_callback_env(query, picks, store)

    await handle_schedule_confirm_callback(update, context)

    assert query.answers[-1] == "Select at least one schedule."


async def test_schedule_confirm_ignores_a_stranger() -> None:
    store = SessionStore(":memory:")
    store.add_schedule(
        chat_id=SUPERGROUP,
        context="chaska",
        prompt="p",
        kind="daily",
        hour=7,
        minute=0,
        days=None,
        created_at=1,
    )
    picks = PendingPicks()
    token = picks.register(SUPERGROUP, [(1, "#1")])
    picks.toggle(token, 1)
    query = _FakeQuery(f"schd:{token}", OWNER + 1, _FakeCBMessage())
    update, context = _schedule_callback_env(query, picks, store)

    await handle_schedule_confirm_callback(update, context)

    assert store.get_schedule(1) is not None


async def test_schedule_toggle_callback_checks_a_row() -> None:
    store = SessionStore(":memory:")
    picks = PendingPicks()
    token = picks.register(SUPERGROUP, [(1, "#1"), (2, "#2")])
    query = _FakeQuery(f"sch:{token}:2", OWNER, _FakeCBMessage())
    update, context = _schedule_callback_env(query, picks, store)

    await handle_schedule_toggle_callback(update, context)

    assert picks.selected_ids(token) == [2]
    assert query.answers[-1] == "Selected."


async def test_schedule_dismiss_callback_cancels_nothing() -> None:
    store = SessionStore(":memory:")
    store.add_schedule(
        chat_id=SUPERGROUP,
        context="chaska",
        prompt="p",
        kind="daily",
        hour=7,
        minute=0,
        days=None,
        created_at=1,
    )
    picks = PendingPicks()
    token = picks.register(SUPERGROUP, [(1, "#1")])
    picks.toggle(token, 1)
    cb_message = _FakeCBMessage()
    query = _FakeQuery(f"schx:{token}", OWNER, cb_message)
    update, context = _schedule_callback_env(query, picks, store)

    await handle_schedule_dismiss_callback(update, context)

    assert store.get_schedule(1) is not None
    assert "Nothing cancelled" in cb_message.edited[-1]


def test_schedule_and_delete_pickers_use_distinct_callback_prefixes() -> None:
    # PTB dispatches a callback to the first matching pattern, so an overlap
    # would silently send schedule taps to the topic-deleting handler.
    app = _build(None)
    handlers = [
        h for h in app.handlers[0] if isinstance(h, CallbackQueryHandler) and h.pattern is not None
    ]
    patterns = [h.pattern.pattern for h in handlers]
    assert patterns.index("^schd:") < patterns.index("^sch:")
    for data, expected in (
        ("del:t:1", "^del:"),
        ("delp:t:1", "^delp:"),
        ("sch:t:1", "^sch:"),
        ("schp:t:1", "^schp:"),
        ("schd:t", "^schd:"),
        ("schx:t", "^schx:"),
    ):
        first = next(h for h in handlers if h.pattern.match(data))
        assert first.pattern.pattern == expected, data


# --- albums / media groups ----------------------------------------------------


class _FakeJobQueue:
    """Records ``run_once`` scheduling instead of waiting out the debounce."""

    def __init__(self) -> None:
        self.scheduled: list[tuple[object, float, object]] = []

    def run_once(self, callback, when, *, data=None, **_: object) -> None:
        self.scheduled.append((callback, when, data))


def _album_msg(group_id: str, file_id: str, caption: str | None = None):
    """One photo of an album — same shape as a lone photo, plus a media_group_id."""
    return SimpleNamespace(
        chat_id=SUPERGROUP,
        message_thread_id=5,
        media_group_id=group_id,
        photo=[SimpleNamespace(file_id=file_id)],
        document=None,
        text=None,
        caption=caption,
        reply_to_message=None,
    )


async def _feed_album(messages, bot):
    """Hand each message to the handler, then fire the flush it scheduled.

    Returns ``(context, turns, jobs)`` so a test can assert on the scheduling as
    well as the turn it eventually produced.
    """
    update, context, turns = _message_env(messages[0], bot)
    jobs = _FakeJobQueue()
    context.application.job_queue = jobs
    for message in messages:
        update.message = message
        await _handle_message(update, context)
    return context, turns, jobs


async def _fire(context, jobs, index: int = 0) -> None:
    callback, _when, data = jobs.scheduled[index]
    context.job = SimpleNamespace(data=data)
    await callback(context)


def test_media_group_buffer_opens_once_and_keeps_arrival_order() -> None:
    buffer = MediaGroupBuffer()
    # Only the first message of a group opens it — that's what limits the album
    # to one scheduled flush instead of one per photo.
    assert buffer.add("mg1", "a") is True
    assert buffer.add("mg1", "b") is False
    assert buffer.add("mg2", "x") is True  # a second album buffers independently

    assert buffer.take("mg1") == ["a", "b"]
    assert buffer.take("mg1") == []  # taking twice is harmless
    assert buffer.take("mg2") == ["x"]


async def test_album_becomes_one_turn_carrying_every_photo(monkeypatch) -> None:
    captured: dict[str, object] = {}

    async def fake_stream_reply(**kwargs: object) -> None:
        captured.update(kwargs)

    monkeypatch.setattr("balam.turns.stream_reply", fake_stream_reply)

    bot = _AttachmentBot(b"\xff\xd8jpeg")
    messages = [
        _album_msg("mg1", "a", caption="which of these is cheapest?"),
        _album_msg("mg1", "b"),
        _album_msg("mg1", "c"),
    ]

    context, turns, jobs = await _feed_album(messages, bot)

    # Buffered, not run: one flush for the whole album, and no turn started yet —
    # the point of the exercise, since photo 1 used to start one immediately.
    assert len(jobs.scheduled) == 1
    assert jobs.scheduled[0][1] == DEBOUNCE_SECONDS
    assert turns.get(SUPERGROUP, 5) is None

    await _fire(context, jobs)
    turn = turns.get(SUPERGROUP, 5)
    assert turn is not None
    await turn.task

    # One turn, the caption once, and every photo of the album attached to it.
    assert captured["prompt"] == "which of these is cheapest?"
    files = captured["files"]
    assert len(files) == 3
    assert {f.mime for f in files} == {"image/jpeg"}


async def test_album_caption_is_found_wherever_the_client_put_it(monkeypatch) -> None:
    # Telegram lets the sending client attach the caption to any message of the
    # group, so the prompt is the first message that has text — not messages[0].
    captured: dict[str, object] = {}

    async def fake_stream_reply(**kwargs: object) -> None:
        captured.update(kwargs)

    monkeypatch.setattr("balam.turns.stream_reply", fake_stream_reply)

    bot = _AttachmentBot(b"\xff\xd8jpeg")
    messages = [_album_msg("mg1", "a"), _album_msg("mg1", "b", caption="compare these")]

    context, turns, jobs = await _feed_album(messages, bot)
    await _fire(context, jobs)
    turn = turns.get(SUPERGROUP, 5)
    assert turn is not None
    await turn.task

    assert captured["prompt"] == "compare these"
    assert len(captured["files"]) == 2


async def test_lone_photo_is_not_debounced(monkeypatch) -> None:
    # A message with no media_group_id must never pay the album delay: it starts
    # its turn in the handler, even with a JobQueue available to defer it.
    async def fake_stream_reply(**kwargs: object) -> None:
        return None

    monkeypatch.setattr("balam.turns.stream_reply", fake_stream_reply)

    bot = _AttachmentBot(b"\xff\xd8jpeg")
    message = _album_msg("mg1", "a", caption="just one")
    message.media_group_id = None

    context, turns, jobs = await _feed_album([message], bot)

    assert jobs.scheduled == []
    turn = turns.get(SUPERGROUP, 5)
    assert turn is not None
    await turn.task


# --- ADR-0017: /tasks, and follow-ups a turn accepted but never delivered ---


async def test_tasks_reports_nothing_running_in_an_idle_topic() -> None:
    message = _FakeMessage(SUPERGROUP, thread_id=5)
    update, context, *_ = _session_cmd_env(message)

    await handle_tasks(update, context)

    reply = message.replies[-1]
    assert "No background tasks running" in reply
    assert "still working" not in reply


async def test_tasks_separates_a_working_turn_from_backgrounded_work() -> None:
    # "Nothing in the background" and "nothing happening" are different answers,
    # and the second is the one that would worry the owner.
    message = _FakeMessage(SUPERGROUP, thread_id=5)
    update, context, _router, _opencode, turns = _session_cmd_env(message)
    task = _sleeping_turn(turns, SUPERGROUP, 5, "ses_running")

    await handle_tasks(update, context)

    assert "The turn is still working." in message.replies[-1]
    task.cancel()


async def test_tasks_lists_what_is_running_right_now() -> None:
    message = _FakeMessage(SUPERGROUP, thread_id=5)
    update, context, *_ = _session_cmd_env(message)
    context.application.bot_data["backend"] = SimpleNamespace(
        background_tasks=lambda chat_id, thread_id: (
            BackgroundTask(task_id="b1", description="Watch CI on both PRs"),
            BackgroundTask(task_id="b2", description="Wait for PR 36 CI to settle"),
        )
    )

    await handle_tasks(update, context)

    reply = message.replies[-1]
    assert "2 background tasks running" in reply
    assert "• Watch CI on both PRs" in reply
    assert "• Wait for PR 36 CI to settle" in reply


async def test_follow_up_the_turn_never_delivered_runs_as_the_next_turn(monkeypatch) -> None:
    # offer() returning True is a promise: the bot reacts and does NOT queue the
    # message. A turn that ends before delivering it (hold timeout, eviction,
    # agent error) used to drop it silently — nothing drained the channel.
    gate = asyncio.Event()
    first_started = asyncio.Event()
    prompts: list[str] = []

    async def fake_stream_reply(*, prompt: str, follow_ups=None, **_: object) -> None:
        prompts.append(prompt)
        if prompt == "first":
            first_started.set()
            await gate.wait()
            # Ends here without ever taking the follow-up, exactly as the hold
            # timeout does: the channel still holds an accepted message.

    monkeypatch.setattr("balam.turns.stream_reply", fake_stream_reply)

    router = _router()
    message = _text_msg(SUPERGROUP, 5, "first")
    update, context, turns = _message_env(message, _FakeBot(), router=router)
    context.application.bot_data["backend"] = SimpleNamespace(supports_streaming_input=True)

    await _handle_message(update, context)
    await asyncio.wait_for(first_started.wait(), 1)
    running = turns.get(SUPERGROUP, 5)

    message.text = "second"
    await _handle_message(update, context)
    assert turns.queue_len(SUPERGROUP, 5) == 0  # accepted into the live turn

    gate.set()
    await running.task
    while (turn := turns.get(SUPERGROUP, 5)) is not None:
        await turn.task

    assert prompts == ["first", "second"]


async def test_undelivered_follow_ups_keep_the_order_they_were_sent(monkeypatch) -> None:
    gate = asyncio.Event()
    first_started = asyncio.Event()
    prompts: list[str] = []

    async def fake_stream_reply(*, prompt: str, follow_ups=None, **_: object) -> None:
        prompts.append(prompt)
        if prompt == "first":
            first_started.set()
            await gate.wait()

    monkeypatch.setattr("balam.turns.stream_reply", fake_stream_reply)

    router = _router()
    message = _text_msg(SUPERGROUP, 5, "first")
    update, context, turns = _message_env(message, _FakeBot(), router=router)
    context.application.bot_data["backend"] = SimpleNamespace(supports_streaming_input=True)

    await _handle_message(update, context)
    await asyncio.wait_for(first_started.wait(), 1)
    running = turns.get(SUPERGROUP, 5)

    for text in ("second", "third"):
        message.text = text
        await _handle_message(update, context)

    gate.set()
    await running.task
    while (turn := turns.get(SUPERGROUP, 5)) is not None:
        await turn.task

    assert prompts == ["first", "second", "third"]


# --- respond_to: mentions — topics where people talk and the bot waits to be asked ---


def _mention_entity(text: str, handle: str = "@balambot") -> MessageEntity:
    """A ``mention`` entity for ``handle`` where it sits in ``text``. Offsets are
    UTF-16 code units, as the Bot API counts them."""
    prefix = text[: text.index(handle)]
    offset = len(prefix.encode("utf-16-le")) // 2
    return MessageEntity(type=MessageEntity.MENTION, offset=offset, length=len(handle))


def test_mentions_bot_matches_own_handle_case_insensitively() -> None:
    text = "hey @BalamBot help"
    msg = SimpleNamespace(text=text, entities=[_mention_entity(text, "@BalamBot")])
    assert mentions_bot(msg, bot_id=BOT_ID, bot_username="balambot") is True


def test_mentions_bot_ignores_other_handles_and_a_missing_username() -> None:
    text = "hey @otherbot help"
    msg = SimpleNamespace(text=text, entities=[_mention_entity(text, "@otherbot")])
    assert mentions_bot(msg, bot_id=BOT_ID, bot_username="balambot") is False
    text = "hey @balambot"
    msg = SimpleNamespace(text=text, entities=[_mention_entity(text)])
    assert mentions_bot(msg, bot_id=BOT_ID, bot_username=None) is False
    assert (
        mentions_bot(SimpleNamespace(text="no entities"), bot_id=BOT_ID, bot_username="b") is False
    )


def test_mentions_bot_reads_utf16_offsets_past_an_emoji() -> None:
    # Each party popper is two UTF-16 code units; a str slice would land one
    # character short per emoji and miss the handle.
    text = "🎉🎉 @balambot ship it"
    msg = SimpleNamespace(text=text, entities=[_mention_entity(text)])
    assert mentions_bot(msg, bot_id=BOT_ID, bot_username="balambot") is True


def test_mentions_bot_reads_a_caption_and_a_text_mention() -> None:
    caption = "@balambot what is this?"
    photo = SimpleNamespace(
        text=None, entities=None, caption=caption, caption_entities=[_mention_entity(caption)]
    )
    assert mentions_bot(photo, bot_id=BOT_ID, bot_username="balambot") is True
    # A text_mention links the user by id rather than by handle.
    linked = MessageEntity(
        type=MessageEntity.TEXT_MENTION,
        offset=0,
        length=5,
        user=User(id=BOT_ID, is_bot=True, first_name="Balam"),
    )
    msg = SimpleNamespace(text="Balam help", entities=[linked])
    assert mentions_bot(msg, bot_id=BOT_ID, bot_username="balambot") is True
    assert mentions_bot(msg, bot_id=BOT_ID + 1, bot_username="balambot") is False


def test_replies_to_bot_needs_a_real_reply_to_the_bot() -> None:
    bot_msg = SimpleNamespace(message_id=42, from_user=SimpleNamespace(id=BOT_ID))
    reply = SimpleNamespace(message_thread_id=5, reply_to_message=bot_msg)
    assert replies_to_bot(reply, bot_id=BOT_ID) is True

    human_msg = SimpleNamespace(message_id=43, from_user=SimpleNamespace(id=GUEST))
    reply = SimpleNamespace(message_thread_id=5, reply_to_message=human_msg)
    assert replies_to_bot(reply, bot_id=BOT_ID) is False
    assert replies_to_bot(SimpleNamespace(reply_to_message=None), bot_id=BOT_ID) is False
    assert replies_to_bot(SimpleNamespace(reply_to_message=bot_msg), bot_id=None) is False


def test_replies_to_bot_ignores_the_topic_anchor_the_bot_created() -> None:
    # A forum topic's messages carry the topic's own service message as
    # reply_to_message. Balam created the topic, so its from_user is the bot —
    # without this rule every message in the topic would read as a reply to it.
    anchor = SimpleNamespace(
        message_id=5,
        from_user=SimpleNamespace(id=BOT_ID),
        forum_topic_created=SimpleNamespace(name="team"),
    )
    msg = SimpleNamespace(message_thread_id=5, reply_to_message=anchor)
    assert replies_to_bot(msg, bot_id=BOT_ID) is False
    bare_anchor = SimpleNamespace(message_id=5, from_user=SimpleNamespace(id=BOT_ID))
    msg = SimpleNamespace(message_thread_id=5, reply_to_message=bare_anchor)
    assert replies_to_bot(msg, bot_id=BOT_ID) is False


def test_addresses_bot_accepts_a_slash_command_and_any_album_caption() -> None:
    cmd = SimpleNamespace(text="/goal ship", entities=[_cmd_entity()])
    assert addresses_bot([cmd], bot_id=BOT_ID, bot_username="balambot") is True
    plain = SimpleNamespace(text="just chatting", entities=[])
    assert addresses_bot([plain], bot_id=BOT_ID, bot_username="balambot") is False
    # An album's caption sits on whichever photo the client chose.
    caption = "@balambot look at these"
    first = SimpleNamespace(text=None, entities=None, caption=None, caption_entities=None)
    second = SimpleNamespace(
        text=None, entities=None, caption=caption, caption_entities=[_mention_entity(caption)]
    )
    assert addresses_bot([first, second], bot_id=BOT_ID, bot_username="balambot") is True


def test_strip_bot_mention_removes_only_this_bots_whole_handle() -> None:
    assert strip_bot_mention("@balambot what's up", "balambot") == "what's up"
    assert strip_bot_mention("hey @BalamBot, status?", "balambot") == "hey, status?"
    assert strip_bot_mention("thanks @balambot", "balambot") == "thanks"
    # Line breaks and indentation after the handle survive (code in a message).
    assert strip_bot_mention("@balambot\nline one\n  indented", "balambot") == (
        "line one\n  indented"
    )
    # Not this bot, or not a whole token: left alone.
    assert strip_bot_mention("@balambot2 and mail@balambot", "balambot") == (
        "@balambot2 and mail@balambot"
    )
    assert strip_bot_mention("@balambot", "balambot") == ""
    assert strip_bot_mention("@balambot hi", None) == "@balambot hi"


def _chat_router(*, default: str = "balam") -> Router:
    """A router whose ``team`` context is mention-only; ``balam`` answers everything."""
    contexts = ContextsConfig(
        default_context=default,
        contexts={
            "balam": ContextConfig(directory="/work/balam", description="Balam"),
            "team": ContextConfig(
                directory="/work/team", description="Team chat", respond_to="mentions"
            ),
        },
    )
    return Router(SessionStore(":memory:"), _FakeOpenCode(), contexts)


def _team_msg(text: str, *, thread_id: int = 5) -> _FakeMessage:
    """A message in a mention-only ``team`` topic, with the entity a real client
    would attach when the text carries the bot's handle."""
    msg = _text_msg(SUPERGROUP, thread_id, text)
    msg.entities = [_mention_entity(text)] if "@balambot" in text else []
    msg.caption_entities = None
    return msg


def _capture_turns(monkeypatch) -> list[dict[str, object]]:
    """Replace the streamer with one that records each turn's kwargs."""
    turns_seen: list[dict[str, object]] = []

    async def fake_stream_reply(**kwargs: object) -> None:
        turns_seen.append(kwargs)

    monkeypatch.setattr("balam.turns.stream_reply", fake_stream_reply)
    return turns_seen


async def test_mention_only_topic_ignores_untagged_chatter(monkeypatch) -> None:
    seen = _capture_turns(monkeypatch)
    router = _chat_router()
    await router.create_topic_session(SUPERGROUP, 5, "team", "team")
    message = _team_msg("lunch at 12?")
    update, context, turns = _message_env(message, _FakeBot(), router=router)

    await _handle_message(update, context)

    # No turn, no queue, no reply, no reaction: the bot stays out of the way.
    assert turns.get(SUPERGROUP, 5) is None
    assert turns.queue_len(SUPERGROUP, 5) == 0
    assert seen == []
    assert message.replies == []
    assert message.reactions == []


async def test_mention_only_topic_runs_a_tagged_message_without_the_handle(monkeypatch) -> None:
    seen = _capture_turns(monkeypatch)
    router = _chat_router()
    await router.create_topic_session(SUPERGROUP, 5, "team", "team")
    message = _team_msg("@balambot what's the deploy status?")
    update, context, turns = _message_env(message, _FakeBot(), router=router)

    await _handle_message(update, context)
    turn = turns.get(SUPERGROUP, 5)
    assert turn is not None
    await turn.task

    assert [t["prompt"] for t in seen] == ["what's the deploy status?"]


async def test_mention_only_topic_runs_a_reply_to_the_bot(monkeypatch) -> None:
    seen = _capture_turns(monkeypatch)
    router = _chat_router()
    await router.create_topic_session(SUPERGROUP, 5, "team", "team")
    message = _team_msg("yes, go ahead")
    message.reply_to_message = SimpleNamespace(
        message_id=42,
        from_user=SimpleNamespace(id=BOT_ID, full_name="Balam", username="balambot"),
        text="Shall I deploy?",
    )
    update, context, turns = _message_env(message, _FakeBot(), router=router)

    await _handle_message(update, context)
    turn = turns.get(SUPERGROUP, 5)
    assert turn is not None
    await turn.task

    # The reply gesture reaches the agent as usual, with the person's words last.
    assert seen[0]["prompt"] == '[Replying to Balam (@balambot): "Shall I deploy?"]\nyes, go ahead'


async def test_mention_only_topic_answers_a_bare_mention_with_a_hint(monkeypatch) -> None:
    seen = _capture_turns(monkeypatch)
    router = _chat_router()
    await router.create_topic_session(SUPERGROUP, 5, "team", "team")
    message = _team_msg("@balambot")
    update, context, turns = _message_env(message, _FakeBot(), router=router)

    await _handle_message(update, context)

    assert turns.get(SUPERGROUP, 5) is None
    assert seen == []
    assert any("Mention me" in r for r in message.replies)


async def test_mention_only_chatter_never_joins_a_running_turn(monkeypatch) -> None:
    prompts: list[str] = []
    gate = asyncio.Event()
    started = asyncio.Event()

    async def fake_stream_reply(*, prompt: str, **_: object) -> None:
        prompts.append(prompt)
        started.set()
        await gate.wait()

    monkeypatch.setattr("balam.turns.stream_reply", fake_stream_reply)

    router = _chat_router()
    await router.create_topic_session(SUPERGROUP, 5, "team", "team")
    message = _team_msg("@balambot first")
    update, context, turns = _message_env(message, _FakeBot(), router=router)
    context.application.bot_data["backend"] = SimpleNamespace(supports_streaming_input=True)

    await _handle_message(update, context)
    await asyncio.wait_for(started.wait(), 1)
    running = turns.get(SUPERGROUP, 5)

    # People keep talking while the bot works: nothing is queued or folded in.
    chatter = _team_msg("anyone seen the keys?")
    await _handle_message(SimpleNamespace(message=chatter), context)
    assert turns.queue_len(SUPERGROUP, 5) == 0
    assert chatter.replies == []
    assert chatter.reactions == []

    gate.set()
    await running.task
    while (turn := turns.get(SUPERGROUP, 5)) is not None:
        await turn.task
    assert prompts == ["first"]


async def test_a_normal_topic_is_unchanged_by_a_mention_only_context_elsewhere(
    monkeypatch,
) -> None:
    seen = _capture_turns(monkeypatch)
    router = _chat_router()
    await router.create_topic_session(SUPERGROUP, 6, "balam", "balam")
    message = _team_msg("plain message, no handle", thread_id=6)
    update, context, turns = _message_env(message, _FakeBot(), router=router)

    await _handle_message(update, context)
    turn = turns.get(SUPERGROUP, 6)
    assert turn is not None
    await turn.task

    assert [t["prompt"] for t in seen] == ["plain message, no handle"]


async def test_general_still_opens_a_topic_when_the_default_context_is_mention_only(
    monkeypatch,
) -> None:
    # A message in General is an explicit ask (it opens a topic), so the gate
    # does not apply there even when default_context is mention-only.
    seen = _capture_turns(monkeypatch)
    router = _chat_router(default="team")
    bot = _FakeBot(new_thread_id=901)
    message = _team_msg("what's on today?", thread_id=None)
    update, context, turns = _message_env(message, bot, router=router)

    await _handle_message(update, context)
    turn = turns.get(SUPERGROUP, 901)
    assert turn is not None
    await turn.task

    assert bot.created_topics == [(SUPERGROUP, "team: what's on today?")]
    assert [t["prompt"] for t in seen] == ["what's on today?"]


async def test_opening_a_mention_only_topic_states_the_rule_and_keeps_its_name(
    monkeypatch,
) -> None:
    _capture_turns(monkeypatch)
    router = _chat_router()
    bot = _FakeBot(new_thread_id=777)
    message = _FakeMessage(SUPERGROUP, thread_id=5)
    update, context = _update_context(bot, router, message, ["team"])

    await handle_context(update, context)

    greeting = next(text for _chat, text, thread in bot.sent if thread == 777)
    assert MENTION_ONLY_RULE in greeting
    assert "Send a message to start" not in greeting
    # The topic keeps the name it was given: the first tagged message is not
    # its subject, so it is marked auto-named up front and never renamed.
    assert router.topic_auto_named(TopicRef(SUPERGROUP, 777, "t")) is True
    first = _team_msg("@balambot hello there", thread_id=777)
    update, context, turns = _message_env(first, bot, router=router)
    await _handle_message(update, context)
    await turns.get(SUPERGROUP, 777).task
    assert bot.edited_topics == []


async def test_status_reports_the_reply_policy() -> None:
    message = _FakeMessage(SUPERGROUP, thread_id=5)
    update, context, router, *_ = _session_cmd_env(message)
    await handle_status(update, context)
    assert "Replies to: all" in message.replies[-1]

    router.contexts.contexts["team"] = ContextConfig(
        directory="/work/team", description="Team chat", respond_to="mentions"
    )
    await router.create_topic_session(SUPERGROUP, 5, "team", "team")
    await handle_status(update, context)
    assert "Replies to: mentions" in message.replies[-1]


def _add_food_log(store, **overrides) -> None:
    base = dict(
        chat_id=SUPERGROUP,
        context="chaska",
        prompt="Food log.",
        kind="daily",
        hour=7,
        minute=0,
        days=None,
        created_at=1,
    )
    base.update(overrides)
    store.add_schedule(**base)


async def test_schedule_title_saves_the_template_and_previews_it() -> None:
    message = _FakeMessage(SUPERGROUP, 5, text="/schedule title 1 Food log,  {date}")
    update, context, store, _bot, _turns = _schedule_env(
        message, ["title", "1", "Food", "log,", "{date}"]
    )
    _add_food_log(store)

    await handle_schedule(update, context)

    # Taken from the raw text, so the owner's spacing survives.
    assert store.get_schedule(1).title == "Food log,  {date}"
    assert "will name its topics like: Food log,  " in message.replies[-1]


async def test_schedule_title_rejects_an_unknown_placeholder_without_saving() -> None:
    message = _FakeMessage(SUPERGROUP, 5, text="/schedule title 1 Food log, {day}")
    update, context, store, _bot, _turns = _schedule_env(
        message, ["title", "1", "Food", "log,", "{day}"]
    )
    _add_food_log(store)

    await handle_schedule(update, context)

    assert store.get_schedule(1).title is None
    assert "Unknown placeholder {day}" in message.replies[-1]


async def test_schedule_title_clear_goes_back_to_the_prompt() -> None:
    message = _FakeMessage(SUPERGROUP, 5, text="/schedule title 1 clear")
    update, context, store, _bot, _turns = _schedule_env(message, ["title", "1", "clear"])
    _add_food_log(store)
    store.set_schedule_title(1, "Food log, {date}")

    await handle_schedule(update, context)

    assert store.get_schedule(1).title is None
    assert "after the prompt again" in message.replies[-1]


async def test_schedule_title_without_a_title_shows_usage() -> None:
    message = _FakeMessage(SUPERGROUP, 5, text="/schedule title 1")
    update, context, store, _bot, _turns = _schedule_env(message, ["title", "1"])
    _add_food_log(store)

    await handle_schedule(update, context)

    assert store.get_schedule(1).title is None
    assert message.replies[-1].startswith("Usage: /schedule title")


async def test_schedule_list_shows_a_title() -> None:
    message = _FakeMessage(SUPERGROUP, 5, text="/schedule")
    update, context, store, _bot, _turns = _schedule_env(message, [])
    _add_food_log(store)
    store.set_schedule_title(1, "Food log, {date}")

    await handle_schedule(update, context)

    assert "topic title: Food log, {date}" in message.replies[-1]
