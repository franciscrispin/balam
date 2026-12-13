"""Routing a General message to a context (balam.general_router)."""

from __future__ import annotations

import asyncio

from balam.contexts import ContextConfig, ContextsConfig
from balam.general_router import GeneralRouter, Route


def _contexts() -> ContextsConfig:
    return ContextsConfig(
        default_context="chaska",
        contexts={
            "chaska": ContextConfig(directory="/w/chaska", description="Assistant"),
            "foursy": ContextConfig(directory="/w/foursy", description="Server docs"),
        },
    )


def _router(reply: str | Exception, seen: list | None = None, **kw) -> GeneralRouter:
    async def complete(system: str, prompt: str) -> str:
        if seen is not None:
            seen.append((system, prompt))
        if isinstance(reply, Exception):
            raise reply
        return reply

    return GeneralRouter(_contexts(), complete, **kw)


async def test_command_routes_to_the_named_context_with_the_instruction_stripped() -> None:
    router = _router('{"context": "foursy", "command": true, "prompt": "check the logs"}')
    assert await router.route("new 4C check the logs") == Route("foursy", "check the logs")


async def test_plain_request_keeps_the_message_verbatim() -> None:
    router = _router('{"context": "foursy", "command": false, "prompt": "paraphrased"}')
    assert await router.route("how is the server?") == Route("foursy", "how is the server?")


async def test_json_inside_prose_is_still_read() -> None:
    router = _router('Sure: {"context": "Foursy", "command": true, "prompt": ""} done')
    assert await router.route("slash new 4C") == Route("foursy", "")


async def test_voice_marker_survives_stripping() -> None:
    router = _router('{"context": "foursy", "command": true, "prompt": "check the logs"}')
    route = await router.route("[Transcribed from voice note] slash new 4C check the logs")
    assert route == Route("foursy", "[Transcribed from voice note] check the logs")


async def test_message_is_labelled_so_a_leading_slash_is_not_a_cli_command() -> None:
    seen: list = []
    router = _router('{"context": "foursy", "command": true, "prompt": ""}', seen)
    await router.route("/new 4C")
    assert not seen[0][1].startswith("/")
    assert "foursy: Server docs" in seen[0][0]


async def test_unusable_answers_fall_back_to_none() -> None:
    assert await _router("no idea").route("x") is None
    assert await _router('{"context": "nope", "command": false}').route("x") is None
    assert await _router(RuntimeError("cli died")).route("x") is None


async def test_a_slow_answer_times_out_to_none() -> None:
    async def slow(system: str, prompt: str) -> str:
        await asyncio.sleep(1)
        return "{}"

    router = GeneralRouter(_contexts(), slow, timeout=0.01)
    assert await router.route("x") is None
