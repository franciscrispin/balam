"""The agent-facing topic tools (balam.topic_tools)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from balam.approvals import PendingPicks
from balam.contexts import ContextConfig, ContextsConfig
from balam.permissions import BALAM_TOOL_NAMES
from balam.router import Router
from balam.store import SessionStore
from balam.topic_tools import create_topic_tools

CHAT = -1001
THREAD = 55


class _Bot:
    def __init__(self, new_thread_id: int = 900) -> None:
        self.id = 4242
        self._new_thread_id = new_thread_id
        self.created: list[str] = []
        self.sent: list[dict[str, Any]] = []
        self.renamed: list[tuple[int, str]] = []

    async def create_forum_topic(self, *, chat_id: int, name: str) -> SimpleNamespace:
        self.created.append(name)
        return SimpleNamespace(message_thread_id=self._new_thread_id, name=name)

    async def edit_forum_topic(self, *, chat_id: int, message_thread_id: int, name: str) -> bool:
        self.renamed.append((message_thread_id, name))
        return True

    async def send_message(self, **kwargs: Any) -> None:
        self.sent.append(kwargs)


def _router() -> Router:
    contexts = ContextsConfig(
        default_context="balam",
        contexts={
            "balam": ContextConfig(directory="/work/balam", description="The bot"),
            "cowen": ContextConfig(directory="/work/cowen", description="Reading notes"),
        },
    )
    return Router(SessionStore(":memory:"), None, contexts)


def _setup(
    *, thread_id: int | None = THREAD, started: bool = True
) -> tuple[dict[str, Any], _Bot, Router, PendingPicks, list[tuple]]:
    bot = _Bot()
    router = _router()
    picks = PendingPicks()
    app = SimpleNamespace(bot=bot, bot_data={"router": router, "pending_deletions": picks})
    calls: list[tuple] = []

    async def start_prompt(context, chat_id, thread, prompt, *, title):
        calls.append((chat_id, thread, prompt, title))
        return started

    tools = {t.name: t for t in create_topic_tools(app, CHAT, thread_id, start_prompt=start_prompt)}
    return tools, bot, router, picks, calls


def _text(result: dict[str, Any]) -> str:
    return result["content"][0]["text"]


def test_tool_names_match_the_opencode_permission_rules() -> None:
    tools, *_ = _setup()
    assert set(tools) | {"send_file"} == set(BALAM_TOOL_NAMES)


def test_open_topic_schema_enumerates_the_contexts() -> None:
    tools, *_ = _setup()
    prop = tools["open_topic"].input_schema["properties"]["context"]
    assert prop["enum"] == ["balam", "cowen"]
    assert "cowen (Reading notes — /work/cowen)" in prop["description"]


async def test_open_topic_with_prompt_opens_binds_and_starts_a_turn() -> None:
    tools, bot, router, _picks, calls = _setup()
    result = await tools["open_topic"].handler({"context": "Cowen", "prompt": "check the logs"})
    assert not result.get("isError")
    assert len(bot.created) == 1
    assert router.list_topics(CHAT)[0][0] == 900
    assert router.list_topics(CHAT)[0][2] == "cowen"
    assert calls == [(CHAT, 900, "check the logs", bot.created[0])]
    # The "Go to topic" link lands in the topic the user is talking in.
    link_posts = [m for m in bot.sent if m.get("message_thread_id") == THREAD]
    assert link_posts and link_posts[0]["text"].startswith("🗂 Opened")


async def test_open_topic_without_prompt_starts_nothing() -> None:
    tools, bot, _router, _picks, calls = _setup()
    result = await tools["open_topic"].handler({"context": "balam"})
    assert not result.get("isError")
    assert bot.created == ["balam"]
    assert calls == []


async def test_open_topic_rejects_an_unknown_context() -> None:
    tools, bot, *_ = _setup()
    result = await tools["open_topic"].handler({"context": "nope"})
    assert result["isError"]
    assert "cowen" in _text(result)
    assert bot.created == []


async def test_open_topic_reports_a_turn_that_did_not_start() -> None:
    tools, *_ = _setup(started=False)
    result = await tools["open_topic"].handler({"context": "balam", "prompt": "hi"})
    assert result["isError"]


async def test_list_topics_marks_the_current_topic() -> None:
    tools, _bot, router, *_ = _setup()
    await router.create_topic_session(CHAT, THREAD, "Here", "balam")
    await router.create_topic_session(CHAT, 77, "Elsewhere", "cowen")
    text = _text(await tools["list_topics"].handler({}))
    assert "55\tHere\tbalam\t(this topic)" in text
    assert "77\tElsewhere\tcowen" in text


async def test_delete_topics_defaults_to_this_topic_and_only_asks() -> None:
    tools, bot, router, picks, _calls = _setup()
    await router.create_topic_session(CHAT, THREAD, "Here", "balam")
    await router.create_topic_session(CHAT, 77, "Elsewhere", "cowen")
    result = await tools["delete_topics"].handler({})
    assert not result.get("isError")
    # Nothing is deleted — a pre-ticked confirmation is posted instead.
    assert len(router.list_topics(CHAT)) == 2
    (post,) = bot.sent
    assert post["message_thread_id"] == THREAD
    buttons = [b for row in post["reply_markup"].inline_keyboard for b in row]
    token = buttons[0].callback_data.split(":")[1]
    assert picks.selected_ids(token) == [THREAD]
    assert [e[0] for e in picks.entries(token)] == [THREAD]


async def test_delete_topics_by_id_rejects_unknown_ids() -> None:
    tools, bot, router, *_ = _setup()
    await router.create_topic_session(CHAT, 77, "Elsewhere", "cowen")
    result = await tools["delete_topics"].handler({"thread_ids": [77, 999]})
    assert result["isError"]
    assert "999" in _text(result)
    assert bot.sent == []


async def test_rename_topic_defaults_to_this_topic_and_sticks() -> None:
    tools, bot, router, *_ = _setup()
    await router.create_topic_session(CHAT, THREAD, "Here", "balam")
    result = await tools["rename_topic"].handler({"name": "  Kako accent   first meeting "})
    assert not result.get("isError")
    assert bot.renamed == [(THREAD, "Kako accent first meeting")]
    assert (THREAD, "Kako accent first meeting", "balam") in router.list_topics(CHAT)
    assert router._store.is_auto_named(CHAT, THREAD)


async def test_rename_topic_by_id_and_rejects_bad_input() -> None:
    tools, bot, router, *_ = _setup(thread_id=None)
    await router.create_topic_session(CHAT, 77, "Elsewhere", "cowen")
    assert (await tools["rename_topic"].handler({"name": "x"}))["isError"]  # General, no id
    assert (await tools["rename_topic"].handler({"name": "x", "thread_id": 999}))["isError"]
    assert (await tools["rename_topic"].handler({"name": " ", "thread_id": 77}))["isError"]
    too_long = {"name": "x" * 129, "thread_id": 77}
    assert (await tools["rename_topic"].handler(too_long))["isError"]
    assert bot.renamed == []
    result = await tools["rename_topic"].handler({"name": "New", "thread_id": 77})
    assert not result.get("isError")
    assert bot.renamed == [(77, "New")]


async def test_delete_topics_from_general_needs_ids() -> None:
    tools, bot, *_ = _setup(thread_id=None)
    result = await tools["delete_topics"].handler({})
    assert result["isError"]
    assert bot.sent == []


def test_picker_register_preselects_only_listed_ids() -> None:
    picks = PendingPicks()
    token = picks.register(1, [(10, "a"), (11, "b")], selected=[11, 99])
    assert picks.selected_ids(token) == [11]
