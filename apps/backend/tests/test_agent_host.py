"""HelperHost (sudo transport) and the boot preflight (ADR-0019).

No real sudo, no second user, no root: an injected runner records argv and env
and returns canned output.
"""

from __future__ import annotations

import json
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from balam.agent_host import (
    DiffTexts,
    HelperHost,
    HelperUnavailable,
    HostError,
    RunResult,
    SystemFacts,
    preflight,
    subprocess_runner,
)


class Runner:
    def __init__(self, *results: RunResult) -> None:
        self.results = list(results)
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, argv, env, stdin, timeout, max_stdout) -> RunResult:
        self.calls.append(
            {"argv": argv, "env": env, "stdin": stdin, "timeout": timeout, "max": max_stdout}
        )
        return self.results.pop(0)


def ok(body: Any) -> RunResult:
    raw = body if isinstance(body, bytes) else json.dumps(body).encode() + b"\n"
    return RunResult(0, raw, b"")


def _host(*results: RunResult) -> tuple[HelperHost, Runner]:
    runner = Runner(*results)
    return HelperHost("foursy", "/usr/local/libexec/balam-agent", runner), runner


async def test_argv_and_env_are_exact() -> None:
    host, runner = _host(ok({"signalled": 1}))
    assert await host.kill_turn("a" * 32) == 1
    call = runner.calls[0]
    assert call["argv"] == [
        "/usr/bin/sudo",
        "-n",
        "-u",
        "foursy",
        "--",
        "/usr/local/libexec/balam-agent",
        "kill-turn",
        "a" * 32,
    ]
    assert call["env"] == {"PATH": "/usr/bin:/bin"}
    assert call["timeout"] == 15


async def test_password_required_is_unavailable() -> None:
    host, _ = _host(RunResult(1, b"", b"sudo: a password is required\n"))
    with pytest.raises(HelperUnavailable):
        await host.list_browsers()


async def test_helper_error_json_is_mapped() -> None:
    host, _ = _host(RunResult(1, b'{"error": "permission", "message": "nope"}\n', b""))
    with pytest.raises(HostError) as exc:
        await host.read_file("/etc/shadow")
    assert exc.value.code == "permission"


@pytest.mark.parametrize("raw", [b"not json\n", b"[1, 2]\n", b"{}\n"])
async def test_malformed_json_is_an_error_not_a_crash(raw: bytes) -> None:
    host, _ = _host(ok(raw))
    with pytest.raises(HostError) as exc:
        await host.kill_turn("a" * 32)
    assert exc.value.code == "protocol"


async def test_nonzero_without_json_is_helper_failed() -> None:
    host, _ = _host(RunResult(70, b"", b"balam-agent: cannot enter /x"))
    with pytest.raises(HostError) as exc:
        await host.selftest()
    assert exc.value.code == "helper_failed"


async def test_read_file_framing() -> None:
    host, runner = _host(ok(b'{"size": 3}\nab\n'))
    assert await host.read_file("/ws/f") == b"ab\n"
    assert runner.calls[0]["max"] > 50 * 1024 * 1024


@pytest.mark.parametrize(
    "raw",
    [
        b'{"size": 5}\nab',  # short read
        b'{"size": 1}\nab',  # long read
        b'{"size": 999999999999}\n',  # beyond the cap
        b'{"size": -1}\n',
        b"no header",
    ],
)
async def test_read_file_framing_rejects(raw: bytes) -> None:
    host, _ = _host(ok(raw))
    with pytest.raises(HostError):
        await host.read_file("/ws/f")


async def test_put_attachments_stdin_framing() -> None:
    host, runner = _host(ok({"batch": "/ws/b", "paths": ["/ws/b/a", None]}))
    paths = await host.put_attachments("/ws", [("a", b"AA"), ("b", b"B")])
    assert paths == ["/ws/b/a", None]
    stdin = runner.calls[0]["stdin"]
    header, _, body = stdin.partition(b"\n")
    assert json.loads(header) == {"files": [{"name": "a", "size": 2}, {"name": "b", "size": 1}]}
    assert body == b"AAB"
    assert runner.calls[0]["argv"][-2:] == ["put-attachments", "/ws"]


async def test_put_attachments_answer_must_match() -> None:
    host, _ = _host(ok({"paths": ["/ws/b/a"]}))
    with pytest.raises(HostError):
        await host.put_attachments("/ws", [("a", b"A"), ("b", b"B")])


async def test_put_attachments_caps_before_calling() -> None:
    host, runner = _host()
    with pytest.raises(HostError):
        await host.put_attachments("/ws", [(f"f{i}", b"") for i in range(21)])
    assert runner.calls == []


async def test_git_diff() -> None:
    host, _ = _host(ok({"staged": "s", "unstaged": "u", "untracked": "n"}))
    assert await host.git_diff("/ws") == DiffTexts("s", "u", "n")


async def test_resolve_paths_batches_and_rejects_relative_answers() -> None:
    paths = [f"/p/{i}" for i in range(70)]
    first = [{"path": p} for p in paths[:64]]
    first[1] = {"path": "relative"}
    first[2] = {"error": "unresolvable"}
    host, runner = _host(ok(first), ok([{"path": p} for p in paths[64:]]))
    got = await host.resolve_paths(paths)
    assert len(runner.calls) == 2
    assert got["/p/0"] == "/p/0" and got["/p/1"] is None and got["/p/2"] is None
    assert got["/p/69"] == "/p/69"


async def test_browsers() -> None:
    host, runner = _host(ok(["-1:2", "junk", 5]), ok({"closed": ["-1:2"]}))
    assert await host.list_browsers() == ["-1:2"]
    assert await host.reap_browsers(["-1:2", "nope"]) == ["-1:2"]
    assert runner.calls[1]["argv"][-2:] == ["reap-browsers", "-1:2"]


async def test_subprocess_runner_caps_output_and_times_out(tmp_path: Path) -> None:
    script = tmp_path / "big.sh"
    script.write_text("#!/bin/sh\nhead -c 200000 /dev/zero\n")
    script.chmod(0o755)
    with pytest.raises(HostError) as exc:
        await subprocess_runner([str(script)], {"PATH": "/usr/bin:/bin"}, None, 5, 1000)
    assert exc.value.code == "too_large"
    slow = tmp_path / "slow.sh"
    slow.write_text("#!/bin/sh\nexec sleep 5\n")
    slow.chmod(0o755)
    with pytest.raises(HostError) as exc:
        await subprocess_runner([str(slow)], {"PATH": "/usr/bin:/bin"}, None, 0.2, 1000)
    assert exc.value.code == "timeout"
    echo = tmp_path / "cat.sh"
    echo.write_text("#!/bin/sh\ncat\n")
    echo.chmod(0o755)
    result = await subprocess_runner([str(echo)], {"PATH": "/usr/bin:/bin"}, b"hi", 5, 1000)
    assert (result.returncode, result.stdout) == (0, b"hi")


# --- preflight -----------------------------------------------------------------------


def _st(uid: int = 0, mode: int = 0o755, gid: int = 0, kind: int = stat.S_IFDIR) -> Any:
    return SimpleNamespace(st_uid=uid, st_gid=gid, st_mode=kind | mode)


class Fs:
    """A fake filesystem: path -> stat; anything unlisted is a root dir 0755."""

    def __init__(self, entries: dict[str, Any] | None = None) -> None:
        self.entries = entries or {}

    def lstat(self, path: str) -> Any:
        if path in self.entries:
            value = self.entries[path]
            if value is None:
                raise FileNotFoundError(path)
            return value
        return _st()


AGENT = SimpleNamespace(pw_name="foursy", pw_uid=1000, pw_gid=1000, pw_dir="/home/foursy")
CGROUP = "0::/system.slice/balam.service"
HELPER = "/usr/local/libexec/balam-agent"
LAUNCHER = "/usr/local/libexec/balam-agent-claude"


def _facts(
    fs: Fs, *, groups: dict[int, str] | None = None, own: str = "balam", port_floor: int = 1024
) -> SystemFacts:
    groups = groups or {1000: "foursy"}
    return SystemFacts(
        lstat=fs.lstat,
        getpwnam=lambda name: AGENT if name == "foursy" else (_ for _ in ()).throw(KeyError(name)),
        getpwuid=lambda uid: SimpleNamespace(pw_name=own),
        geteuid=lambda: 990,
        getgrouplist=lambda name, gid: list(groups),
        getgrgid=lambda gid: SimpleNamespace(gr_name=groups[gid]),
        realpath=lambda p: p,
        exists=lambda p: True,
        read_cgroup=lambda: CGROUP,
        unprivileged_port_start=lambda: port_floor,
    )


def _report(**overrides: Any) -> dict[str, Any]:
    report = {
        "user": "foursy",
        "uid": 1000,
        "profile": "main",
        "instance": "profile:main",
        "cli": "/home/foursy/.local/bin/claude",
        "cli_executable": True,
        "env_names": ["HOME", "PATH", "USER", "BALAM_INSTANCE"],
        "cgroup": CGROUP,
        "capabilities": {"CapPrm": "0" * 16, "CapEff": "0" * 16, "CapAmb": "0" * 16},
    }
    report.update(overrides)
    return report


def _config(make_config: Any, **overrides: Any) -> Any:
    fields: dict[str, Any] = {
        "balam_agent_user": "foursy",
        "balam_port": 930,
        "balam_config_path": "/etc/balam/main/config.yaml",
        "balam_db_path": "/var/lib/balam/main/balam.sqlite",
        "balam_env_files": "/etc/balam/main/balam.env",
    }
    return make_config(**{**fields, **overrides})


async def _preflight(
    make_config,
    fs: Fs,
    report: dict[str, Any] | None = None,
    *,
    config: dict[str, Any] | None = None,
    **facts_kw,
):
    host, _ = _host(ok(report or _report()))
    return await preflight(
        _config(make_config, **(config or {})),
        host,
        facts=_facts(fs, **facts_kw),
        code_dir="/opt/balam/main/apps/backend/src/balam",
        dist_dir="/opt/balam/main/apps/frontend/dist",
        path_env="/usr/local/bin:/usr/bin:/bin",
        forbidden_env={"TELEGRAM_BOT_TOKEN", "INBOX_INTEGRATION_SECRET"},
    )


def _files() -> dict[str, Any]:
    return {HELPER: _st(kind=stat.S_IFREG), LAUNCHER: _st(kind=stat.S_IFREG)}


async def test_preflight_passes(make_config) -> None:
    result = await _preflight(make_config, Fs(_files()))
    assert result.problems == [] and result.warnings == []


async def test_preflight_writable_code_directory(make_config) -> None:
    fs = Fs({**_files(), "/opt/balam/main/apps/backend/src/balam": _st(uid=1000)})
    result = await _preflight(make_config, fs)
    assert any("writable by the agent user" in p for p in result.problems)


async def test_preflight_group_writable_parent(make_config) -> None:
    fs = Fs({**_files(), "/opt/balam": _st(mode=0o775, gid=1000)})
    result = await _preflight(make_config, fs)
    assert any("/opt/balam is writable" in p for p in result.problems)


async def test_preflight_world_writable_path_dir(make_config) -> None:
    fs = Fs({**_files(), "/usr/local/bin": _st(mode=0o777)})
    result = await _preflight(make_config, fs)
    assert any("/usr/local/bin" in p for p in result.problems)


async def test_preflight_non_root_helper(make_config) -> None:
    fs = Fs({**_files(), HELPER: _st(uid=1000, kind=stat.S_IFREG)})
    result = await _preflight(make_config, fs)
    assert any(p.startswith("BALAM_AGENT_HELPER") for p in result.problems)


async def test_preflight_writable_launcher_dir(make_config) -> None:
    fs = Fs({**_files(), "/usr/local/libexec": _st(mode=0o775)})
    result = await _preflight(make_config, fs)
    assert any(p.startswith("BALAM_AGENT_LAUNCHER") for p in result.problems)


async def test_preflight_cgroup_mismatch(make_config) -> None:
    result = await _preflight(make_config, Fs(_files()), _report(cgroup="0::/user.slice"))
    assert any("escape MemoryMax" in p for p in result.problems)


async def test_preflight_selftest_user_mismatch(make_config) -> None:
    result = await _preflight(make_config, Fs(_files()), _report(user="root"))
    assert any("ran as 'root'" in p for p in result.problems)


async def test_preflight_selftest_leaked_env(make_config) -> None:
    report = _report(env_names=["HOME", "INBOX_INTEGRATION_SECRET"])
    result = await _preflight(make_config, Fs(_files()), report)
    assert any("INBOX_INTEGRATION_SECRET" in p for p in result.problems)


async def test_preflight_profile_mismatch(make_config) -> None:
    result = await _preflight(make_config, Fs(_files()), _report(profile="francis"))
    assert any("profile 'francis'" in p for p in result.problems)


async def test_preflight_balam_must_be_a_service_user(make_config) -> None:
    result = await _preflight(make_config, Fs(_files()), own="someone")
    assert any("not a balam or balam-<name> user" in p for p in result.problems)


async def test_preflight_same_user(make_config) -> None:
    result = await _preflight(make_config, Fs(_files()), own="foursy")
    assert any("already runs as" in p for p in result.problems)


async def test_preflight_docker_group_warns(make_config) -> None:
    result = await _preflight(
        make_config, Fs(_files()), groups={1000: "foursy", 999: "docker", 4: "adm"}
    )
    assert result.problems == []
    assert sorted(result.warnings) == [
        "privilege separation is not effective: agent user foursy is in group adm",
        "privilege separation is not effective: agent user foursy is in group docker",
    ]


async def test_preflight_refuses_a_port_the_agent_could_bind(make_config) -> None:
    # The agent user can bind an unprivileged loopback port while Balam is down,
    # and receive onehub's bearer secret, Mini App and /mcp traffic.
    result = await _preflight(make_config, Fs(_files()), config={"balam_port": 3000})
    assert any(p.startswith("BALAM_PORT 3000") for p in result.problems)


async def test_preflight_port_floor_comes_from_the_kernel(make_config) -> None:
    result = await _preflight(make_config, Fs(_files()), port_floor=900)
    assert any(p.startswith("BALAM_PORT 930") for p in result.problems)


@pytest.mark.parametrize("key", ["CapPrm", "CapEff", "CapAmb"])
async def test_preflight_refuses_an_agent_with_capabilities(make_config, key: str) -> None:
    # CAP_NET_BIND_SERVICE is Balam's, for its port; it must not reach the agent.
    caps = {"CapPrm": "0" * 16, "CapEff": "0" * 16, "CapAmb": "0" * 16}
    caps[key] = "0000000000000400"
    result = await _preflight(make_config, Fs(_files()), _report(capabilities=caps))
    assert any("capabilities" in p for p in result.problems)


async def test_preflight_refuses_a_selftest_without_capabilities(make_config) -> None:
    result = await _preflight(make_config, Fs(_files()), _report(capabilities=None))
    assert any("capabilities" in p for p in result.problems)


async def test_preflight_selftest_failure(make_config) -> None:
    host, _ = _host(RunResult(1, b"", b"sudo: a password is required"))
    result = await preflight(
        _config(make_config),
        host,
        facts=_facts(Fs(_files())),
        code_dir="/c",
        dist_dir="/d",
        path_env="",
    )
    assert any("selftest failed" in p for p in result.problems)
