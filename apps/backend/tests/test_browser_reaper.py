"""The browser reaper: closing agent browsers once their topic goes idle."""

from __future__ import annotations

import asyncio
import signal
import subprocess
import sys
from pathlib import Path

from balam.browser_reaper import (
    ENV_INSTANCE,
    ENV_TOPIC,
    BrowserReaper,
    close_browser,
    find_agent_browsers,
    parse_topic_tag,
    topic_tag,
)
from balam.turns import TurnRegistry

INSTANCE = "/srv/balam/balam.sqlite"
DAEMON_ARGV = ["node", "/usr/lib/playwright-core/lib/entry/cliDaemon.js", "default"]


def _proc(root: Path, pid: int, argv: list[str], env: dict[str, str], state: str = "S") -> None:
    d = root / str(pid)
    d.mkdir()
    (d / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
    (d / "environ").write_bytes(b"".join(f"{k}={v}\0".encode() for k, v in env.items()))
    (d / "stat").write_text(f"{pid} (node) {state} 1 {pid}")


def _tagged(chat_id: int, thread: int, instance: str = INSTANCE) -> dict[str, str]:
    return {"PATH": "/bin", ENV_INSTANCE: instance, ENV_TOPIC: topic_tag(chat_id, thread)}


class _Clock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def test_topic_tag_round_trips() -> None:
    assert parse_topic_tag(topic_tag(-100123, 0)) == (-100123, 0)
    assert parse_topic_tag("nonsense") is None
    assert parse_topic_tag("a:b") is None


def test_finds_only_this_instances_tagged_daemons(tmp_path: Path) -> None:
    _proc(tmp_path, 10, DAEMON_ARGV, _tagged(-1, 5))
    # Another Balam instance's browser on the same host: never ours to close.
    _proc(tmp_path, 11, DAEMON_ARGV, _tagged(-1, 6, instance="/other/balam.sqlite"))
    # An interactive Claude session's browser carries no tag at all.
    _proc(tmp_path, 12, DAEMON_ARGV, {"PATH": "/bin"})
    # Chromium itself inherits the tags, but only the daemon is closed.
    _proc(tmp_path, 13, ["/usr/lib/chromium/chromium", "--type=renderer"], _tagged(-1, 5))
    (tmp_path / "self").mkdir()

    assert [(b.pid, b.chat_id, b.thread_key) for b in find_agent_browsers(INSTANCE, tmp_path)] == [
        (10, -1, 5)
    ]


async def test_sweep_closes_only_browsers_in_idle_topics(tmp_path: Path) -> None:
    clock = _Clock()
    turns = TurnRegistry(clock=clock)
    _proc(tmp_path, 20, DAEMON_ARGV, _tagged(-1, 1))  # running turn
    _proc(tmp_path, 21, DAEMON_ARGV, _tagged(-1, 2))  # turn ended 10 min ago
    _proc(tmp_path, 22, DAEMON_ARGV, _tagged(-1, 3))  # turn ended 40 min ago
    _proc(tmp_path, 23, DAEMON_ARGV, _tagged(-1, 0))  # General topic, idle since boot

    closed: list[int] = []

    async def close(pid: int) -> None:
        closed.append(pid)

    reaper = BrowserReaper(
        turns, INSTANCE, idle_s=30 * 60, proc_root=tmp_path, clock=clock, close=close
    )

    loop_task = asyncio.create_task(asyncio.sleep(3600))
    try:
        clock.now = 1000.0
        for thread in (2, 3):
            done = asyncio.create_task(asyncio.sleep(0))
            await done
            turns.register(-1, thread, done, "ses", "/ws")
        clock.now = 1000.0 + 30 * 60  # topic 3 ends here …
        turns.clear(-1, 3, turns.get(-1, 3).task)
        clock.now = 1000.0 + 60 * 60  # … and topic 2 here
        turns.clear(-1, 2, turns.get(-1, 2).task)
        turns.register(-1, 1, loop_task, "ses", "/ws")
        clock.now = 1000.0 + 70 * 60

        await reaper.sweep()
    finally:
        loop_task.cancel()

    # Topic 1 is mid-turn; topic 2 only 10 min idle; topic 3 40 min; General has
    # had no turn since boot (70 min ago).
    assert sorted(closed) == [22, 23]


async def test_sweep_waits_a_full_timeout_after_boot(tmp_path: Path) -> None:
    # Browsers orphaned by a Balam restart are not closed the moment it boots.
    clock = _Clock()
    _proc(tmp_path, 30, DAEMON_ARGV, _tagged(-1, 4))
    closed: list[int] = []

    async def close(pid: int) -> None:
        closed.append(pid)

    reaper = BrowserReaper(
        TurnRegistry(clock=clock),
        INSTANCE,
        idle_s=600,
        proc_root=tmp_path,
        clock=clock,
        close=close,
    )
    clock.now += 599
    assert await reaper.sweep() == 0
    clock.now += 2
    assert await reaper.sweep() == 1
    assert closed == [30]


async def test_close_browser_stops_after_sigterm(tmp_path: Path) -> None:
    _proc(tmp_path, 40, DAEMON_ARGV, {})
    sent: list[int] = []

    def kill(pid: int, sig: int) -> None:
        sent.append(sig)
        (tmp_path / str(pid) / "stat").unlink()  # it exits

    await close_browser(40, proc_root=tmp_path, kill=kill)
    assert sent == [signal.SIGTERM]


async def test_close_browser_kills_a_daemon_that_ignores_sigterm(tmp_path: Path) -> None:
    _proc(tmp_path, 41, DAEMON_ARGV, {})
    sent: list[int] = []

    async def no_sleep(_s: float) -> None:
        return None

    await close_browser(
        41, proc_root=tmp_path, kill=lambda _p, sig: sent.append(sig), sleep=no_sleep
    )
    assert sent == [signal.SIGTERM, signal.SIGKILL]


async def test_close_browser_treats_a_zombie_as_exited(tmp_path: Path) -> None:
    _proc(tmp_path, 42, DAEMON_ARGV, {}, state="Z")
    sent: list[int] = []
    await close_browser(42, proc_root=tmp_path, kill=lambda _p, sig: sent.append(sig))
    assert sent == [signal.SIGTERM]


async def test_reaps_a_real_tagged_process(tmp_path: Path) -> None:
    # End to end against the real /proc: a stand-in daemon whose argv ends in
    # cliDaemon.js and whose environment carries this instance's tags.
    instance = str(tmp_path / "balam.sqlite")
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)", "/x/cliDaemon.js"],
        env={ENV_INSTANCE: instance, ENV_TOPIC: topic_tag(-7, 9)},
    )
    try:
        reaper = BrowserReaper(TurnRegistry(), instance, idle_s=0)
        assert await reaper.sweep() == 1
        assert proc.wait(timeout=5) == -signal.SIGTERM
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_turn_registry_stamps_activity_on_start_and_end() -> None:
    clock = _Clock(5.0)
    turns = TurnRegistry(clock=clock)
    assert turns.last_active(-1, None) is None

    async def scenario() -> None:
        task = asyncio.create_task(asyncio.sleep(0))
        turns.register(-1, None, task, "ses", "/ws")
        assert turns.last_active(-1, None) == 5.0
        clock.now = 9.0
        turns.clear(-1, None, task)
        await task

    asyncio.run(scenario())
    # The General topic (no thread id) keys as thread 0, as the reaper reads it.
    assert turns.last_active(-1, 0) == 9.0
