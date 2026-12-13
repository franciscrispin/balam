"""Pick the context for a message sent in General, before its topic exists.

A message in General opens a new topic. Without routing it always lands in
``default_context``. With ``route_general: true`` in ``config.yaml``, a quick
model call reads the message first and names the context it belongs to. That
covers two cases (ADR-0020 amendment):

* **An ask to open a topic.** "slash new 4C, check the logs" was dictated, and
  "4C" is what speech-to-text made of ``foursy``. The router maps the misheard
  name onto the real one and strips the instruction, so the ``foursy`` topic
  opens on "check the logs".
* **A plain request.** "Check the monies traffic" goes to ``monies`` without
  being told. When nothing fits, it falls back to ``default_context``.

This is one model completion with no tools and no session. It is not an agent
turn: Balam opens the topic itself, so a wrong or failed answer can only pick a
context, never act. Anything unusable (a timeout, unparseable output, an unknown
name) returns ``None`` and the caller keeps today's behaviour.

A typed ``/new <context>`` naming a real context never reaches this module: it
opens that topic straight away (:func:`balam.commands.session.handle_new`).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from balam.contexts import ContextsConfig

logger = logging.getLogger(__name__)

#: ``(system_prompt, user_message) -> model text``. Supplied by the agent backend
#: (:meth:`balam.agent.claude_sdk_backend.ClaudeSdkBackend.complete`).
Complete = Callable[[str, str], Awaitable[str]]

#: How long the routing call may take before General falls back to the default.
ROUTE_TIMEOUT_S = 45.0

#: Prepended by :mod:`balam.bot` to a voice note's transcript.
VOICE_MARKER = "[Transcribed from voice note]"

_JSON_OBJECT = re.compile(r"\{.*\}", re.DOTALL)


@dataclass(frozen=True)
class Route:
    """Where a General message goes: a context, and the prompt to run there
    (empty when the message only asked for a topic)."""

    context: str
    prompt: str


def _system_prompt(contexts: ContextsConfig) -> str:
    listing = "\n".join(
        f"- {name}: {ctx.description}" for name, ctx in sorted(contexts.contexts.items())
    )
    return f"""You route messages for a Telegram bot. Each message opens a new chat \
("topic") in exactly one workspace context. Pick that context.

Contexts:
{listing}

Default context: {contexts.default_context}

The user often dictates, so names may be misheard or misspelled ("4C" for \
"foursy", "Cohen" for "cowen", "slash new" for "/new"). Match by sound and meaning.

Rules:
1. If the message asks to open, start or create a new chat/topic/session in a \
context (for example "new X", "/new X", "slash new X", "start an X chat"), set \
"command" to true, pick that context, and set "prompt" to the rest of the request \
with the open-a-topic instruction and the context name removed, otherwise in the \
user's own words. Use "" if nothing remains.
2. Otherwise set "command" to false and pick the context whose description fits the \
request best. If none clearly fits, pick the default context.
3. Never answer the message or do the task yourself.

Reply with one JSON object and nothing else:
{{"context": "<context name>", "command": <true|false>, "prompt": "<text>"}}"""


def _parse(raw: str) -> dict | None:
    match = _JSON_OBJECT.search(raw or "")
    if match is None:
        return None
    try:
        value = json.loads(match.group(0))
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


class GeneralRouter:
    """Route General messages to a context with one model completion."""

    def __init__(
        self,
        contexts: ContextsConfig,
        complete: Complete,
        *,
        timeout: float = ROUTE_TIMEOUT_S,
    ) -> None:
        self._contexts = contexts
        self._complete = complete
        self._timeout = timeout
        self._system = _system_prompt(contexts)

    async def route(self, text: str) -> Route | None:
        """The context for ``text`` and the prompt to run there, or ``None`` when
        the model's answer is unusable (the caller then uses the default)."""
        try:
            # Labelled, so a message starting with "/" (a typed "/new 4C") is not
            # taken by the CLI as one of its own slash commands.
            raw = await asyncio.wait_for(
                self._complete(self._system, f"Message to route:\n{text}"), self._timeout
            )
        except Exception:
            logger.warning("General routing failed; using the default context", exc_info=True)
            return None

        parsed = _parse(raw)
        if parsed is None:
            logger.warning("General routing returned no JSON: %r", raw[:200] if raw else raw)
            return None
        raw_name = parsed.get("context")
        name = self._contexts.match_name(raw_name if isinstance(raw_name, str) else None)
        if name is None:
            logger.warning("General routing named an unknown context: %r", raw_name)
            return None

        if parsed.get("command") is not True:
            # A plain request runs verbatim; only an explicit open-a-topic ask
            # has its instruction stripped by the model.
            return Route(context=name, prompt=text)
        prompt = parsed.get("prompt")
        prompt = prompt.strip() if isinstance(prompt, str) else ""
        if prompt and text.lstrip().startswith(VOICE_MARKER) and VOICE_MARKER not in prompt:
            prompt = f"{VOICE_MARKER} {prompt}"
        return Route(context=name, prompt=prompt)
