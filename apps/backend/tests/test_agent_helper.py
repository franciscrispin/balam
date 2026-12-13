"""The agent-side helper (ADR-0019): ``balam.agent_helper``."""

from __future__ import annotations

import dataclasses
import os
from pathlib import Path

import pytest

from balam.agent_helper import resolve_fail_closed

# --- resolve_fail_closed --------------------------------------------------------


def test_resolve_existing_path(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    assert resolve_fail_closed(str(tmp_path / "a")) == os.path.realpath(tmp_path / "a")


def test_resolve_symlink_escape(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    outside = tmp_path / "outside"
    ws.mkdir()
    outside.mkdir()
    (ws / "link").symlink_to(outside)
    assert resolve_fail_closed(str(ws / "link" / "f.txt")) == os.path.join(
        os.path.realpath(outside), "f.txt"
    )


def test_resolve_missing_tail(tmp_path: Path) -> None:
    got = resolve_fail_closed(str(tmp_path / "new" / "dir" / "file.py"))
    assert got == os.path.join(os.path.realpath(tmp_path), "new", "dir", "file.py")


def test_resolve_refuses_dotdot_in_missing_tail(tmp_path: Path) -> None:
    assert resolve_fail_closed(str(tmp_path / "missing" / ".." / ".." / "etc")) is None


def test_resolve_dotdot_in_existing_prefix_follows_the_link(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    deep = tmp_path / "x" / "y"
    ws.mkdir()
    deep.mkdir(parents=True)
    (ws / "link").symlink_to(deep)
    # link/.. is x, not ws: the kernel resolves the link before the "..".
    assert resolve_fail_closed(str(ws / "link" / "..")) == os.path.realpath(tmp_path / "x")


def test_resolve_dangling_symlink_is_none(tmp_path: Path) -> None:
    (tmp_path / "dangling").symlink_to(tmp_path / "nowhere")
    assert resolve_fail_closed(str(tmp_path / "dangling")) is None
    assert resolve_fail_closed(str(tmp_path / "dangling" / "f")) is None


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_resolve_eacces_on_a_middle_component_is_none(tmp_path: Path) -> None:
    locked = tmp_path / "locked"
    (locked / "inner").mkdir(parents=True)
    locked.chmod(0)
    try:
        assert resolve_fail_closed(str(locked / "inner" / "f")) is None
    finally:
        locked.chmod(0o755)


def test_resolve_empty_or_nul_is_none() -> None:
    assert resolve_fail_closed("") is None
    assert resolve_fail_closed("/tmp/a\0b") is None


# --- the helper imports only the standard library -------------------------------


def test_helper_imports_only_the_standard_library() -> None:
    import ast
    import sys

    import balam.agent_helper as helper

    tree = ast.parse(Path(helper.__file__).read_text())
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "no relative imports"
            modules.add((node.module or "").split(".")[0])
    assert modules - sys.stdlib_module_names == set()


# --- profile derivation and parsing ---------------------------------------------

import json  # noqa: E402
import signal  # noqa: E402
import stat as stat_mod  # noqa: E402
from types import SimpleNamespace  # noqa: E402

from balam import agent_helper as h  # noqa: E402


def _pw(name: str, uid: int, shell: str = "/bin/zsh") -> SimpleNamespace:
    return SimpleNamespace(pw_name=name, pw_uid=uid, pw_shell=shell, pw_dir=f"/home/{name}")


def _users(**uids: int):
    def getpwnam(name: str) -> SimpleNamespace:
        if name not in uids:
            raise KeyError(name)
        return _pw(name, uids[name])

    return getpwnam


@pytest.mark.parametrize(
    ("sudo_user", "profile"), [("balam", "main"), ("balam-francis", "francis"), ("balam-x2", "x2")]
)
def test_profile_from_sudo_user(sudo_user: str, profile: str) -> None:
    env = {"SUDO_USER": sudo_user, "SUDO_UID": "990"}
    assert h.derive_profile(env, _users(**{sudo_user: 990})) == profile


@pytest.mark.parametrize(
    "sudo_user", ["foursy", "balam-", "balam-Main", "balam-main", "balam-a_b", "balam-" + "a" * 22]
)
def test_profile_rejects_other_users(sudo_user: str) -> None:
    with pytest.raises(h.HelperExit) as exc:
        h.derive_profile({"SUDO_USER": sudo_user, "SUDO_UID": "990"}, _users(**{sudo_user: 990}))
    assert exc.value.status == h.EX_NOPERM


def test_profile_rejects_a_uid_mismatch() -> None:
    with pytest.raises(h.HelperExit) as exc:
        h.derive_profile({"SUDO_USER": "balam", "SUDO_UID": "991"}, _users(balam=990))
    assert exc.value.status == h.EX_NOPERM


def test_profile_never_comes_from_argv(tmp_path: Path) -> None:
    """``main`` derives it from SUDO_USER whatever argv says."""
    seen: list[dict[str, str]] = []

    def factory(env: dict[str, str], *, run_claude: bool) -> h.Session:
        seen.append(env)
        raise h.HelperExit(h.EX_NOPERM, "stop")

    assert h.main(["selftest", "francis"], {"SUDO_USER": "x"}, session_factory=factory) == 77
    assert seen == [{"SUDO_USER": "x"}]


_PROFILE = (
    "HOME=/home/o\nPATH=/home/o/.local/bin:/usr/bin\nBALAM_AGENT_CLI=/home/o/.local/bin/claude\n"
)


def test_parse_profile() -> None:
    text = "# comment\n\n" + _PROFILE + "GH_CONFIG_DIR=/home/o/.config/gh-x\nLANG=C.UTF-8\n"
    assert h.parse_profile(text)["GH_CONFIG_DIR"] == "/home/o/.config/gh-x"


@pytest.mark.parametrize(
    "extra",
    [
        "BALAM_TOPIC=1:2\n",
        "BALAM_INSTANCE=x\n",
        "BALAM_AGENT_MCP_CONFIG={}\n",
        "lower=1\n",
        "NOEQUALS\n",
        "UMASK=9\n",
    ],
)
def test_parse_profile_rejects(extra: str) -> None:
    with pytest.raises(h.HelperExit) as exc:
        h.parse_profile(_PROFILE + extra)
    assert exc.value.status == h.EX_DATAERR


def test_parse_profile_requires_keys() -> None:
    with pytest.raises(h.HelperExit):
        h.parse_profile("HOME=/home/o\nPATH=/bin\n")
    with pytest.raises(h.HelperExit):
        h.parse_profile("HOME=/h\nPATH=/bin\nBALAM_AGENT_CLI=claude\n")


def _profile_dir(tmp_path: Path, text: str = _PROFILE) -> Path:
    d = tmp_path / "agent"
    d.mkdir(mode=0o755, parents=True)
    d.chmod(0o755)
    (d / "main.env").write_text(text)
    (d / "main.env").chmod(0o640)
    return d


def test_load_profile_checks_the_owner(tmp_path: Path) -> None:
    d = _profile_dir(tmp_path)
    me = os.getuid()
    assert h.load_profile("main", str(d), owner_uid=me)["HOME"] == "/home/o"
    with pytest.raises(h.HelperExit) as exc:
        h.load_profile("main", str(d), owner_uid=me + 1)
    assert exc.value.status == h.EX_NOPERM


def test_load_profile_refuses_writable_or_linked_files(tmp_path: Path) -> None:
    d = _profile_dir(tmp_path)
    me = os.getuid()
    (d / "main.env").chmod(0o660)
    with pytest.raises(h.HelperExit):
        h.load_profile("main", str(d), owner_uid=me)
    (d / "main.env").chmod(0o640)
    (d / "other.env").symlink_to(d / "main.env")
    with pytest.raises(h.HelperExit):
        h.load_profile("other", str(d), owner_uid=me)
    d.chmod(0o775)
    with pytest.raises(h.HelperExit):
        h.load_profile("main", str(d), owner_uid=me)


# --- the environment -------------------------------------------------------------


def _session(tmp_path: Path, environ: dict[str, str], *, run_claude: bool, text: str = _PROFILE):
    d = _profile_dir(tmp_path, text)
    masks: list[int] = []
    session = h.common_steps(
        {"SUDO_USER": "balam", "SUDO_UID": "990", **environ},
        run_claude=run_claude,
        profile_dir=str(d),
        owner_uid=os.getuid(),
        getuid=lambda: 1000,
        getpwnam=_users(balam=990),
        getpwuid=lambda uid: _pw("owner", uid),
        umask=lambda m: masks.append(m) or 0o077,
    )
    return session, masks


def test_env_is_built_from_the_allowlist_only(tmp_path: Path) -> None:
    environ = {
        "INBOX_INTEGRATION_SECRET": "s",
        "TELEGRAM_BOT_TOKEN": "t",
        "LD_PRELOAD": "/x.so",
        "BALAM_TOPIC": "-100:5",
        "BALAM_AGENT_TURN": "a" * 32,
        "CLAUDE_CODE_ENTRYPOINT": "sdk-py",
        "BALAM_INSTANCE": "forged",
    }
    session, _ = _session(tmp_path, environ, run_claude=True)
    assert session.env == {
        "USER": "owner",
        "LOGNAME": "owner",
        "SHELL": "/bin/zsh",
        "HOME": "/home/o",
        "PATH": "/home/o/.local/bin:/usr/bin",
        "BALAM_TOPIC": "-100:5",
        "BALAM_AGENT_TURN": "a" * 32,
        "CLAUDE_CODE_ENTRYPOINT": "sdk-py",
        "BALAM_INSTANCE": "profile:main",
    }
    other, _ = _session(tmp_path / "b", environ, run_claude=False)
    assert "BALAM_TOPIC" not in other.env


def test_refuses_root(tmp_path: Path) -> None:
    with pytest.raises(h.HelperExit) as exc:
        h.common_steps({}, run_claude=False, getuid=lambda: 0)
    assert exc.value.status == h.EX_NOPERM


@pytest.mark.parametrize(("extra", "mask"), [("", 0o022), ("UMASK=0027\n", 0o027)])
def test_umask_is_reset(tmp_path: Path, extra: str, mask: int) -> None:
    old = os.umask(0o077)
    try:
        session, masks = _session(tmp_path, {}, run_claude=True, text=_PROFILE + extra)
    finally:
        os.umask(old)
    assert masks == [mask]
    assert "UMASK" not in session.env and "BALAM_AGENT_CLI" not in session.env


# --- run-claude ------------------------------------------------------------------


class _Exec:
    def __init__(self) -> None:
        self.calls: list[tuple[str, list[str], dict[str, str]]] = []

    def __call__(self, path: str, argv: list[str], env: dict[str, str]) -> None:
        self.calls.append((path, argv, env))


def _run(tmp_path: Path, argv: list[str], environ: dict[str, str], **kw):
    session, _ = _session(tmp_path, environ, run_claude=True)
    fake = _Exec()
    events: list[str] = []
    kw.setdefault("prctl", lambda: events.append("prctl"))
    kw.setdefault("getppid", lambda: 4242)
    status = h.run_claude(argv, environ, session, execve=fake, **kw)
    return status, fake, events


def test_run_claude_enters_the_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.chdir(tmp_path)
    called = []
    monkeypatch.setattr(os, "setsid", lambda: called.append("setsid"))
    status, fake, events = _run(
        tmp_path, ["--output-format", "stream-json"], {"BALAM_AGENT_CWD": str(ws)}
    )
    assert status == 0
    assert os.getcwd() == str(ws)
    path, argv, env = fake.calls[0]
    assert path == "/home/o/.local/bin/claude"
    assert argv == [path, "--output-format", "stream-json"]
    assert env["PWD"] == str(ws)
    assert events == ["prctl"]
    assert called == []  # no setsid


def test_run_claude_cannot_enter_the_workspace(tmp_path: Path) -> None:
    with pytest.raises(h.HelperExit) as exc:
        _run(tmp_path, ["-p"], {"BALAM_AGENT_CWD": str(tmp_path / "missing")})
    assert exc.value.status == 70
    with pytest.raises(h.HelperExit) as exc:
        _run(tmp_path / "b", ["-p"], {"BALAM_AGENT_CWD": "relative"})
    assert exc.value.status == 70


def test_run_claude_version_skips_cwd_and_mcp(tmp_path: Path) -> None:
    status, fake, _ = _run(tmp_path, ["-v"], {})
    assert status == 0 and fake.calls[0][1][1:] == ["-v"]


@pytest.mark.parametrize("inline", [False, True])
def test_run_claude_moves_mcp_config_into_a_memfd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inline: bool
) -> None:
    monkeypatch.chdir(tmp_path)
    config = json.dumps({"mcpServers": {"x": {"type": "http", "url": "u", "headers": {"A": "s"}}}})
    rfd, wfd = os.pipe()
    os.close(rfd)
    os.close(wfd)
    made: list[int] = []

    def memfd(name: str, flags: int) -> int:
        fd = os.open(tmp_path / "memfd", os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o600)
        made.append(fd)
        assert (name, flags) == ("balam-mcp", 0)
        return fd

    argv = ["--mcp-config=@balam-env"] if inline else ["--mcp-config", "@balam-env"]
    environ = {"BALAM_AGENT_CWD": str(tmp_path), "BALAM_AGENT_MCP_CONFIG": config}
    _, fake, _ = _run(tmp_path, argv, environ, memfd_create=memfd)
    _, got, env = fake.calls[0]
    fd = made[0]
    expected = f"/proc/self/fd/{fd}"
    assert got[1:] == ([f"--mcp-config={expected}"] if inline else ["--mcp-config", expected])
    assert os.read(fd, 10_000).decode() == config  # rewound to 0
    assert "BALAM_AGENT_MCP_CONFIG" not in env
    assert all(config not in arg for arg in got)
    os.close(fd)


def test_run_claude_real_memfd_is_readable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    config = json.dumps({"mcpServers": {}})
    environ = {"BALAM_AGENT_CWD": str(tmp_path), "BALAM_AGENT_MCP_CONFIG": config}
    _, fake, _ = _run(tmp_path, ["--mcp-config", "@balam-env"], environ)
    path = fake.calls[0][1][2]
    assert Path(path).read_text() == config


@pytest.mark.parametrize(
    "environ_extra",
    [{}, {"BALAM_AGENT_MCP_CONFIG": "not json"}, {"BALAM_AGENT_MCP_CONFIG": '{"x": 1}'}],
)
def test_run_claude_rejects_a_bad_mcp_config(tmp_path: Path, environ_extra) -> None:
    environ = {"BALAM_AGENT_CWD": str(tmp_path), **environ_extra}
    with pytest.raises(h.HelperExit) as exc:
        _run(tmp_path, ["--mcp-config", "@balam-env"], environ)
    assert exc.value.status == 65


def test_run_claude_rejects_mcp_secrets_on_argv(tmp_path: Path) -> None:
    environ = {"BALAM_AGENT_CWD": str(tmp_path)}
    with pytest.raises(h.HelperExit) as exc:
        _run(tmp_path, ["--mcp-config", '{"mcpServers": {}}'], environ)
    assert exc.value.status == 65


def test_run_claude_exits_if_orphaned(tmp_path: Path) -> None:
    with pytest.raises(h.HelperExit) as exc:
        _run(tmp_path, ["-v"], {}, getppid=lambda: 1)
    assert exc.value.status == 70


# --- read-file -------------------------------------------------------------------


def test_read_file_regular(tmp_path: Path) -> None:
    (tmp_path / "f").write_bytes(b"hello")
    assert h.read_file(str(tmp_path / "f")) == b"hello"


@pytest.mark.parametrize(
    ("make", "code"),
    [
        (lambda p: p.write_bytes(b""), "empty"),
        (lambda p: p.mkdir(), "not_regular"),
        (lambda p: os.mkfifo(p), "not_regular"),
        (lambda p: None, "not_found"),
    ],
)
def test_read_file_refuses(tmp_path: Path, make, code: str) -> None:
    path = tmp_path / "f"
    make(path)
    with pytest.raises(h.HelperError) as exc:
        h.read_file(str(path))
    assert exc.value.code == code


def test_read_file_cap(tmp_path: Path) -> None:
    (tmp_path / "f").write_bytes(b"x" * 11)
    with pytest.raises(h.HelperError) as exc:
        h.read_file(str(tmp_path / "f"), cap=10)
    assert exc.value.code == "too_large"


def test_read_file_symlink_to_dir_and_devices(tmp_path: Path) -> None:
    (tmp_path / "d").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "d")
    for path in (str(tmp_path / "link"), "/dev/zero"):
        with pytest.raises(h.HelperError) as exc:
            h.read_file(path)
        assert exc.value.code == "not_regular"


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads anything")
def test_read_file_permission(tmp_path: Path) -> None:
    (tmp_path / "f").write_bytes(b"x")
    (tmp_path / "f").chmod(0)
    with pytest.raises(h.HelperError) as exc:
        h.read_file(str(tmp_path / "f"))
    assert exc.value.code == "permission"


def test_main_read_file_framing(tmp_path: Path) -> None:
    import io

    (tmp_path / "f").write_bytes(b"a\nb\0c")
    out = io.BytesIO()
    status = h.main(
        ["read-file", str(tmp_path / "f")],
        {},
        stdout=out,
        session_factory=lambda env, run_claude: None,
        alarm=lambda s: None,
    )
    assert status == 0
    assert out.getvalue() == b'{"size": 5}\na\nb\x00c'


def test_main_reports_errors_as_json(tmp_path: Path) -> None:
    import io

    out = io.BytesIO()
    status = h.main(
        ["read-file", str(tmp_path / "missing")],
        {},
        stdout=out,
        session_factory=lambda env, run_claude: None,
        alarm=lambda s: None,
    )
    assert status == 1
    assert json.loads(out.getvalue())["error"] == "not_found"


# --- put-attachments --------------------------------------------------------------


def _put(ws: Path, files: list[tuple[str, bytes]], **kw):
    import io

    manifest = [{"name": n, "size": len(d)} for n, d in files]
    stream = io.BytesIO(b"".join(d for _, d in files))
    return h.put_attachments(str(ws), manifest, stream, token=lambda: "abc123", **kw)


def test_put_attachments_layout(tmp_path: Path) -> None:
    result = _put(tmp_path, [("a.txt", b"A"), ("b.bin", b"\0B")], now=lambda: 0.0)
    batch = tmp_path / ".balam" / "attachments" / "19700101T000000-abc123"
    assert result["batch"] == str(batch.resolve())
    assert result["paths"] == [str(batch.resolve() / "a.txt"), str(batch.resolve() / "b.bin")]
    assert (batch / "b.bin").read_bytes() == b"\0B"
    assert (tmp_path / ".balam" / ".gitignore").read_text() == "*\n"


def test_put_attachments_refuses_a_symlinked_balam_dir(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    ws = tmp_path / "ws"
    outside.mkdir()
    ws.mkdir()
    (ws / ".balam").symlink_to(outside)
    with pytest.raises(h.HelperError):
        _put(ws, [("a.txt", b"A")])
    assert list(outside.iterdir()) == []


def test_put_attachments_does_not_follow_a_gitignore_link(tmp_path: Path) -> None:
    target = tmp_path / "victim"
    target.write_text("keep")
    (tmp_path / ".balam").mkdir()
    (tmp_path / ".balam" / ".gitignore").symlink_to(target)
    result = _put(tmp_path, [("a.txt", b"A")])
    assert target.read_text() == "keep"
    assert result["gitignore"].startswith("skipped")
    assert result["paths"][0] is not None


def test_put_attachments_colliding_name_is_none(tmp_path: Path) -> None:
    result = _put(tmp_path, [("a.txt", b"A"), ("a.txt", b"B")])
    assert result["paths"][0] is not None and result["paths"][1] is None


@pytest.mark.parametrize("name", ["", ".", "..", "a/b", "a\0b", "x" * 256])
def test_put_attachments_invalid_names(tmp_path: Path, name: str) -> None:
    with pytest.raises(h.HelperError) as exc:
        _put(tmp_path, [(name, b"A")])
    assert exc.value.code == "bad_name"
    assert not (tmp_path / ".balam").exists()


def test_put_attachments_limits(tmp_path: Path) -> None:
    with pytest.raises(h.HelperError):
        _put(tmp_path, [(f"f{i}", b"") for i in range(h.MAX_ATTACHMENTS + 1)])
    with pytest.raises(h.HelperError):
        h.put_attachments(
            str(tmp_path),
            [{"name": "big", "size": h.MAX_ATTACHMENT_BYTES + 1}],
            __import__("io").BytesIO(),
        )


def test_put_attachments_prunes_old_batches_without_following_links(tmp_path: Path) -> None:
    inbox = tmp_path / ".balam" / "attachments"
    old = inbox / "old"
    old.mkdir(parents=True)
    (old / "f").write_text("x")
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep").write_text("keep")
    (inbox / "linked").symlink_to(victim)
    os.utime(old, (0, 0))
    os.utime(inbox / "linked", (0, 0), follow_symlinks=False)
    _put(tmp_path, [("a.txt", b"A")], now=lambda: 30 * 86400.0)
    assert not old.exists()
    assert (victim / "keep").read_text() == "keep"


# --- realpath ----------------------------------------------------------------------


def test_realpath_many(tmp_path: Path) -> None:
    (tmp_path / "link").symlink_to("/etc")
    got = h.realpath_many([str(tmp_path / "link" / "x"), "relative", str(tmp_path / "m" / "..")])
    assert got == [{"path": "/etc/x"}, {"error": "unresolvable"}, {"error": "unresolvable"}]
    with pytest.raises(h.HelperError):
        h.realpath_many(["/"] * (h.MAX_REALPATH_ARGS + 1))


# --- git-diff ----------------------------------------------------------------------


async def test_git_diff_matches_the_local_parser(git_repo: Path) -> None:
    from balam.git_diff import get_hunks, parse_diff

    (git_repo / "hello.py").write_text("def hello():\n    return 2\n")
    (git_repo / "staged.py").write_text("x = 1\n")
    import subprocess

    subprocess.run(["git", "add", "staged.py"], cwd=git_repo, check=True)
    (git_repo / "new.txt").write_text("new\n")
    (git_repo / "blob.bin").write_bytes(b"\0\1\2")
    (git_repo / "huge.txt").write_text("y\n" * 600_000)
    env = {"PATH": os.environ["PATH"], "HOME": str(git_repo)}

    texts = h.git_diff(str(git_repo), env)

    hunks = parse_diff(texts["staged"]) + parse_diff(texts["unstaged"])
    hunks += parse_diff(texts["untracked"])
    assert hunks == await get_hunks(str(git_repo))
    assert {x.file_path for x in hunks if x.is_binary} == {"blob.bin", "huge.txt"}


def test_git_diff_not_a_repo(tmp_path: Path) -> None:
    with pytest.raises(h.HelperError) as exc:
        h.git_diff(str(tmp_path), {"PATH": os.environ["PATH"], "GIT_CEILING_DIRECTORIES": "/"})
    assert exc.value.code == "not_a_repo"


# --- processes ---------------------------------------------------------------------

UID = os.getuid()
TOKEN = "0123456789abcdef0123456789abcdef"


def _proc(root: Path, pid: int, argv: list[str], env: dict[str, str], exe: str = "/bin/x"):
    d = root / str(pid)
    d.mkdir()
    (d / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
    (d / "environ").write_bytes(b"\0".join(f"{k}={v}".encode() for k, v in env.items()) + b"\0")
    (d / "exe").symlink_to(exe)


class _Sig:
    def __init__(self, exit_on_term: set[int] = frozenset()) -> None:
        self.sent: list[tuple[int, int]] = []
        self.exit_on_term = exit_on_term

    def signaller(self) -> h.Signaller:
        return h.Signaller(
            pidfd_open=lambda pid: pid + 10_000,
            send=lambda fd, sig: self.sent.append((fd - 10_000, sig)),
            wait_exited=lambda fds, t: {fd for fd in fds if fd - 10_000 in self.exit_on_term},
            close=lambda fd: None,
        )


def _browser_env(profile: str, topic: str) -> dict[str, str]:
    return {"BALAM_INSTANCE": f"profile:{profile}", "BALAM_TOPIC": topic}


def _fake_proc(tmp_path: Path) -> Path:
    root = tmp_path / "proc"
    root.mkdir(parents=True)
    node = ["node", "/x/cliDaemon.js"]
    _proc(root, 11, node, _browser_env("main", "-100:5"))
    _proc(root, 12, node, _browser_env("main", "-100:6"))
    _proc(root, 13, node, _browser_env("francis", "-100:5"))  # another profile
    _proc(root, 14, ["bash"], _browser_env("main", "-100:5"))  # not a daemon
    return root


def test_list_browsers(tmp_path: Path) -> None:
    assert h.list_browsers("main", str(_fake_proc(tmp_path)), UID) == ["-100:5", "-100:6"]
    assert h.list_browsers("francis", str(_fake_proc(tmp_path / "b")), UID) == ["-100:5"]


def test_reap_browsers_term_then_kill(tmp_path: Path) -> None:
    root = _fake_proc(tmp_path)
    sig = _Sig(exit_on_term={11})
    closed = h.reap_browsers("main", ["-100:5", "-100:6", "evil"], str(root), UID, sig.signaller())
    assert closed == ["-100:5", "-100:6"]
    assert sig.sent == [
        (11, signal.SIGTERM),
        (12, signal.SIGTERM),
        (12, signal.SIGKILL),
    ]


def test_reap_never_touches_another_profile(tmp_path: Path) -> None:
    root = _fake_proc(tmp_path)
    sig = _Sig()
    h.reap_browsers("main", ["-100:5"], str(root), UID, sig.signaller())
    assert {pid for pid, _ in sig.sent} == {11}


def test_kill_turn_signals_only_the_cli(tmp_path: Path) -> None:
    root = tmp_path / "proc"
    root.mkdir()
    cli = tmp_path / "claude-2.0"
    cli.write_text("")
    (tmp_path / "claude").symlink_to(cli)
    turn = {"BALAM_AGENT_TURN": TOKEN, "BALAM_INSTANCE": "profile:main"}
    _proc(root, 21, ["claude"], turn, exe=str(cli))  # the CLI
    _proc(root, 22, ["bash", "-c", "x"], turn, exe="/usr/bin/bash")  # a tool shell
    _proc(root, 23, ["setsid", "nohup", "srv"], turn, exe="/usr/bin/srv")  # detached service
    _proc(root, 24, ["node", "/x/cliDaemon.js"], turn, exe="/usr/bin/node")  # browser
    _proc(root, 25, ["claude"], {**turn, "BALAM_INSTANCE": "profile:francis"}, exe=str(cli))
    _proc(root, 26, ["claude"], {**turn, "BALAM_AGENT_TURN": "f" * 32}, exe=str(cli))
    sig = _Sig()
    count = h.kill_turn(TOKEN, "main", str(tmp_path / "claude"), str(root), UID, sig.signaller())
    assert count == 1
    assert sig.sent == [(21, signal.SIGTERM), (21, signal.SIGKILL)]
    # Twice does no harm.
    sig2 = _Sig(exit_on_term={21})
    h.kill_turn(TOKEN, "main", str(tmp_path / "claude"), str(root), UID, sig2.signaller())
    assert sig2.sent == [(21, signal.SIGTERM)]


def test_kill_turn_finds_a_cli_started_before_an_update(tmp_path: Path) -> None:
    """The native CLI re-points its symlink when it updates itself: a turn that
    started on the old version is matched by the exe run-claude recorded."""
    root = tmp_path / "proc"
    root.mkdir()
    old, new = tmp_path / "versions" / "2.0", tmp_path / "versions" / "2.1"
    old.parent.mkdir()
    old.write_text("")
    new.write_text("")
    (tmp_path / "claude").symlink_to(new)  # updated after the turn started
    turn = {
        "BALAM_AGENT_TURN": TOKEN,
        "BALAM_INSTANCE": "profile:main",
        h.ENV_CLI_EXE: str(old),
    }
    _proc(root, 31, ["claude"], turn, exe=str(old))
    _proc(root, 32, ["claude"], turn, exe=f"{old} (deleted)")  # old version pruned
    _proc(root, 33, ["bash", "-c", "x"], turn, exe="/usr/bin/bash")  # a tool shell
    sig = _Sig(exit_on_term={31, 32})
    count = h.kill_turn(TOKEN, "main", str(tmp_path / "claude"), str(root), UID, sig.signaller())
    assert count == 2
    assert sig.sent == [(31, signal.SIGTERM), (32, signal.SIGTERM)]


def test_run_claude_records_the_resolved_cli(tmp_path: Path) -> None:
    session, _ = _session(tmp_path, {}, run_claude=True)
    version = tmp_path / "versions" / "2.0"
    version.parent.mkdir()
    version.write_text("")
    link = tmp_path / "claude"
    link.symlink_to(version)
    session = dataclasses.replace(session, cli=str(link))
    fake = _Exec()
    h.run_claude(["-v"], {}, session, execve=fake, prctl=lambda: None, getppid=lambda: 4242)
    path, argv, env = fake.calls[0]
    assert path == str(version) and argv[0] == str(link)
    assert env[h.ENV_CLI_EXE] == str(version)


def test_kill_turn_rejects_a_bad_token(tmp_path: Path) -> None:
    with pytest.raises(h.HelperError):
        h.kill_turn("../x", "main", "/bin/true", str(tmp_path), UID, _Sig().signaller())


def test_processes_of_other_users_are_skipped(tmp_path: Path) -> None:
    root = _fake_proc(tmp_path)
    assert h.list_browsers("main", str(root), UID + 1) == []


def test_selftest_reports(tmp_path: Path) -> None:
    session, _ = _session(tmp_path, {}, run_claude=True)
    (tmp_path / "proc" / "self").mkdir(parents=True)
    (tmp_path / "proc" / "self" / "cgroup").write_text("0::/system.slice/balam.service\n")
    (tmp_path / "proc" / "self" / "status").write_text(
        "Name:\tpython3\nCapInh:\t0000000000000000\nCapPrm:\t0000000000000000\n"
        "CapEff:\t0000000000000000\nCapBnd:\t000001ffffffffff\nCapAmb:\t0000000000000000\n"
    )
    report = h.selftest(session, str(tmp_path / "proc"))
    assert report["capabilities"] == {
        "CapPrm": "0000000000000000",
        "CapEff": "0000000000000000",
        "CapAmb": "0000000000000000",
    }
    assert report["user"] == "owner"
    assert report["profile"] == "main"
    assert report["instance"] == "profile:main"
    assert report["cgroup"] == "0::/system.slice/balam.service"
    assert report["cli_executable"] is False
    assert stat_mod.S_IMODE(int(report["umask"], 8)) == 0o022
