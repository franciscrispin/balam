"""Close the browsers agents leave open once their topic goes idle.

The browser-use skill opens Chromium through ``playwright-cli``, which runs it
under a detached daemon (``cliDaemon.js``) so the browser outlives the command
that opened it. On the SDK backend the agent's CLI process lives for one turn
only, so every browser an agent opens is orphaned when its turn ends. That is
partly wanted: the next turn in the same topic picks the open page back up. But
nothing ever closes it, and each one holds hundreds of MB on a small machine.

So the SDK backend tags every turn's environment with :data:`ENV_INSTANCE` and
:data:`ENV_TOPIC`; the Bash tool's children inherit both, so the daemon carries
them. :class:`BrowserReaper` periodically scans ``/proc`` for daemons carrying
*this* instance's tag and closes the ones whose topic has no running turn and
has been idle longer than the timeout. Another Balam instance on the same host
(or an interactive Claude session) tags differently or not at all, so its
browsers are never touched.

SIGTERM on the daemon is a graceful close: Playwright shuts Chromium down with
it, so a persistent profile's cookies are flushed. SIGKILL is the fallback.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from balam.agent_host import AgentHost

logger = logging.getLogger(__name__)

#: Which Balam instance's turn started the process (its resolved DB path).
ENV_INSTANCE = "BALAM_INSTANCE"
#: The topic whose turn started the process, as ``"<chat_id>:<thread_key>"``.
ENV_TOPIC = "BALAM_TOPIC"

#: The script every playwright-cli browser daemon runs (one per open browser).
DAEMON_SCRIPT = "cliDaemon.js"


def topic_tag(chat_id: int, thread_key: int) -> str:
    return f"{chat_id}:{thread_key}"


def parse_topic_tag(value: str) -> tuple[int, int] | None:
    chat, sep, thread = value.partition(":")
    if not sep:
        return None
    try:
        return int(chat), int(thread)
    except ValueError:
        return None


@dataclass(frozen=True)
class AgentBrowser:
    """A playwright-cli browser daemon started by one of this instance's turns."""

    pid: int
    chat_id: int
    thread_key: int


def _read_environ(raw: bytes) -> dict[str, str]:
    env: dict[str, str] = {}
    for entry in raw.split(b"\0"):
        key, sep, value = entry.partition(b"=")
        if sep:
            env[key.decode(errors="replace")] = value.decode(errors="replace")
    return env


def find_agent_browsers(instance: str, proc_root: Path = Path("/proc")) -> list[AgentBrowser]:
    """Every browser daemon tagged with ``instance``.

    Processes owned by other users can't have their environment read and are
    skipped, as are ones that exit mid-scan.
    """
    found: list[AgentBrowser] = []
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            argv = (entry / "cmdline").read_bytes().split(b"\0")
            if not any(arg.endswith(DAEMON_SCRIPT.encode()) for arg in argv):
                continue
            env = _read_environ((entry / "environ").read_bytes())
        except OSError:  # gone, or not ours (PermissionError)
            continue
        if env.get(ENV_INSTANCE) != instance:
            continue
        topic = parse_topic_tag(env.get(ENV_TOPIC, ""))
        if topic is None:
            continue
        found.append(AgentBrowser(pid=int(entry.name), chat_id=topic[0], thread_key=topic[1]))
    return found


def _is_running(pid: int, proc_root: Path) -> bool:
    """Whether ``pid`` is still a live process (a zombie counts as exited)."""
    try:
        stat = (proc_root / str(pid) / "stat").read_text()
    except OSError:
        return False
    # The state is the first field after the parenthesized command name.
    state = stat.rpartition(")")[2].split()
    return bool(state) and state[0] != "Z"


async def close_browser(
    pid: int,
    *,
    grace_s: float = 5.0,
    proc_root: Path = Path("/proc"),
    kill: Callable[[int, int], None] = os.kill,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """SIGTERM the daemon (Playwright then closes Chromium cleanly); SIGKILL it if
    it is still up after ``grace_s``."""
    try:
        kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    step = 0.1
    waited = 0.0
    while waited < grace_s:
        if not _is_running(pid, proc_root):
            return
        await sleep(step)
        waited += step
    if _is_running(pid, proc_root):
        logger.warning("browser daemon %s ignored SIGTERM; killing it", pid)
        try:
            kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


class RunningTurns(Protocol):
    """What the reaper needs from :class:`balam.turns.TurnRegistry`."""

    def get(self, chat_id: int, thread_id: int | None) -> object | None: ...

    def last_active(self, chat_id: int, thread_id: int | None) -> float | None: ...


class BrowserReaper:
    """Closes this instance's agent browsers in topics idle past ``idle_s``.

    Idle time runs from the topic's last turn start or end. A topic with no turn
    since Balam booted counts from boot, so browsers orphaned by a restart are
    closed one timeout after it.
    """

    def __init__(
        self,
        turns: RunningTurns,
        instance: str,
        *,
        idle_s: float,
        proc_root: Path = Path("/proc"),
        clock: Callable[[], float] = time.monotonic,
        close: Callable[[int], Awaitable[None]] | None = None,
        host: AgentHost | None = None,
    ) -> None:
        self._turns = turns
        self._instance = instance
        self._idle_s = idle_s
        self._proc_root = proc_root
        self._clock = clock
        self._booted = clock()
        self._close = close or (lambda pid: close_browser(pid, proc_root=proc_root))
        self._host = host

    def _is_idle(self, chat_id: int, thread_key: int, now: float) -> float | None:
        """How long the topic has been idle, or ``None`` while it is not."""
        if self._turns.get(chat_id, thread_key) is not None:
            return None
        last = self._turns.last_active(chat_id, thread_key)
        idle = now - (last if last is not None else self._booted)
        return idle if idle >= self._idle_s else None

    async def sweep(self) -> int:
        """Close every idle topic's browsers; return how many were closed."""
        if self._host is not None and not self._host.in_process:
            return await self._sweep_through_host(self._host)
        now = self._clock()
        closed = 0
        for browser in find_agent_browsers(self._instance, self._proc_root):
            idle = self._is_idle(browser.chat_id, browser.thread_key, now)
            if idle is None:
                continue
            logger.info(
                "closing idle agent browser (pid %s, topic %s, idle %.0f min)",
                browser.pid,
                topic_tag(browser.chat_id, browser.thread_key),
                idle / 60,
            )
            await self._close(browser.pid)
            closed += 1
        return closed

    async def _sweep_through_host(self, host: AgentHost) -> int:
        """The same sweep when the agent is another user (ADR-0019).

        Balam keeps the idle decision — only it knows which topics are running —
        and the helper finds and signals the browsers as the agent user, by topic
        tag. PIDs never cross the boundary.
        """
        now = self._clock()
        idle: list[str] = []
        for tag in await host.list_browsers():
            topic = parse_topic_tag(tag)
            if topic is None:
                continue
            seconds = self._is_idle(topic[0], topic[1], now)
            if seconds is None:
                continue
            logger.info("closing idle agent browser (topic %s, idle %.0f min)", tag, seconds / 60)
            idle.append(tag)
        if not idle:
            return 0
        return len(await host.reap_browsers(idle))
