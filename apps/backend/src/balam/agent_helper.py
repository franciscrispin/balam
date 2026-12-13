#!/usr/bin/python3 -I
"""The agent-side helper (ADR-0019), and the pieces Balam shares with it.

Installed as ``/usr/local/libexec/balam-agent`` (``root:root 0755``) and run by
a Balam service user through ``sudo -n -u <agent user>``: the only command the
sudoers rule allows. Everything Balam needs done on the agent's side happens
here, as the agent user, with the agent's own permissions — starting the Claude
CLI (``run-claude``), reading a file for ``send_file``, writing attachments,
running git for ``/diff``, resolving paths for the approval boundary, and
finding and signalling the agent's browsers and a cancelled turn's CLI.

It imports only the standard library — a test enforces it — because it runs
under the system ``python3 -I`` outside Balam's venv. Balam imports shared
pieces from here (:func:`resolve_fail_closed`, the size caps, the framing),
never the other way round.

Trust: the profile (which instance this is for) comes from ``SUDO_USER``, never
from argv, and the agent's environment is rebuilt from nothing out of a
root-owned profile file. Every argument Balam passes is treated as data.
"""

from __future__ import annotations

import ctypes
import json
import os
import pwd
import re
import select
import shutil
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, BinaryIO

# --- shared constants -------------------------------------------------------------

#: A valid agent user name (``BALAM_AGENT_USER``).
USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
#: The ``<name>`` of an extra instance's service user ``balam-<name>``.
PROFILE_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,20}$")
#: A key in an agent profile file.
PROFILE_KEY_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
#: A ``kill-turn`` token: ``secrets.token_hex(16)``.
TURN_TOKEN_RE = re.compile(r"^[0-9a-f]{32}$")
#: An attachment name: no slash, no NUL, at most 255 characters.
ATTACHMENT_NAME_RE = re.compile(r"^[^/\x00]{1,255}$")

DEFAULT_HELPER = "/usr/local/libexec/balam-agent"
DEFAULT_LAUNCHER = "/usr/local/libexec/balam-agent-claude"
PROFILE_DIR = "/etc/balam/agent"
PRIMARY_SERVICE_USER = "balam"
PRIMARY_PROFILE = "main"

REQUIRED_PROFILE_KEYS = ("HOME", "PATH", "BALAM_AGENT_CLI")
#: Keys only the helper or a turn may set, never the profile.
RESERVED_PROFILE_KEYS = frozenset(
    {
        "BALAM_TOPIC",
        "BALAM_INSTANCE",
        "BALAM_AGENT_CWD",
        "BALAM_AGENT_TURN",
        "BALAM_AGENT_MCP_CONFIG",
    }
)
#: Profile keys that configure the helper rather than reach the agent.
_HELPER_ONLY_KEYS = frozenset({"BALAM_AGENT_CLI", "UMASK"})
#: What ``run-claude`` copies from its own (sudo-filtered) environment.
TURN_ENV_ALLOWLIST = (
    "BALAM_TOPIC",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_AGENT_SDK_VERSION",
    "CLAUDE_CODE_ARTIFACT",
    "BALAM_AGENT_TURN",
)
#: What the helper always sets itself.
HELPER_ENV = ("USER", "LOGNAME", "SHELL", "BALAM_INSTANCE", "PWD")

#: ``--mcp-config``'s value on argv; the JSON itself travels in the environment.
MCP_PLACEHOLDER = "@balam-env"
ENV_MCP_CONFIG = "BALAM_AGENT_MCP_CONFIG"
#: The CLI's resolved executable at launch, for ``kill-turn``: the native CLI
#: re-points its symlink when it updates itself, mid-turn included.
ENV_CLI_EXE = "BALAM_AGENT_CLI_EXE"

MAX_READ_BYTES = 50 * 1024 * 1024
MAX_ATTACHMENTS = 20
MAX_ATTACHMENT_BYTES = 50 * 1024 * 1024
MAX_DIFF_BYTES = 20 * 1024 * 1024
MAX_REALPATH_ARGS = 64
ATTACHMENT_RETENTION_S = 14 * 86400
ATTACHMENTS_DIR = (".balam", "attachments")
_UNTRACKED_MAX = 1_000_000
_UNTRACKED_CONCURRENCY = 16
_GRACE_S = 5.0

#: Each subcommand's own alarm, in seconds; Balam waits the same.
TIMEOUTS = {
    "selftest": 10,
    "read-file": 60,
    "put-attachments": 60,
    "git-diff": 30,
    "realpath": 5,
    "list-browsers": 10,
    "reap-browsers": 15,
    "kill-turn": 15,
}

DAEMON_SCRIPT = "cliDaemon.js"

EX_USAGE = 64
EX_DATAERR = 65
EX_SOFTWARE = 70
EX_NOPERM = 77


class HelperError(Exception):
    """A subcommand failed: printed as ``{"error": code, "message": ...}``."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code


class HelperExit(Exception):
    """Stop with a process exit code (``run-claude`` and the common steps)."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


# --- shared with Balam ----------------------------------------------------------


def resolve_fail_closed(path: str) -> str | None:
    """Resolve ``path`` like ``realpath``, or return ``None`` if that cannot be
    done safely (ADR-0019 Part 0).

    ``os.path.realpath`` is not strict by default: a component it cannot
    ``lstat`` (EACCES) keeps its literal name, so a symlink can look as if it
    were inside a directory when it is not. Here the longest *existing* prefix is
    resolved with ``strict=True``, and the components after it are appended only
    when none is ``..`` — so a new file an edit is about to create still
    resolves, but nothing that could not be checked does.

    ``None`` on any ``OSError`` other than "does not exist", for a dangling
    symlink (it exists, so writing through it lands at its target), and for a
    ``..`` in the missing tail. Callers treat ``None`` as outside every
    directory.
    """
    if not path or "\0" in path:
        return None
    if not os.path.isabs(path):
        path = os.path.join(os.getcwd(), path)
    head = path
    tail: list[str] = []
    while True:
        try:
            resolved = os.path.realpath(head, strict=True)
            break
        except FileNotFoundError:
            pass
        except OSError:
            return None
        try:
            os.lstat(head)
        except FileNotFoundError:
            pass
        except OSError:
            return None
        else:
            return None  # exists but does not resolve: a dangling symlink
        parent, name = os.path.split(head)
        if parent == head:
            return None
        tail.append(name)
        head = parent
    rest = [part for part in reversed(tail) if part not in ("", ".")]
    if ".." in rest:
        return None
    return os.path.join(resolved, *rest) if rest else resolved


def profile_for_service_user(name: str) -> str | None:
    """The profile a service user serves: ``balam`` → ``main``,
    ``balam-<name>`` → ``<name>``; ``None`` for anything else."""
    if name == PRIMARY_SERVICE_USER:
        return PRIMARY_PROFILE
    prefix = PRIMARY_SERVICE_USER + "-"
    if name.startswith(prefix):
        rest = name[len(prefix) :]
        if PROFILE_NAME_RE.fullmatch(rest) and rest != PRIMARY_PROFILE:
            return rest
    return None


def instance_tag(profile: str) -> str:
    """The ``BALAM_INSTANCE`` value every process of a profile's turns carries."""
    return f"profile:{profile}"


# --- the common steps -------------------------------------------------------------


@dataclass
class Session:
    """What the common steps establish for one call."""

    profile: str
    user: str
    uid: int
    profile_env: dict[str, str]
    env: dict[str, str]
    cli: str
    umask: int = 0o022


def derive_profile(environ: dict[str, str], getpwnam: Callable[[str], Any] = pwd.getpwnam) -> str:
    """The profile from ``SUDO_USER`` (checked against ``SUDO_UID``), never argv."""
    sudo_user = environ.get("SUDO_USER", "")
    profile = profile_for_service_user(sudo_user)
    if profile is None:
        raise HelperExit(EX_NOPERM, f"balam-agent: not a Balam service user: {sudo_user!r}")
    try:
        uid = int(environ.get("SUDO_UID", ""))
        matches = getpwnam(sudo_user).pw_uid == uid
    except (KeyError, ValueError) as exc:
        raise HelperExit(EX_NOPERM, f"balam-agent: cannot verify {sudo_user!r}") from exc
    if not matches:
        raise HelperExit(EX_NOPERM, "balam-agent: SUDO_UID does not match SUDO_USER")
    return profile


def parse_profile(text: str) -> dict[str, str]:
    """``KEY=VALUE`` lines and ``#`` comments; no quoting, no expansion."""
    values: dict[str, str] = {}
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not PROFILE_KEY_RE.fullmatch(key):
            raise HelperExit(EX_DATAERR, f"balam-agent: bad profile line {number}")
        if key in RESERVED_PROFILE_KEYS:
            raise HelperExit(EX_DATAERR, f"balam-agent: the profile may not set {key}")
        values[key] = value
    missing = [k for k in REQUIRED_PROFILE_KEYS if not values.get(k)]
    if missing:
        raise HelperExit(EX_DATAERR, f"balam-agent: the profile lacks {', '.join(missing)}")
    if not os.path.isabs(values["BALAM_AGENT_CLI"]):
        raise HelperExit(EX_DATAERR, "balam-agent: BALAM_AGENT_CLI must be absolute")
    if "UMASK" in values:
        try:
            umask = int(values["UMASK"], 8)
        except ValueError as exc:
            raise HelperExit(EX_DATAERR, "balam-agent: UMASK must be octal") from exc
        if not 0 <= umask <= 0o777:
            raise HelperExit(EX_DATAERR, "balam-agent: UMASK is out of range")
    return values


def _no_group_or_other_write(st: os.stat_result) -> bool:
    return not st.st_mode & (stat.S_IWGRP | stat.S_IWOTH)


def load_profile(
    profile: str, profile_dir: str = PROFILE_DIR, owner_uid: int = 0
) -> dict[str, str]:
    """Read ``<profile_dir>/<profile>.env``, refusing anything root did not write.

    The file must be a regular file owned by ``owner_uid`` (root) with no group
    or other write bit, in a directory owned by root and not group- or
    other-writable.
    """
    try:
        dst = os.lstat(profile_dir)
    except OSError as exc:
        raise HelperExit(EX_NOPERM, f"balam-agent: {profile_dir}: {exc.strerror}") from exc
    if (
        not stat.S_ISDIR(dst.st_mode)
        or dst.st_uid != owner_uid
        or not _no_group_or_other_write(dst)
    ):
        raise HelperExit(EX_NOPERM, f"balam-agent: {profile_dir} must be root-owned 0755")
    path = os.path.join(profile_dir, f"{profile}.env")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY)
    except OSError as exc:
        raise HelperExit(EX_NOPERM, f"balam-agent: {path}: {exc.strerror}") from exc
    try:
        fst = os.fstat(fd)
        if (
            not stat.S_ISREG(fst.st_mode)
            or fst.st_uid != owner_uid
            or not _no_group_or_other_write(fst)
        ):
            raise HelperExit(EX_NOPERM, f"balam-agent: {path} must be root-owned, no g/o write")
        text = os.read(fd, 1024 * 1024).decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise HelperExit(EX_DATAERR, f"balam-agent: {path} is not UTF-8") from exc
    finally:
        os.close(fd)
    return parse_profile(text)


def build_env(
    profile: str,
    profile_env: dict[str, str],
    environ: dict[str, str],
    *,
    run_claude: bool,
    pw: Any,
) -> dict[str, str]:
    """The child environment, built from nothing (ADR-0019, common step 4)."""
    env = {"USER": pw.pw_name, "LOGNAME": pw.pw_name, "SHELL": pw.pw_shell or "/bin/sh"}
    env.update({k: v for k, v in profile_env.items() if k not in _HELPER_ONLY_KEYS})
    if run_claude:
        for name in TURN_ENV_ALLOWLIST:
            if name in environ:
                env[name] = environ[name]
    env["BALAM_INSTANCE"] = instance_tag(profile)
    return env


def common_steps(
    environ: dict[str, str],
    *,
    run_claude: bool,
    profile_dir: str = PROFILE_DIR,
    owner_uid: int = 0,
    getuid: Callable[[], int] = os.getuid,
    getpwnam: Callable[[str], Any] = pwd.getpwnam,
    getpwuid: Callable[[int], Any] = pwd.getpwuid,
    umask: Callable[[int], int] = os.umask,
) -> Session:
    """Refuse root, derive the profile, load it, build the environment and set
    the umask. Shared by every subcommand."""
    uid = getuid()
    if uid == 0:
        raise HelperExit(EX_NOPERM, "balam-agent: refusing to run as root")
    profile = derive_profile(environ, getpwnam)
    profile_env = load_profile(profile, profile_dir, owner_uid)
    pw = getpwuid(uid)
    mask = int(profile_env["UMASK"], 8) if "UMASK" in profile_env else 0o022
    # sudo applies the union of the caller's umask and its own, so without this
    # every agent would inherit the unit's UMask=0077.
    umask(mask)
    return Session(
        profile=profile,
        user=pw.pw_name,
        uid=uid,
        profile_env=profile_env,
        env=build_env(profile, profile_env, environ, run_claude=run_claude, pw=pw),
        cli=profile_env["BALAM_AGENT_CLI"],
        umask=mask,
    )


# --- run-claude ---------------------------------------------------------------------

PR_SET_PDEATHSIG = 1


def _libc() -> Any:
    return ctypes.CDLL(None, use_errno=True)


def _prctl_pdeathsig() -> None:
    if _libc().prctl(PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "prctl(PR_SET_PDEATHSIG) failed")


# The system python3 the helper runs under has these; some standalone builds
# (the one tests may run under) lack them, hence the libc fallbacks.


def _memfd_create(name: str, flags: int) -> int:
    if hasattr(os, "memfd_create"):
        return os.memfd_create(name, flags)
    fd = _libc().memfd_create(name.encode(), flags)
    if fd < 0:
        raise OSError(ctypes.get_errno(), "memfd_create failed")
    return fd


_SYS_PIDFD_OPEN = 434
_SYS_PIDFD_SEND_SIGNAL = 424


def _pidfd_open(pid: int) -> int:
    if hasattr(os, "pidfd_open"):
        return os.pidfd_open(pid)
    fd = _libc().syscall(_SYS_PIDFD_OPEN, pid, 0)
    if fd < 0:
        raise OSError(ctypes.get_errno(), "pidfd_open failed")
    return fd


def _pidfd_send_signal(fd: int, sig: int) -> None:
    if hasattr(signal, "pidfd_send_signal"):
        signal.pidfd_send_signal(fd, sig)
        return
    if _libc().syscall(_SYS_PIDFD_SEND_SIGNAL, fd, int(sig), None, 0) != 0:
        raise OSError(ctypes.get_errno(), "pidfd_send_signal failed")


def _mcp_arg_indexes(argv: list[str]) -> list[tuple[int, bool]]:
    """``(index, inline)`` of each ``--mcp-config`` value in argv."""
    found: list[tuple[int, bool]] = []
    for i, arg in enumerate(argv):
        if arg == "--mcp-config" and i + 1 < len(argv):
            found.append((i + 1, False))
        elif arg.startswith("--mcp-config="):
            found.append((i, True))
    return found


def run_claude(
    argv: list[str],
    environ: dict[str, str],
    session: Session,
    *,
    execve: Callable[[str, list[str], dict[str, str]], Any] = os.execve,
    chdir: Callable[[str], None] = os.chdir,
    prctl: Callable[[], None] = _prctl_pdeathsig,
    getppid: Callable[[], int] = os.getppid,
    memfd_create: Callable[[str, int], int] = _memfd_create,
) -> int:
    """Enter the workspace, move the MCP config into a memfd, and exec the CLI."""
    args = list(argv)
    env = dict(session.env)
    if args not in (["-v"], ["--version"]):
        cwd = environ.get("BALAM_AGENT_CWD", "")
        if not os.path.isabs(cwd):
            raise HelperExit(EX_SOFTWARE, "balam-agent: BALAM_AGENT_CWD must be an absolute path")
        try:
            chdir(cwd)
        except OSError as exc:
            raise HelperExit(EX_SOFTWARE, f"balam-agent: cannot enter {cwd}: {exc}") from exc
        env["PWD"] = cwd

        for index, inline in _mcp_arg_indexes(args):
            value = args[index].partition("=")[2] if inline else args[index]
            if value != MCP_PLACEHOLDER:
                raise HelperExit(EX_DATAERR, "balam-agent: --mcp-config must be @balam-env")
            raw = environ.get(ENV_MCP_CONFIG)
            try:
                parsed = json.loads(raw) if raw is not None else None
            except ValueError:
                parsed = None
            if not isinstance(parsed, dict) or not isinstance(parsed.get("mcpServers"), dict):
                raise HelperExit(EX_DATAERR, "balam-agent: BALAM_AGENT_MCP_CONFIG is not valid")
            assert raw is not None
            fd = memfd_create("balam-mcp", 0)
            os.set_inheritable(fd, True)
            os.write(fd, raw.encode())
            os.lseek(fd, 0, os.SEEK_SET)
            path = f"/proc/self/fd/{fd}"
            args[index] = f"--mcp-config={path}" if inline else path

    # Orphan protection: no setsid (the process-group layout stays as it was),
    # but die with the parent, and do not start if it is already gone.
    prctl()
    if getppid() == 1:
        raise HelperExit(EX_SOFTWARE, "balam-agent: the parent already exited")
    # Exec the resolved file, and record it: kill-turn matches the turn's CLI by
    # its exe, and the symlink may point at a newer version by then.
    cli_exe = os.path.realpath(session.cli)
    env[ENV_CLI_EXE] = cli_exe
    execve(cli_exe, [session.cli, *args], env)
    return 0  # reached only with a fake execve


# --- read-file ----------------------------------------------------------------------


def read_file(path: str, cap: int = MAX_READ_BYTES) -> bytes:
    """A regular file's bytes, read through one descriptor (no ``isfile`` race)."""
    if not os.path.isabs(path):
        raise HelperError("bad_path", "the path must be absolute")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
    except FileNotFoundError as exc:
        raise HelperError("not_found", str(exc)) from exc
    except PermissionError as exc:
        raise HelperError("permission", str(exc)) from exc
    except OSError as exc:
        raise HelperError("io", str(exc)) from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise HelperError("not_regular", "not a regular file")
        if st.st_size == 0:
            raise HelperError("empty", "the file is empty")
        if st.st_size > cap:
            raise HelperError("too_large", f"{st.st_size} bytes")
        chunks: list[bytes] = []
        remaining = st.st_size
        while remaining > 0:
            chunk = os.read(fd, min(remaining, 1024 * 1024))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
        if len(data) != st.st_size:
            raise HelperError("io", "the file changed while it was read")
        return data
    finally:
        os.close(fd)


# --- put-attachments ----------------------------------------------------------------


def _open_dir_at(dir_fd: int, name: str) -> int:
    """Open (creating if missing) a directory under ``dir_fd``, never through a
    symlink."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        return os.open(name, flags, dir_fd=dir_fd)
    except FileNotFoundError:
        pass
    try:
        os.mkdir(name, 0o777, dir_fd=dir_fd)
    except FileExistsError:
        pass
    return os.open(name, flags, dir_fd=dir_fd)


def _prune_batches(inbox_fd: int, now: float, keep: str) -> None:
    cutoff = now - ATTACHMENT_RETENTION_S
    for entry in os.listdir(inbox_fd):
        if entry == keep:
            continue
        try:
            st = os.stat(entry, dir_fd=inbox_fd, follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISDIR(st.st_mode) and st.st_mtime < cutoff:
            shutil.rmtree(entry, dir_fd=inbox_fd, ignore_errors=True)


def _valid_manifest(manifest: list[dict[str, Any]]) -> None:
    if len(manifest) > MAX_ATTACHMENTS:
        raise HelperError("too_many", f"at most {MAX_ATTACHMENTS} files")
    for item in manifest:
        name, size = item.get("name"), item.get("size")
        if (
            not isinstance(name, str)
            or not ATTACHMENT_NAME_RE.fullmatch(name)
            or name in (".", "..")
            or len(name.encode()) > 255
        ):
            raise HelperError("bad_name", repr(name))
        if not isinstance(size, int) or isinstance(size, bool) or not 0 <= size:
            raise HelperError("bad_manifest", repr(name))
        if size > MAX_ATTACHMENT_BYTES:
            raise HelperError("too_large", repr(name))


def put_attachments(
    workspace: str,
    manifest: list[dict[str, Any]],
    stream: BinaryIO,
    *,
    now: Callable[[], float] = time.time,
    token: Callable[[], str] = lambda: os.urandom(3).hex(),
) -> dict[str, Any]:
    """Write one batch under ``<ws>/.balam/attachments`` without following any
    symlink on the way; return the batch directory and each file's path."""
    _valid_manifest(manifest)
    try:
        root = os.path.realpath(workspace, strict=True)
    except OSError as exc:
        raise HelperError("not_found", str(exc)) from exc
    fds: list[int] = []
    result: dict[str, Any] = {}
    try:
        fds.append(os.open(root, os.O_RDONLY | os.O_DIRECTORY))
        balam_fd = _open_dir_at(fds[-1], ATTACHMENTS_DIR[0])
        fds.append(balam_fd)
        inbox_fd = _open_dir_at(balam_fd, ATTACHMENTS_DIR[1])
        fds.append(inbox_fd)
        stamp = datetime.fromtimestamp(now(), UTC).strftime("%Y%m%dT%H%M%S")
        batch = f"{stamp}-{token()}"
        batch_fd = _open_dir_at(inbox_fd, batch)
        fds.append(batch_fd)
        batch_path = os.path.join(root, *ATTACHMENTS_DIR, batch)
        result["batch"] = batch_path
        try:
            gfd = os.open(
                ".gitignore",
                os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW,
                0o666,
                dir_fd=balam_fd,
            )
        except OSError as exc:
            result["gitignore"] = f"skipped: {exc.strerror}"
        else:
            try:
                os.write(gfd, b"*\n")
            finally:
                os.close(gfd)
        paths: list[str | None] = []
        for item in manifest:
            data = stream.read(item["size"])
            if len(data) != item["size"]:
                raise HelperError("short_input", "stdin ended early")
            try:
                ffd = os.open(
                    item["name"],
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o666,
                    dir_fd=batch_fd,
                )
            except OSError:
                paths.append(None)
                continue
            try:
                view = memoryview(data)
                while view:
                    view = view[os.write(ffd, view) :]
                paths.append(os.path.join(batch_path, item["name"]))
            except OSError:
                paths.append(None)
            finally:
                os.close(ffd)
        result["paths"] = paths
        _prune_batches(inbox_fd, now(), batch)
    except OSError as exc:
        raise HelperError("io", exc.strerror or str(exc)) from exc
    finally:
        for fd in reversed(fds):
            os.close(fd)
    return result


# --- git-diff -----------------------------------------------------------------------


def _git(cwd: str, env: dict[str, str], *args: str, timeout: float) -> tuple[str, int]:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    if len(proc.stdout) > MAX_DIFF_BYTES:
        raise HelperError("too_large", "the diff is over 20 MB")
    return proc.stdout.decode(errors="replace"), proc.returncode


def _is_binary(path: str, sample: int = 8192) -> bool:
    try:
        with open(path, "rb") as fh:
            return b"\x00" in fh.read(sample)
    except OSError:
        return False


def git_diff(directory: str, env: dict[str, str], timeout: float = 25.0) -> dict[str, str]:
    """The same commands and synthetic headers as ``balam.git_diff``."""
    _, rc = _git(directory, env, "rev-parse", "--git-dir", timeout=timeout)
    if rc != 0:
        raise HelperError("not_a_repo", f"not inside a git repository: {directory}")
    unstaged, _ = _git(
        directory, env, "diff", "--no-color", "-U3", "--ignore-submodules=dirty", timeout=timeout
    )
    staged, _ = _git(
        directory,
        env,
        "diff",
        "--cached",
        "--no-color",
        "-U3",
        "--ignore-submodules=dirty",
        timeout=timeout,
    )
    listing, rc = _git(
        directory, env, "ls-files", "--others", "--exclude-standard", timeout=timeout
    )
    files = [f for f in listing.strip().split("\n") if f] if rc == 0 else []
    synthetic: list[str] = []
    text_files: list[str] = []
    for name in files:
        full = os.path.join(directory, name)
        try:
            size = os.stat(full).st_size
        except OSError:
            continue
        if _is_binary(full):
            synthetic.append(
                f"diff --git a/{name} b/{name}\nnew file mode 100644\n"
                f"Binary files /dev/null and b/{name} differ\n"
            )
        elif size > _UNTRACKED_MAX:
            synthetic.append(
                f"diff --git a/{name} b/{name}\nnew file mode 100644\n"
                f"Large file ({size / 1_000_000:.1f} MB) skipped\n"
            )
        else:
            text_files.append(name)

    def one(name: str) -> str:
        out, code = _git(
            directory,
            env,
            "diff",
            "--no-index",
            "--no-color",
            "-U3",
            "--",
            "/dev/null",
            name,
            timeout=timeout,
        )
        return out if code in (0, 1) else ""

    with ThreadPoolExecutor(max_workers=_UNTRACKED_CONCURRENCY) as pool:
        diffs = list(pool.map(one, text_files))
    untracked = "\n".join(synthetic + [d for d in diffs if d]) if files else ""
    if len(staged) + len(unstaged) + len(untracked) > MAX_DIFF_BYTES:
        raise HelperError("too_large", "the diff is over 20 MB")
    return {"staged": staged, "unstaged": unstaged, "untracked": untracked}


# --- realpath -----------------------------------------------------------------------


def realpath_many(paths: Sequence[str]) -> list[dict[str, str]]:
    if len(paths) > MAX_REALPATH_ARGS:
        raise HelperError("too_many", f"at most {MAX_REALPATH_ARGS} paths")
    out: list[dict[str, str]] = []
    for path in paths:
        resolved = resolve_fail_closed(path) if os.path.isabs(path) else None
        out.append({"path": resolved} if resolved is not None else {"error": "unresolvable"})
    return out


# --- processes: browsers and turns ---------------------------------------------------


def _read_environ(raw: bytes) -> dict[str, str]:
    env: dict[str, str] = {}
    for entry in raw.split(b"\0"):
        key, sep, value = entry.partition(b"=")
        if sep:
            env[key.decode(errors="replace")] = value.decode(errors="replace")
    return env


@dataclass(frozen=True)
class ProcInfo:
    pid: int
    argv: list[bytes]
    env: dict[str, str]
    exe: str | None


def _proc_info(proc_root: str, pid: int, uid: int) -> ProcInfo | None:
    base = os.path.join(proc_root, str(pid))
    try:
        if os.stat(base).st_uid != uid:
            return None
        with open(os.path.join(base, "cmdline"), "rb") as fh:
            argv = fh.read().split(b"\0")
        with open(os.path.join(base, "environ"), "rb") as fh:
            env = _read_environ(fh.read())
    except OSError:
        return None
    try:
        exe: str | None = os.readlink(os.path.join(base, "exe"))
    except OSError:
        exe = None
    return ProcInfo(pid=pid, argv=argv, env=env, exe=exe)


def _scan(proc_root: str, uid: int) -> Iterable[ProcInfo]:
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return
    for pid in sorted(int(entry) for entry in entries if entry.isdigit()):
        info = _proc_info(proc_root, pid, uid)
        if info is not None:
            yield info


def _topic_tag(value: str) -> str | None:
    chat, sep, thread = value.partition(":")
    if not sep:
        return None
    try:
        return f"{int(chat)}:{int(thread)}"
    except ValueError:
        return None


def _browser_tag(info: ProcInfo, profile: str) -> str | None:
    """The topic tag of one of this profile's browser daemons, else ``None``."""
    if not any(arg.endswith(DAEMON_SCRIPT.encode()) for arg in info.argv):
        return None
    if info.env.get("BALAM_INSTANCE") != instance_tag(profile):
        return None
    return _topic_tag(info.env.get("BALAM_TOPIC", ""))


def list_browsers(profile: str, proc_root: str, uid: int) -> list[str]:
    tags = {_browser_tag(info, profile) for info in _scan(proc_root, uid)}
    return sorted(tag for tag in tags if tag is not None)


def _wait_exited(fds: list[int], timeout: float) -> set[int]:
    """The pidfds whose process exited within ``timeout`` (a pidfd polls
    readable once its process is gone)."""
    done: set[int] = set()
    deadline = time.monotonic() + timeout
    while len(done) < len(fds):
        left = deadline - time.monotonic()
        if left <= 0:
            break
        ready, _, _ = select.select([fd for fd in fds if fd not in done], [], [], left)
        done.update(ready)
    return done


@dataclass
class Signaller:
    """The pidfd calls, injectable for tests."""

    pidfd_open: Callable[[int], int] = field(default=_pidfd_open)
    send: Callable[[int, int], None] = field(default=_pidfd_send_signal)
    wait_exited: Callable[[list[int], float], set[int]] = field(default=_wait_exited)
    close: Callable[[int], None] = field(default=os.close)


def _terminate(
    targets: list[ProcInfo],
    still_matches: Callable[[ProcInfo], bool],
    proc_root: str,
    uid: int,
    signaller: Signaller,
) -> list[ProcInfo]:
    """SIGTERM each target through a pidfd (re-checked once the pidfd is held,
    so a reused PID is never signalled), then SIGKILL whatever is still up after
    the grace period."""
    opened: list[tuple[ProcInfo, int]] = []
    for info in targets:
        try:
            fd = signaller.pidfd_open(info.pid)
        except OSError:
            continue
        fresh = _proc_info(proc_root, info.pid, uid)
        if fresh is None or not still_matches(fresh):
            signaller.close(fd)
            continue
        try:
            signaller.send(fd, signal.SIGTERM)
        except OSError:
            signaller.close(fd)
            continue
        opened.append((info, fd))
    if opened:
        exited = signaller.wait_exited([fd for _, fd in opened], _GRACE_S)
        for _, fd in opened:
            if fd not in exited:
                try:
                    signaller.send(fd, signal.SIGKILL)
                except OSError:
                    pass
            signaller.close(fd)
    return [info for info, _ in opened]


def reap_browsers(
    profile: str, tags: Sequence[str], proc_root: str, uid: int, signaller: Signaller
) -> list[str]:
    wanted = {tag for tag in tags if _topic_tag(tag) == tag}

    def matches(info: ProcInfo) -> bool:
        return _browser_tag(info, profile) in wanted

    targets = [info for info in _scan(proc_root, uid) if matches(info)]
    done = _terminate(targets, matches, proc_root, uid, signaller)
    return sorted({tag for info in done if (tag := _browser_tag(info, profile)) is not None})


def kill_turn(
    token: str, profile: str, cli: str, proc_root: str, uid: int, signaller: Signaller
) -> int:
    """SIGTERM the turn's CLI process only. Its descendants carry the same token
    but must outlive the turn (a ``setsid nohup`` service, the browser daemon),
    exactly as they outlive today's SIGTERM to the CLI."""
    if not TURN_TOKEN_RE.fullmatch(token):
        raise HelperError("bad_token", "the token must be 32 hex characters")
    # The exe run-claude recorded at launch, else (a CLI started by an older
    # helper) what BALAM_AGENT_CLI resolves to now.
    current = os.path.realpath(cli)

    def matches(info: ProcInfo) -> bool:
        if info.exe is None:
            return False
        # A version the CLI's updater has since pruned reads "<path> (deleted)".
        exe = info.exe.removesuffix(" (deleted)")
        return (
            info.env.get("BALAM_AGENT_TURN") == token
            and info.env.get("BALAM_INSTANCE") == instance_tag(profile)
            and exe in (info.env.get(ENV_CLI_EXE, current), current)
        )

    targets = [info for info in _scan(proc_root, uid) if matches(info)]
    return len(_terminate(targets, matches, proc_root, uid, signaller))


# --- selftest -----------------------------------------------------------------------


def _capabilities(proc_root: str) -> dict[str, str]:
    """This process's permitted, effective and ambient capability masks."""
    caps: dict[str, str] = {}
    try:
        with open(os.path.join(proc_root, "self", "status"), encoding="utf-8") as fh:
            for line in fh:
                key, _, value = line.partition(":")
                if key in ("CapPrm", "CapEff", "CapAmb"):
                    caps[key] = value.strip()
    except OSError:
        pass
    return caps


def selftest(session: Session, proc_root: str = "/proc") -> dict[str, Any]:
    try:
        with open(os.path.join(proc_root, "self", "cgroup"), encoding="utf-8") as fh:
            cgroup = fh.read().strip()
    except OSError:
        cgroup = ""
    return {
        "user": session.user,
        "uid": session.uid,
        "profile": session.profile,
        "instance": instance_tag(session.profile),
        "cli": session.cli,
        "cli_executable": os.path.isfile(session.cli) and os.access(session.cli, os.X_OK),
        "env_names": sorted(session.env),
        "cgroup": cgroup,
        "umask": f"{session.umask:04o}",
        # Balam holds CAP_NET_BIND_SERVICE for its port; sudo's switch to the
        # owner must have dropped it (the preflight checks these are all zero).
        "capabilities": _capabilities(proc_root),
    }


# --- entry point --------------------------------------------------------------------


def _print_json(value: Any, out: BinaryIO) -> None:
    out.write(json.dumps(value).encode() + b"\n")
    out.flush()


def _alarm(seconds: int) -> None:
    def expire(_signum: int, _frame: Any) -> None:
        raise HelperError("timeout", f"timed out after {seconds}s")

    signal.signal(signal.SIGALRM, expire)
    signal.alarm(seconds)


def _dispatch(
    sub: str,
    rest: list[str],
    session: Session,
    inp: BinaryIO,
    out: BinaryIO,
    proc_root: str,
    signaller: Signaller,
) -> None:
    if sub == "selftest":
        _print_json(selftest(session, proc_root), out)
    elif sub == "read-file":
        if len(rest) != 1:
            raise HelperError("usage", "read-file <abs path>")
        data = read_file(rest[0])
        _print_json({"size": len(data)}, out)
        out.write(data)
        out.flush()
    elif sub == "put-attachments":
        if len(rest) != 1 or not os.path.isabs(rest[0]):
            raise HelperError("usage", "put-attachments <abs workspace>")
        header = inp.readline(64 * 1024)
        try:
            manifest = json.loads(header)["files"]
        except (ValueError, KeyError, TypeError) as exc:
            raise HelperError("bad_manifest", str(exc)) from exc
        if not isinstance(manifest, list) or not all(isinstance(m, dict) for m in manifest):
            raise HelperError("bad_manifest", "files must be a list of objects")
        _print_json(put_attachments(rest[0], manifest, inp), out)
    elif sub == "git-diff":
        if len(rest) != 1 or not os.path.isabs(rest[0]):
            raise HelperError("usage", "git-diff <abs directory>")
        _print_json(git_diff(rest[0], session.env), out)
    elif sub == "realpath":
        _print_json(realpath_many(rest), out)
    elif sub == "list-browsers":
        _print_json(list_browsers(session.profile, proc_root, session.uid), out)
    elif sub == "reap-browsers":
        closed = reap_browsers(session.profile, rest, proc_root, session.uid, signaller)
        _print_json({"closed": closed}, out)
    elif sub == "kill-turn":
        if len(rest) != 1:
            raise HelperError("usage", "kill-turn <token>")
        count = kill_turn(rest[0], session.profile, session.cli, proc_root, session.uid, signaller)
        _print_json({"signalled": count}, out)


def main(
    argv: list[str] | None = None,
    environ: dict[str, str] | None = None,
    *,
    stdin: BinaryIO | None = None,
    stdout: BinaryIO | None = None,
    stderr: Any = None,
    proc_root: str = "/proc",
    session_factory: Callable[..., Session] = common_steps,
    signaller: Signaller | None = None,
    execve: Callable[[str, list[str], dict[str, str]], Any] = os.execve,
    alarm: Callable[[int], None] = _alarm,
) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    env = dict(os.environ if environ is None else environ)
    out = stdout if stdout is not None else sys.stdout.buffer
    inp = stdin if stdin is not None else sys.stdin.buffer
    err = stderr if stderr is not None else sys.stderr
    if not args:
        print("usage: balam-agent <subcommand> [args...]", file=err)
        return EX_USAGE
    sub, rest = args[0], args[1:]
    if sub != "run-claude" and sub not in TIMEOUTS:
        print(f"balam-agent: unknown subcommand {sub!r}", file=err)
        return EX_USAGE
    try:
        session = session_factory(env, run_claude=sub in ("run-claude", "selftest"))
        if sub == "run-claude":
            return run_claude(rest, env, session, execve=execve)
        alarm(TIMEOUTS[sub])
        _dispatch(sub, rest, session, inp, out, proc_root, signaller or Signaller())
        return 0
    except HelperExit as exc:
        print(exc.message, file=err)
        return exc.status
    except HelperError as exc:
        _print_json({"error": exc.code, "message": exc.message}, out)
        return 1
    except subprocess.TimeoutExpired:
        _print_json({"error": "timeout", "message": "a git command timed out"}, out)
        return 1
    except OSError as exc:
        print(f"balam-agent: {sub}: {exc}", file=err)
        return EX_SOFTWARE


if __name__ == "__main__":
    sys.exit(main())
