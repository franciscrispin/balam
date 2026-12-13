"""ClaudeSdkBackend with and without privilege separation (ADR-0019).

Split mode changes only where and as whom the CLI runs; default mode must be
exactly what it was, with no sudo anywhere.
"""

from __future__ import annotations

import asyncio
import dataclasses
from typing import Any

import pytest
from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, SystemMessage
from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

from balam.agent import claude_sdk_backend
from balam.agent.backend import TurnRequest
from balam.agent.claude_sdk_backend import _SYSTEM_PROMPT_APPEND, ClaudeSdkBackend, SplitLaunch
from balam.agent.events import Notice, TurnFailed, TurnFinished
from balam.agent_host import HostError
from balam.attachments import PromptFile, to_data_url

SID = "ses_split"
SPLIT = SplitLaunch(
    user="foursy",
    helper="/usr/local/libexec/balam-agent",
    launcher="/usr/local/libexec/balam-agent-claude",
)
MCP = {"notion": {"type": "http", "url": "https://mcp.example.com", "headers": {"A": "s3cret"}}}


def _result() -> ResultMessage:
    return ResultMessage(
        subtype="success",
        duration_ms=1,
        duration_api_ms=1,
        is_error=False,
        num_turns=1,
        session_id=SID,
    )


def _turn(**kwargs: Any) -> TurnRequest:
    base: dict[str, Any] = {
        "directory": "/home/foursy/ws",
        "prompt": "hi",
        "chat_id": -100,
        "thread_id": 7,
        "session_id": "11111111-2222-3333-4444-555555555555",
        "model": "claude-opus-4-8",
        "effort": "high",
        "additional_directories": ["/home/foursy/extra"],
        "allowed_tools": ["Read"],
    }
    base.update(kwargs)
    return TurnRequest(**base)


CAN_USE_TOOL = object()


def _options(backend: ClaudeSdkBackend, turn: TurnRequest, token: str | None = None):
    return backend._build_options(turn, CAN_USE_TOOL, dict(MCP), ["mcp__balam__send_file"], token)


# --- default mode: exactly as before ---------------------------------------------


def _expected_default(turn: TurnRequest, *, api_key: str | None, cli_path: str | None, instance):
    env: dict[str, str] = {}
    if api_key:
        env["ANTHROPIC_API_KEY"] = api_key
    env["CLAUDE_CODE_ARTIFACT"] = "1"
    if instance is not None and turn.chat_id is not None:
        env["BALAM_INSTANCE"] = instance
        env["BALAM_TOPIC"] = f"{turn.chat_id}:{turn.thread_id or 0}"
    kwargs: dict[str, Any] = {
        "cwd": turn.directory,
        "permission_mode": "default",
        "can_use_tool": CAN_USE_TOOL,
        "include_partial_messages": True,
        "max_buffer_size": 10 * 1024 * 1024,
        "system_prompt": {
            "type": "preset",
            "preset": "claude_code",
            "append": _SYSTEM_PROMPT_APPEND,
        },
        "setting_sources": ["user", "project", "local"],
        "skills": "all",
        "strict_mcp_config": False,
        "env": env,
        "resume": turn.session_id,
        "model": turn.model,
        "effort": turn.effort,
        "add_dirs": list(turn.additional_directories),
        "mcp_servers": MCP,
        "allowed_tools": ["mcp__balam__send_file"],
    }
    if cli_path:
        kwargs["cli_path"] = cli_path
    return ClaudeAgentOptions(**kwargs)


@pytest.mark.parametrize(
    ("api_key", "cli_path", "instance"),
    [(None, None, None), ("sk-x", "/home/foursy/.local/bin/claude", "/srv/balam.sqlite")],
)
def test_default_options_are_unchanged(api_key, cli_path, instance) -> None:
    backend = ClaudeSdkBackend(api_key=api_key, cli_path=cli_path, instance_id=instance)
    turn = _turn()
    assert _options(backend, turn) == _expected_default(
        turn, api_key=api_key, cli_path=cli_path, instance=instance
    )


def test_default_argv_has_no_sudo() -> None:
    backend = ClaudeSdkBackend(cli_path="/home/foursy/.local/bin/claude", instance_id="/srv/db")
    options = _options(backend, _turn())
    argv = SubprocessCLITransport(prompt="x", options=options)._build_command()
    assert argv[0] == "/home/foursy/.local/bin/claude"
    assert not any("sudo" in arg or "balam-agent" in arg for arg in argv)
    assert options.cwd == "/home/foursy/ws"
    assert not any(key.startswith("BALAM_AGENT_") for key in options.env)


# --- split mode --------------------------------------------------------------------


def test_split_options() -> None:
    backend = ClaudeSdkBackend(split=SPLIT)
    token = "ab" * 16
    turn = _turn()
    options = _options(backend, turn, token)
    assert options.cwd is None
    assert options.cli_path == SPLIT.launcher
    assert options.env == {
        "BALAM_AGENT_USER": "foursy",
        "BALAM_AGENT_HELPER": "/usr/local/libexec/balam-agent",
        "BALAM_AGENT_CWD": "/home/foursy/ws",
        "BALAM_AGENT_TURN": token,
        "BALAM_TOPIC": "-100:7",
        "CLAUDE_CODE_ARTIFACT": "1",
    }
    assert "ANTHROPIC_API_KEY" not in options.env and "BALAM_INSTANCE" not in options.env
    # Everything else about the turn is what default mode would send.
    default = _expected_default(turn, api_key=None, cli_path=None, instance=None)
    for f in dataclasses.fields(ClaudeAgentOptions):
        if f.name not in ("cwd", "cli_path", "env"):
            assert getattr(options, f.name) == getattr(default, f.name), f.name


def test_split_argv_starts_with_the_launcher() -> None:
    options = _options(ClaudeSdkBackend(split=SPLIT), _turn(), "ab" * 16)
    argv = SubprocessCLITransport(prompt="x", options=options)._build_command()
    assert argv[0] == SPLIT.launcher
    assert "--mcp-config" in argv  # the launcher moves its value off argv


async def test_split_turn_token_is_fresh_per_turn() -> None:
    seen: list = []

    def query_fn(*, prompt, options):
        seen.append(options)

        async def gen():
            yield _result()

        return gen()

    backend = ClaudeSdkBackend(query_fn=query_fn, split=SPLIT, host=FakeHost())
    for _ in range(2):
        [e async for e in backend.run_turn(_turn())]
    tokens = [o.env["BALAM_AGENT_TURN"] for o in seen]
    assert all(len(t) == 32 and int(t, 16) >= 0 for t in tokens)
    assert tokens[0] != tokens[1]


# --- the kill-turn backstop --------------------------------------------------------


class FakeHost:
    in_process = False

    def __init__(self) -> None:
        self.killed: list[str] = []
        self.put_error: Exception | None = None

    async def kill_turn(self, token: str) -> int:
        self.killed.append(token)
        return 1

    async def put_attachments(self, workspace, files):
        if self.put_error is not None:
            raise self.put_error
        return [f"{workspace}/.balam/attachments/b/{n}" for n, _ in files]


class FakeClock:
    """``sleep`` that waits until the test advances it."""

    def __init__(self) -> None:
        self.delays: list[float] = []
        self.release = asyncio.Event()

    async def sleep(self, delay: float) -> None:
        self.delays.append(delay)
        await self.release.wait()


class Stream:
    """A query stream: yields ``messages``, then stalls or ends; ``aclose`` can
    be held open to model the SDK's 5 s + 5 s teardown."""

    def __init__(self, messages: list, *, stall: bool = False, raise_after: bool = False) -> None:
        self.messages = list(messages)
        self.stall = stall
        self.raise_after = raise_after
        self.close_started = asyncio.Event()
        self.close_release = asyncio.Event()
        self.closed = False

    def __aiter__(self) -> Stream:
        return self

    async def __anext__(self) -> Any:
        if self.messages:
            return self.messages.pop(0)
        if self.raise_after:
            raise RuntimeError("CLI crashed")
        if self.stall:
            await asyncio.Event().wait()
        raise StopAsyncIteration

    async def aclose(self) -> None:
        self.close_started.set()
        await self.close_release.wait()
        self.closed = True


def _backend(stream: Stream, host: FakeHost, clock: FakeClock) -> ClaudeSdkBackend:
    return ClaudeSdkBackend(
        query_fn=lambda *, prompt, options: stream, split=SPLIT, host=host, sleep=clock.sleep
    )


async def _settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


async def test_cancel_starts_kill_turn_concurrently_after_the_delay() -> None:
    stream = Stream([SystemMessage(subtype="init", data={"session_id": SID})], stall=True)
    host, clock = FakeHost(), FakeClock()
    backend = _backend(stream, host, clock)

    async def drive() -> None:
        async for _ in backend.run_turn(_turn()):
            pass

    task = asyncio.create_task(drive())
    await _settle()
    task.cancel()  # /cancel
    await stream.close_started.wait()
    await _settle()
    assert clock.delays == [4.0]
    assert host.killed == []  # not before the delay
    clock.release.set()
    await _settle()
    assert len(host.killed) == 1 and len(host.killed[0]) == 32  # while aclose is still open
    assert not stream.closed
    stream.close_release.set()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_cancel_kill_turn_runs_during_a_real_generators_own_teardown() -> None:
    """The real ``query()`` is an async generator: a cancel delivered while the
    driver waits on it unwinds through the SDK's own ``finally`` (stdin close,
    5 s wait, SIGTERM, SIGKILL) before Balam's code sees it. The backstop must
    already be running by then, not start after the teardown is over."""
    close_started = asyncio.Event()
    close_release = asyncio.Event()

    def query_fn(*, prompt, options):
        async def gen():
            try:
                yield SystemMessage(subtype="init", data={"session_id": SID})
                await asyncio.Event().wait()
            finally:
                close_started.set()
                await close_release.wait()

        return gen()

    host, clock = FakeHost(), FakeClock()
    backend = ClaudeSdkBackend(query_fn=query_fn, split=SPLIT, host=host, sleep=clock.sleep)

    async def drive() -> None:
        async for _ in backend.run_turn(_turn()):
            pass

    task = asyncio.create_task(drive())
    await _settle()
    task.cancel()  # /cancel
    await close_started.wait()
    await _settle()
    assert clock.delays == [4.0]
    clock.release.set()
    await _settle()
    assert len(host.killed) == 1  # while the SDK's teardown is still waiting
    close_release.set()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_kill_turn_is_cancelled_when_aclose_returns_first() -> None:
    stream = Stream([], stall=True)
    stream.close_release.set()
    host, clock = FakeHost(), FakeClock()
    backend = _backend(stream, host, clock)

    async def drive() -> None:
        async for _ in backend.run_turn(_turn()):
            pass

    task = asyncio.create_task(drive())
    await _settle()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    clock.release.set()
    await _settle()
    assert host.killed == []


async def test_exception_leaves_teardown_to_the_sdk() -> None:
    """An SDK exception surfaces only after the generator's own ``finally`` has
    closed the CLI, so there is nothing left for the backstop to do."""
    closed: list[bool] = []

    def query_fn(*, prompt, options):
        async def gen():
            try:
                yield SystemMessage(subtype="init", data={"session_id": SID})
                raise RuntimeError("CLI crashed")
            finally:
                closed.append(True)

        return gen()

    host, clock = FakeHost(), FakeClock()
    clock.release.set()
    backend = ClaudeSdkBackend(query_fn=query_fn, split=SPLIT, host=host, sleep=clock.sleep)
    events = [e async for e in backend.run_turn(_turn())]
    await _settle()
    assert isinstance(events[-1], TurnFailed)
    assert closed == [True] and clock.delays == [] and host.killed == []


async def test_idle_guard_end_starts_kill_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(claude_sdk_backend, "_FOREIGN_RESULT_GRACE_S", 0.01)
    foreign = ResultMessage(
        subtype="success",
        duration_ms=0,
        duration_api_ms=0,
        is_error=False,
        num_turns=0,
        session_id=SID,
    )
    stream = Stream([foreign], stall=True)
    host, clock = FakeHost(), FakeClock()
    clock.release.set()
    backend = _backend(stream, host, clock)

    async def drive() -> list:
        return [e async for e in backend.run_turn(_turn())]

    task = asyncio.create_task(drive())
    await stream.close_started.wait()
    await _settle()
    assert clock.delays == [4.0] and len(host.killed) == 1
    stream.close_release.set()
    events = await task
    assert isinstance(events[-1], TurnFinished)


async def test_clean_end_never_starts_kill_turn() -> None:
    stream = Stream([_result()])
    stream.close_release.set()
    host, clock = FakeHost(), FakeClock()
    clock.release.set()
    backend = _backend(stream, host, clock)
    events = [e async for e in backend.run_turn(_turn())]
    await _settle()
    assert isinstance(events[-1], TurnFinished)
    assert clock.delays == [] and host.killed == []


async def test_default_mode_never_starts_kill_turn() -> None:
    stream = Stream([], raise_after=True)
    stream.close_release.set()
    host, clock = FakeHost(), FakeClock()
    clock.release.set()
    backend = ClaudeSdkBackend(
        query_fn=lambda *, prompt, options: stream, host=host, sleep=clock.sleep
    )
    [e async for e in backend.run_turn(_turn())]
    await _settle()
    assert clock.delays == [] and host.killed == []


# --- attachments ---------------------------------------------------------------------


async def test_attachment_failure_is_told_to_the_topic() -> None:
    host = FakeHost()
    host.put_error = HostError("timeout")
    consumed: list = []

    def query_fn(*, prompt, options):
        async def gen():
            async for message in prompt:
                consumed.append(message)
                break
            yield _result()

        return gen()

    backend = ClaudeSdkBackend(query_fn=query_fn, split=SPLIT, host=host)
    file = PromptFile(mime="text/csv", filename="a.csv", url=to_data_url(b"a,b", "text/csv"))
    events = [e async for e in backend.run_turn(_turn(files=[file]))]
    await _settle()
    assert [e.text for e in events if isinstance(e, Notice)] == [
        "Attachments could not be saved to the workspace; the agent gets only what can be "
        "shown to it inline."
    ]
    assert consumed  # the prompt still went out, inline-only


async def test_complete_launches_through_the_helper_in_split_mode() -> None:
    seen: list[Any] = []

    async def query_fn(*, prompt: str, options: Any):
        seen.append(options)
        yield ResultMessage(
            subtype="success",
            duration_ms=1,
            duration_api_ms=1,
            is_error=False,
            num_turns=1,
            session_id="s",
            result="ok",
        )

    backend = ClaudeSdkBackend(query_fn=query_fn, split=SPLIT, host=FakeHost())
    assert await backend.complete("sys", "hi", directory="/work/chaska") == "ok"
    (options,) = seen
    assert options.cli_path == SPLIT.launcher
    assert options.cwd is None
    assert options.env["BALAM_AGENT_USER"] == SPLIT.user
    assert options.env["BALAM_AGENT_CWD"] == "/work/chaska"
