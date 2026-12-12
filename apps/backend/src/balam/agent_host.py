"""The one seam between Balam and the agent's side of the machine (ADR-0019).

Balam acts on agent-controlled files and processes in a handful of places:
``send_file`` reads a file the agent names, attachments are written into the
workspace, ``/diff`` runs git there, the approval boundary resolves paths, the
browser reaper signals the agent's browsers, and a cancelled turn's CLI must be
stopped. :class:`AgentHost` is that surface.

- :class:`LocalHost` is today's in-process behaviour, used when
  ``BALAM_AGENT_USER`` is unset. Its callers keep their existing code paths:
  :attr:`AgentHost.in_process` tells them to.
- :class:`HelperHost` runs each operation through the root-owned helper
  (``balam.agent_helper``) with ``sudo -n -u <agent user>``, so it happens with
  the agent's own permissions and Balam never opens, stats, resolves or signals
  an agent-side path or process itself.
"""

from __future__ import annotations

import asyncio
import contextlib
import grp
import json
import logging
import os
import pwd
import stat
import sys
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from balam import agent_helper
from balam.agent_helper import resolve_fail_closed
from balam.browser_reaper import close_browser, find_agent_browsers, parse_topic_tag, topic_tag
from balam.git_diff import diff_texts

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DiffTexts:
    """The three raw diffs ``/diff`` parses, in display order."""

    staged: str
    unstaged: str
    untracked: str


class HostError(Exception):
    """An agent-side operation failed. ``code`` is the helper's error code
    (``not_found``, ``permission``, ``too_large``, ``timeout`` …)."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


class AgentHost(Protocol):
    """Every operation Balam performs on the agent's side."""

    #: ``True`` for :class:`LocalHost`: callers then run their own in-process
    #: code, unchanged from before ADR-0019.
    in_process: bool

    async def read_file(self, path: str) -> bytes: ...

    async def put_attachments(
        self, workspace: str, files: list[tuple[str, bytes]]
    ) -> list[str | None]: ...

    async def git_diff(self, directory: str) -> DiffTexts: ...

    async def resolve_paths(self, paths: Iterable[str]) -> dict[str, str | None]: ...

    async def list_browsers(self) -> list[str]: ...

    async def reap_browsers(self, tags: Iterable[str]) -> list[str]: ...

    async def kill_turn(self, token: str) -> int: ...


class LocalHost:
    """The in-process host: Balam and its agents are the same user."""

    in_process = True

    def __init__(self, instance_id: str | None = None, proc_root: Path = Path("/proc")) -> None:
        self._instance_id = instance_id
        self._proc_root = proc_root

    async def read_file(self, path: str) -> bytes:
        try:
            return await asyncio.to_thread(Path(path).read_bytes)
        except FileNotFoundError as exc:
            raise HostError("not_found", str(exc)) from exc
        except PermissionError as exc:
            raise HostError("permission", str(exc)) from exc
        except OSError as exc:
            raise HostError("io", str(exc)) from exc

    async def put_attachments(
        self, workspace: str, files: list[tuple[str, bytes]]
    ) -> list[str | None]:
        raise HostError("unsupported", "LocalHost writes attachments in balam.attachments")

    async def git_diff(self, directory: str) -> DiffTexts:
        return DiffTexts(*await diff_texts(directory))

    async def resolve_paths(self, paths: Iterable[str]) -> dict[str, str | None]:
        return {path: resolve_fail_closed(path) for path in paths}

    async def list_browsers(self) -> list[str]:
        if self._instance_id is None:
            return []
        browsers = await asyncio.to_thread(find_agent_browsers, self._instance_id, self._proc_root)
        return sorted({topic_tag(b.chat_id, b.thread_key) for b in browsers})

    async def reap_browsers(self, tags: Iterable[str]) -> list[str]:
        if self._instance_id is None:
            return []
        wanted = set(tags)
        closed: list[str] = []
        for browser in find_agent_browsers(self._instance_id, self._proc_root):
            tag = topic_tag(browser.chat_id, browser.thread_key)
            if tag in wanted:
                await close_browser(browser.pid, proc_root=self._proc_root)
                closed.append(tag)
        return closed

    async def kill_turn(self, token: str) -> int:
        # In process, the SDK signals its own child directly; nothing to do.
        return 0


# --- the helper, through sudo (ADR-0019) ------------------------------------------


class HelperUnavailable(HostError):
    """sudo refused to run the helper (no sudoers rule, or it wants a password)."""

    def __init__(self, message: str) -> None:
        super().__init__("unavailable", message)


@dataclass(frozen=True)
class RunResult:
    returncode: int
    stdout: bytes
    stderr: bytes


#: ``(argv, env, stdin, timeout, max_stdout) -> RunResult``; injectable for tests.
Runner = Callable[[list[str], dict[str, str], bytes | None, float, int], Awaitable[RunResult]]

#: How much helper stderr is kept and logged on failure.
_STDERR_LOG_BYTES = 2048
#: Slack over a payload cap for the JSON header and framing.
_FRAMING_SLACK = 64 * 1024


async def _read_capped(
    stream: asyncio.StreamReader, cap: int, on_overflow: Callable[[], None]
) -> bytes | None:
    """Read until EOF; ``None`` if more than ``cap`` bytes arrived.

    The helper runs as the agent user, so its output is agent-controlled input:
    past the cap nothing more is kept, ``on_overflow`` stops the process, and the
    rest is drained and discarded (an undrained pipe would keep ``wait()`` from
    ever returning).
    """
    chunks: list[bytes] = []
    total = 0
    overflowed = False
    while chunk := await stream.read(64 * 1024):
        total += len(chunk)
        if overflowed:
            continue
        if total > cap:
            overflowed = True
            chunks.clear()
            on_overflow()
            continue
        chunks.append(chunk)
    return None if overflowed else b"".join(chunks)


async def subprocess_runner(
    argv: list[str], env: dict[str, str], stdin: bytes | None, timeout: float, max_stdout: int
) -> RunResult:
    """Run the helper through sudo, enforcing the timeout and the output cap."""
    proc = await asyncio.create_subprocess_exec(
        *argv,
        env=env,
        stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    assert proc.stdout is not None and proc.stderr is not None

    def stop() -> None:
        # sudo may refuse a signal from the service user; the helper's own alarm
        # then ends the call, and the caller's timeout bounds the wait.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            proc.kill()

    async def feed() -> None:
        if proc.stdin is None:
            return
        try:
            if stdin:
                proc.stdin.write(stdin)
                await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            proc.stdin.close()

    async def collect() -> RunResult:
        out, err, _ = await asyncio.gather(
            _read_capped(proc.stdout, max_stdout, stop),
            _read_capped(proc.stderr, 256 * 1024, stop),
            feed(),
        )
        code = await proc.wait()
        if out is None:
            raise HostError("too_large", f"helper output exceeded {max_stdout} bytes")
        return RunResult(code, out, err or b"")

    try:
        return await asyncio.wait_for(collect(), timeout)
    except TimeoutError as exc:
        raise HostError("timeout", f"helper timed out after {timeout:.0f}s") from exc
    finally:
        if proc.returncode is None:
            stop()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), 5)


def _json(raw: bytes) -> Any:
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise HostError("protocol", "helper output is not JSON") from exc


class HelperHost:
    """Every agent-side operation through ``sudo -n -u <user> -- <helper> <sub>``.

    The helper runs as the agent user, so any agent can ptrace or race it and
    write whatever it likes to the pipe. Every size cap is enforced here while
    reading, every call is killed on timeout, and every answer is parsed
    defensively: a forged answer can only claim what the agent could do anyway.
    """

    in_process = False

    def __init__(
        self,
        user: str,
        helper: str = agent_helper.DEFAULT_HELPER,
        runner: Runner = subprocess_runner,
        *,
        sudo: str = "/usr/bin/sudo",
    ) -> None:
        self.user = user
        self.helper = helper
        self._runner = runner
        self._sudo = sudo

    def argv(self, sub: str, *args: str) -> list[str]:
        return [self._sudo, "-n", "-u", self.user, "--", self.helper, sub, *args]

    async def _call(
        self, sub: str, *args: str, stdin: bytes | None = None, max_stdout: int = 1024 * 1024
    ) -> bytes:
        timeout = float(agent_helper.TIMEOUTS[sub])
        result = await self._runner(
            self.argv(sub, *args), {"PATH": "/usr/bin:/bin"}, stdin, timeout, max_stdout
        )
        if result.returncode == 0:
            return result.stdout
        stderr = result.stderr[:_STDERR_LOG_BYTES].decode(errors="replace").strip()
        if "a password is required" in stderr or "is not allowed to execute" in stderr:
            logger.error("sudo refused the agent helper (%s): %s", sub, stderr)
            raise HelperUnavailable(stderr)
        if stderr:
            logger.warning("agent helper %s failed (rc %s): %s", sub, result.returncode, stderr)
        try:
            body = json.loads(result.stdout.splitlines()[0]) if result.stdout else None
        except (ValueError, IndexError):
            body = None
        if isinstance(body, dict) and isinstance(body.get("error"), str):
            raise HostError(body["error"][:64], str(body.get("message", ""))[:500])
        raise HostError("helper_failed", f"{sub} exited {result.returncode}: {stderr[:200]}")

    async def selftest(self) -> dict[str, Any]:
        body = _json(await self._call("selftest"))
        if not isinstance(body, dict):
            raise HostError("protocol", "selftest did not answer an object")
        return body

    async def read_file(self, path: str) -> bytes:
        cap = agent_helper.MAX_READ_BYTES
        raw = await self._call("read-file", path, max_stdout=cap + _FRAMING_SLACK)
        header, sep, data = raw.partition(b"\n")
        parsed = _json(header) if sep else None
        size = parsed.get("size") if isinstance(parsed, dict) else None
        if not isinstance(size, int) or isinstance(size, bool) or not 0 <= size <= cap:
            raise HostError("protocol", "bad read-file header")
        if len(data) != size:
            raise HostError("protocol", f"read-file sent {len(data)} of {size} bytes")
        return data

    async def put_attachments(
        self, workspace: str, files: list[tuple[str, bytes]]
    ) -> list[str | None]:
        if len(files) > agent_helper.MAX_ATTACHMENTS:
            raise HostError("too_many", f"at most {agent_helper.MAX_ATTACHMENTS} files")
        if any(len(data) > agent_helper.MAX_ATTACHMENT_BYTES for _, data in files):
            raise HostError("too_large", "an attachment is over 50 MB")
        manifest = {"files": [{"name": name, "size": len(data)} for name, data in files]}
        stdin = json.dumps(manifest).encode() + b"\n" + b"".join(data for _, data in files)
        body = _json(await self._call("put-attachments", workspace, stdin=stdin))
        paths = body.get("paths") if isinstance(body, dict) else None
        if (
            not isinstance(paths, list)
            or len(paths) != len(files)
            or not all(p is None or isinstance(p, str) for p in paths)
        ):
            raise HostError("protocol", "bad put-attachments answer")
        if isinstance(body.get("gitignore"), str):
            logger.warning("attachments .gitignore under %s: %s", workspace, body["gitignore"])
        return paths

    async def git_diff(self, directory: str) -> DiffTexts:
        cap = agent_helper.MAX_DIFF_BYTES
        body = _json(await self._call("git-diff", directory, max_stdout=2 * cap + _FRAMING_SLACK))
        if not isinstance(body, dict) or not all(
            isinstance(body.get(k), str) for k in ("staged", "unstaged", "untracked")
        ):
            raise HostError("protocol", "bad git-diff answer")
        return DiffTexts(body["staged"], body["unstaged"], body["untracked"])

    async def resolve_paths(self, paths: Iterable[str]) -> dict[str, str | None]:
        wanted = list(dict.fromkeys(paths))
        out: dict[str, str | None] = {}
        step = agent_helper.MAX_REALPATH_ARGS
        for start in range(0, len(wanted), step):
            chunk = wanted[start : start + step]
            body = _json(await self._call("realpath", *chunk))
            if not isinstance(body, list) or len(body) != len(chunk):
                raise HostError("protocol", "bad realpath answer")
            for path, item in zip(chunk, body, strict=True):
                value = item.get("path") if isinstance(item, dict) else None
                out[path] = value if isinstance(value, str) and os.path.isabs(value) else None
        return out

    async def list_browsers(self) -> list[str]:
        body = _json(await self._call("list-browsers"))
        if not isinstance(body, list):
            raise HostError("protocol", "bad list-browsers answer")
        return [tag for tag in body if isinstance(tag, str) and parse_topic_tag(tag)]

    async def reap_browsers(self, tags: Iterable[str]) -> list[str]:
        wanted = [tag for tag in tags if parse_topic_tag(tag)]
        if not wanted:
            return []
        body = _json(await self._call("reap-browsers", *wanted))
        closed = body.get("closed") if isinstance(body, dict) else None
        if not isinstance(closed, list):
            raise HostError("protocol", "bad reap-browsers answer")
        return [tag for tag in closed if isinstance(tag, str)]

    async def kill_turn(self, token: str) -> int:
        body = _json(await self._call("kill-turn", token))
        count = body.get("signalled") if isinstance(body, dict) else None
        if not isinstance(count, int) or isinstance(count, bool):
            raise HostError("protocol", "bad kill-turn answer")
        return count


# --- boot preflight (ADR-0019) -----------------------------------------------------

#: Groups that make the agent user root-equivalent (or able to read the journal).
PRIVILEGED_GROUPS = ("docker", "sudo", "wheel", "lxd", "adm")


@dataclass
class SystemFacts:
    """What the preflight reads from the machine; injectable for tests."""

    lstat: Callable[[str], os.stat_result] = os.lstat
    getpwnam: Callable[[str], Any] = pwd.getpwnam
    getpwuid: Callable[[int], Any] = pwd.getpwuid
    geteuid: Callable[[], int] = os.geteuid
    getgrouplist: Callable[[str, int], list[int]] = os.getgrouplist
    getgrgid: Callable[[int], Any] = grp.getgrgid
    realpath: Callable[[str], str] = os.path.realpath
    exists: Callable[[str], bool] = os.path.lexists
    read_cgroup: Callable[[], str] = lambda: Path("/proc/self/cgroup").read_text().strip()
    unprivileged_port_start: Callable[[], int] = lambda: int(
        Path("/proc/sys/net/ipv4/ip_unprivileged_port_start").read_text()
    )


def _zero_mask(value: Any) -> bool:
    """Whether a ``/proc/<pid>/status`` capability mask is empty."""
    try:
        return isinstance(value, str) and int(value, 16) == 0
    except ValueError:
        return False


@dataclass
class PreflightResult:
    problems: list[str]
    warnings: list[str]


def _chain(path: str) -> list[str]:
    """``path`` and every parent directory up to ``/``."""
    out = [path]
    while (parent := os.path.dirname(out[-1])) != out[-1]:
        out.append(parent)
    return out


def _root_owned(path: str, facts: SystemFacts) -> str | None:
    """Why ``path`` (a regular file) or one of its parents is not root-owned
    and closed to group and other writes, or ``None``."""
    try:
        st = facts.lstat(path)
    except OSError as exc:
        return f"{path}: {exc.strerror or exc}"
    if not stat.S_ISREG(st.st_mode):
        return f"{path} is not a regular file"
    for item in _chain(path):
        try:
            st = facts.lstat(item)
        except OSError as exc:
            return f"{item}: {exc.strerror or exc}"
        if st.st_uid != 0:
            return f"{item} is not owned by root"
        if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            return f"{item} is group- or world-writable"
    return None


def _writable_by(path: str, uid: int, gids: set[int], facts: SystemFacts) -> str | None:
    """The first item in ``path``'s chain (literal and resolved) the agent can
    write, or ``None``: owned by it, group-writable with one of its groups, or
    world-writable."""
    chains = _chain(path)
    resolved = facts.realpath(path)
    if resolved != path:
        chains += _chain(resolved)
    for item in dict.fromkeys(chains):
        try:
            st = facts.lstat(item)
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode):
            continue  # a link's own mode is meaningless; its directory is checked
        if (
            st.st_uid == uid
            or (st.st_mode & stat.S_IWGRP and st.st_gid in gids)
            or st.st_mode & stat.S_IWOTH
        ):
            return item
    return None


def integrity_paths(config: Any, *, code_dir: str, dist_dir: str, path_env: str) -> list[str]:
    """Everything Balam runs or reads that an agent must not be able to change."""
    paths = [
        code_dir,
        sys.prefix,
        sys.base_prefix,
        dist_dir,
        config.config_path,
        *config.env_files,
        os.path.dirname(os.path.abspath(config.db_path)),
        *(d for d in path_env.split(":") if d),
    ]
    return list(dict.fromkeys(os.path.abspath(p) for p in paths))


async def preflight(
    config: Any,
    host: HelperHost,
    *,
    facts: SystemFacts | None = None,
    code_dir: str | None = None,
    dist_dir: str | None = None,
    path_env: str | None = None,
    forbidden_env: Iterable[str] = (),
) -> PreflightResult:
    """Refuse to start a half-working or pointless split (ADR-0019).

    ``forbidden_env`` are names the agent's environment must never carry (Balam's
    settings and the keys of its env files); the selftest's ``env_names`` must
    not include any of them.
    """
    facts = facts or SystemFacts()
    problems: list[str] = []
    warnings: list[str] = []
    user = config.balam_agent_user
    euid = facts.geteuid()
    if euid == 0:
        problems.append("Balam must not run as root when BALAM_AGENT_USER is set")
    own = facts.getpwuid(euid).pw_name
    try:
        agent = facts.getpwnam(user)
    except KeyError:
        problems.append(f"BALAM_AGENT_USER: no such user {user!r}")
        return PreflightResult(problems, warnings)
    if agent.pw_name == own or agent.pw_uid == euid:
        problems.append(f"BALAM_AGENT_USER: Balam already runs as {own!r}; it must be another user")
    expected_profile = agent_helper.profile_for_service_user(own)
    if expected_profile is None:
        problems.append(f"Balam runs as {own!r}, which is not a balam or balam-<name> user")

    for label, path in (
        ("BALAM_AGENT_HELPER", config.balam_agent_helper),
        ("BALAM_AGENT_LAUNCHER", config.balam_agent_launcher),
    ):
        if why := _root_owned(path, facts):
            problems.append(f"{label}: {why}")

    gids = set(facts.getgrouplist(agent.pw_name, agent.pw_gid))
    for path in integrity_paths(
        config,
        code_dir=code_dir or str(Path(__file__).resolve().parent),
        dist_dir=dist_dir or str(Path(__file__).resolve().parents[4] / "apps/frontend/dist"),
        path_env=path_env if path_env is not None else os.environ.get("PATH", ""),
    ):
        if not facts.exists(path):
            continue
        if item := _writable_by(path, agent.pw_uid, gids, facts):
            problems.append(f"{path}: {item} is writable by the agent user {user}")

    try:
        report = await host.selftest()
    except HostError as exc:
        problems.append(f"balam-agent selftest failed: {exc}")
    else:
        if report.get("user") != user:
            problems.append(f"selftest: ran as {report.get('user')!r}, not {user!r}")
        if expected_profile is not None and report.get("profile") != expected_profile:
            problems.append(
                f"selftest: profile {report.get('profile')!r}, expected {expected_profile!r}"
            )
        names = report.get("env_names")
        if not isinstance(names, list):
            problems.append("selftest: no env_names")
        elif leaked := sorted(set(names) & set(forbidden_env)):
            problems.append(f"selftest: the agent environment carries {', '.join(leaked)}")
        if report.get("cli_executable") is not True:
            problems.append(f"selftest: BALAM_AGENT_CLI {report.get('cli')!r} is not executable")
        caps = report.get("capabilities")
        if not isinstance(caps, dict) or set(caps) != {"CapPrm", "CapEff", "CapAmb"}:
            problems.append("selftest: no capabilities reported")
        elif held := sorted(k for k, v in caps.items() if not _zero_mask(v)):
            problems.append(
                f"selftest: the agent runs with capabilities ({', '.join(held)}); "
                "Balam's CAP_NET_BIND_SERVICE must not reach it"
            )
        try:
            own_cgroup = facts.read_cgroup()
        except OSError:
            own_cgroup = None
        if own_cgroup is not None and report.get("cgroup") != own_cgroup:
            problems.append(
                f"selftest: the agent runs in cgroup {report.get('cgroup')!r}, not Balam's "
                f"{own_cgroup!r}, so it would escape MemoryMax and stop-kill"
            )

    # Balam's port must be one the agent user cannot bind: onehub sends its
    # bearer secret to it, and the tunnel and OpenCode's /mcp send their traffic
    # there, so whoever holds it while Balam is down (a restart, a reboot) gets
    # them. The drop-in grants Balam CAP_NET_BIND_SERVICE for this.
    try:
        floor = facts.unprivileged_port_start()
    except (OSError, ValueError):
        floor = 1024
    if config.balam_port >= floor:
        problems.append(
            f"BALAM_PORT {config.balam_port} is not below {floor}, so the agent user can "
            "bind it while Balam is down and receive onehub's secret and the Mini App "
            "traffic: pick a free port below it (deploy/README.md, runbook step 5)"
        )

    for gid in sorted(gids):
        try:
            name = facts.getgrgid(gid).gr_name
        except KeyError:
            continue
        if name in PRIVILEGED_GROUPS:
            warnings.append(
                f"privilege separation is not effective: agent user {user} is in group {name}"
            )
    return PreflightResult(problems, warnings)
