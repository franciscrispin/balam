"""Agent-facing topic tools: open a topic in a context, list topics, delete topics.

The slash commands ``/new <context>`` and ``/delete`` need the context name typed
exactly and a picker walked by hand, which is awkward when the owner talks to
Balam through a dictation keyboard: "start a new Cohen chat to …" mangles the
name, and there is no command for "delete this chat". These tools let the agent
do it from the message itself — the model maps a misheard name onto the real
one, which the schema's ``enum`` makes unambiguous.

They ride the same per-topic tool path as ``send_file`` (:mod:`balam.agent_tools`):
an in-process SDK server, or the ``/mcp/{token}`` endpoint for OpenCode.

* ``open_topic`` creates a topic bound to a context (the ``/new`` flow,
  :func:`balam.topics.open_topic_in_context`) and, given a prompt, starts its
  first turn there (the ``/schedule`` path, :func:`balam.turns.start_prompt`).
  It runs without asking: the new turn is still governed by *its* context's
  ``allowed_tools`` and approval keyboard, so it can't do anything a typed
  ``/new <context> <prompt>`` couldn't.
* ``rename_topic`` renames a topic (the current one by default), as
  ``/rename`` does. A rename is easily undone, so it runs without asking.
* ``list_topics`` is read-only: the open topics, so the agent can find one by
  name.
* ``delete_topics`` never deletes. It posts the ``/delete`` picker with the
  requested topics already ticked, and the owner's tap on "Delete selected"
  does the rest through the existing confirm callback. Deletion is irreversible
  and an agent can be talked into things by what it reads, so the human tap
  stays.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import CallbackContext

from balam.agent_tools import AgentTool
from balam.agent_tools import _text_result as text_result
from balam.approvals import PendingPicks
from balam.pickers import DELETE_PICKER, picker_markup
from balam.router import Router, TopicRef
from balam.telegram_utils import thread_kwargs
from balam.topics import (
    TopicOpenError,
    open_topic_in_context,
    rename_forum_topic,
    topic_label,
    topic_link,
)
from balam.turns import start_prompt as _start_prompt

logger = logging.getLogger(__name__)

OPEN_TOPIC_DESCRIPTION = (
    "Open a new Telegram topic (chat) bound to one of Balam's workspace contexts, "
    "optionally starting it with a first message. Use this when the user asks to "
    'start, open or spin up a new chat/topic/session in a context — e.g. "new '
    'monies chat: check my spending". The user often dictates by voice, so the '
    "context they name may be misspelled or misheard: pick the closest context "
    "from the list below by sound and meaning, and ask only if it is genuinely "
    "ambiguous. Pass the rest of their request as `prompt` (in their words, minus "
    "the instruction to open a topic) so the new topic starts working on it; omit "
    "it for an empty topic. The new topic runs independently — don't do the task "
    "here too. Reply with one short line saying which topic you opened."
)

RENAME_TOPIC_DESCRIPTION = (
    "Rename a Telegram topic (chat). Use this when the user asks to rename, retitle or "
    'call a topic something, e.g. "rename topic Kako accent first meeting". With no '
    "`thread_id` it renames the current topic; to rename another, call list_topics first "
    "and pass its thread id. Use the name the user gave (fixing obvious dictation slips "
    "and capitalisation), at most 128 characters. The new name sticks: the topic is not "
    "auto-named again. Reply with one short line confirming it."
)

LIST_TOPICS_DESCRIPTION = (
    "List the open Telegram topics in this chat: thread id, title and context. "
    "Use it to find the topic(s) the user means before calling delete_topics."
)

DELETE_TOPICS_DESCRIPTION = (
    "Ask the user to confirm deleting Telegram topics (chats). Use this only when "
    "the user asks to delete, close or get rid of a topic. With no `thread_ids` it "
    'targets the current topic ("delete this chat"); to delete others, call '
    "list_topics first and pass their thread ids. Nothing is deleted by this call: "
    'it posts a checklist with those topics ticked, and the user taps "Delete '
    'selected" to confirm. Tell them in one short line to tap it, then stop.'
)


def _open_topic_schema(contexts: dict[str, str]) -> dict[str, Any]:
    listing = "; ".join(f"{name} ({about})" for name, about in sorted(contexts.items()))
    return {
        "type": "object",
        "properties": {
            "context": {
                "type": "string",
                "enum": sorted(contexts),
                "description": f"The context to open the topic in. Available: {listing}.",
            },
            "prompt": {
                "type": "string",
                "description": "Optional first message to run in the new topic.",
            },
        },
        "required": ["context"],
    }


LIST_TOPICS_SCHEMA: dict[str, Any] = {"type": "object", "properties": {}}

RENAME_TOPIC_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "description": "The new topic name (1-128 characters)."},
        "thread_id": {
            "type": "integer",
            "description": "Thread id from list_topics. Omit to rename the current topic.",
        },
    },
    "required": ["name"],
}

DELETE_TOPICS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "thread_ids": {
            "type": "array",
            "items": {"type": "integer"},
            "description": "Thread ids from list_topics. Omit to target the current topic.",
        },
    },
}


StartPrompt = Callable[..., Any]


def create_topic_tools(
    application: Any,
    chat_id: int,
    thread_id: int | None,
    *,
    start_prompt: StartPrompt | None = None,
) -> list[AgentTool]:
    """The topic tools bound to one Telegram topic.

    ``application`` is the PTB application: its ``bot`` and ``bot_data``
    (``router``, ``pending_deletions``) are read when a tool runs, and a
    :class:`~telegram.ext.CallbackContext` over it drives the new topic's first
    turn. ``start_prompt`` is injectable for tests; it defaults to
    :func:`balam.turns.start_prompt`.
    """
    if start_prompt is None:
        start_prompt = _start_prompt

    router: Router = application.bot_data["router"]
    bot = application.bot

    async def open_topic(args: dict[str, Any]) -> dict[str, Any]:
        raw_name = args.get("context")
        prompt = (args.get("prompt") or "").strip()
        name = router.contexts.match_name(raw_name if isinstance(raw_name, str) else None)
        if name is None:
            available = ", ".join(sorted(router.contexts.contexts))
            return text_result(
                f"Error: unknown context {raw_name!r}. Available: {available}", is_error=True
            )
        try:
            new_thread_id, title = await open_topic_in_context(
                bot, router, chat_id, name, prompt=prompt
            )
        except TopicOpenError as exc:
            return text_result(f"Error: {exc}", is_error=True)

        # A one-tap way over, in the topic the user is looking at — the same
        # reply /new gives.
        link = topic_link(chat_id, new_thread_id, bot_id=getattr(bot, "id", None))
        markup = (
            InlineKeyboardMarkup([[InlineKeyboardButton("Go to topic", url=link)]])
            if link
            else None
        )
        try:
            await bot.send_message(
                chat_id=chat_id,
                text=f"🗂 Opened {title}.",
                reply_markup=markup,
                **thread_kwargs(thread_id),
            )
        except Exception:
            logger.debug("failed to post the open_topic link", exc_info=True)

        if prompt:
            started = await start_prompt(
                CallbackContext(application), chat_id, new_thread_id, prompt, title=title
            )
            if not started:
                return text_result(
                    f"Opened topic {title!r} in context {name}, but its first turn could "
                    "not start (a notice was posted there).",
                    is_error=True,
                )
            return text_result(
                f"Opened topic {title!r} in context {name} and started it on the prompt."
            )
        return text_result(f"Opened an empty topic {title!r} in context {name}.")

    async def list_topics(_args: dict[str, Any]) -> dict[str, Any]:
        topics = router.list_topics(chat_id)
        if not topics:
            return text_result("No topics are open.")
        lines = [
            f"{tid}\t{title or '(untitled)'}\t{ctx or router.contexts.resolve_name(None)}"
            + ("\t(this topic)" if tid == thread_id else "")
            for tid, title, ctx in topics
        ]
        return text_result("thread_id\ttitle\tcontext\n" + "\n".join(lines))

    async def rename_topic(args: dict[str, Any]) -> dict[str, Any]:
        name = args.get("name")
        name = " ".join(name.split()) if isinstance(name, str) else ""
        if not name or len(name) > 128:
            return text_result("Error: name must be 1-128 characters.", is_error=True)
        target = args.get("thread_id", thread_id)
        if target is None:
            return text_result(
                "Error: the General topic can't be renamed here. Pass a thread_id from "
                "list_topics.",
                is_error=True,
            )
        if not isinstance(target, int) or target not in {
            tid for tid, _title, _ctx in router.list_topics(chat_id)
        }:
            return text_result(
                f"Error: no open topic with thread id {target!r}. Call list_topics.",
                is_error=True,
            )
        try:
            await rename_forum_topic(bot, chat_id, target, name)
        except Exception as exc:
            return text_result(f"Error: couldn't rename the topic: {exc}", is_error=True)
        # As /rename does: keep the name, and keep the picker's label current.
        router.mark_topic_auto_named(TopicRef(chat_id=chat_id, thread_id=target, title=name))
        router.set_topic_title(chat_id, target, name)
        return text_result(f"Renamed topic {target} to {name!r}.")

    async def delete_topics(args: dict[str, Any]) -> dict[str, Any]:
        raw = args.get("thread_ids")
        if raw is None or raw == []:
            if thread_id is None:
                return text_result(
                    "Error: this is the General topic, which can't be deleted. "
                    "Pass thread_ids from list_topics.",
                    is_error=True,
                )
            wanted = [thread_id]
        elif isinstance(raw, list) and all(isinstance(t, int) for t in raw):
            wanted = list(dict.fromkeys(raw))
        else:
            return text_result("Error: thread_ids must be a list of integers.", is_error=True)

        topics = router.list_topics(chat_id)
        known = {tid for tid, _title, _ctx in topics}
        unknown = [t for t in wanted if t not in known]
        if unknown:
            return text_result(
                f"Error: no open topic with thread id(s) {unknown}. Call list_topics.",
                is_error=True,
            )

        # The /delete picker, pre-ticked. Listing the wanted topics only keeps
        # the confirmation about exactly what was asked for.
        picks: PendingPicks = application.bot_data["pending_deletions"]
        token = picks.register(
            chat_id,
            [
                (tid, topic_label(title, ctx, tid))
                for tid, title, ctx in topics
                if tid in set(wanted)
            ],
            selected=wanted,
        )
        count = len(wanted)
        await bot.send_message(
            chat_id=chat_id,
            text=f"🗑 Delete {count} topic{'s' if count != 1 else ''}? "
            "Untick any to keep, then tap “Delete selected”.",
            reply_markup=picker_markup(DELETE_PICKER, picks, token),
            **thread_kwargs(thread_id),
        )
        return text_result(
            f"Posted a confirmation for {count} topic(s); nothing is deleted until the "
            "user taps “Delete selected”."
        )

    contexts = {
        name: f"{ctx.description} — {ctx.directory}"
        for name, ctx in router.contexts.contexts.items()
    }
    return [
        AgentTool(
            name="open_topic",
            description=OPEN_TOPIC_DESCRIPTION,
            input_schema=_open_topic_schema(contexts),
            read_only=False,
            handler=open_topic,
        ),
        AgentTool(
            name="list_topics",
            description=LIST_TOPICS_DESCRIPTION,
            input_schema=LIST_TOPICS_SCHEMA,
            read_only=True,
            handler=list_topics,
        ),
        AgentTool(
            name="rename_topic",
            description=RENAME_TOPIC_DESCRIPTION,
            input_schema=RENAME_TOPIC_SCHEMA,
            read_only=False,
            handler=rename_topic,
        ),
        AgentTool(
            name="delete_topics",
            description=DELETE_TOPICS_DESCRIPTION,
            input_schema=DELETE_TOPICS_SCHEMA,
            read_only=False,
            handler=delete_topics,
        ),
    ]
