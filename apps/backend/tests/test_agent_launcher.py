"""The split-mode launcher shim, deploy/privsep/balam-agent-claude (ADR-0019)."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

LAUNCHER = Path(__file__).resolve().parents[3] / "deploy" / "privsep" / "balam-agent-claude"


def _load() -> ModuleType:
    # No __pycache__ next to a file that is installed into /usr/local/libexec.
    sys.dont_write_bytecode, saved = True, sys.dont_write_bytecode
    try:
        return _exec()
    finally:
        sys.dont_write_bytecode = saved


def _exec() -> ModuleType:
    loader = importlib.machinery.SourceFileLoader("balam_agent_claude", str(LAUNCHER))
    spec = importlib.util.spec_from_loader("balam_agent_claude", loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


launcher = _load()

MCP = json.dumps({"mcpServers": {"notion": {"type": "http", "headers": {"A": "Bearer SECRET"}}}})


class _Calls:
    def __init__(self) -> None:
        self.events: list[Any] = []

    def execve(self, path: str, argv: list[str], env: dict[str, str]) -> None:
        self.events.append(("execve", path, argv, env))

    def setpgid(self, pid: int, pgid: int) -> None:
        self.events.append(("setpgid", pid, pgid))


def _run(argv: list[str], environ: dict[str, str]) -> tuple[int, _Calls]:
    calls = _Calls()
    status = launcher.main(
        ["/usr/local/libexec/balam-agent-claude", *argv],
        environ,
        execve=calls.execve,
        setpgid=calls.setpgid,
        stderr=io.StringIO(),
    )
    return status, calls


ENV = {"BALAM_AGENT_USER": "foursy", "BALAM_AGENT_HELPER": "/usr/local/libexec/balam-agent"}


def test_exact_sudo_argv() -> None:
    status, calls = _run(["--output-format", "stream-json", "--verbose"], dict(ENV))
    assert status == 0
    assert calls.events[0] == ("setpgid", 0, 0)
    _, path, argv, _ = calls.events[1]
    assert path == "/usr/bin/sudo"
    assert argv == [
        "/usr/bin/sudo",
        "-n",
        "-u",
        "foursy",
        "--",
        "/usr/local/libexec/balam-agent",
        "run-claude",
        "--output-format",
        "stream-json",
        "--verbose",
    ]


@pytest.mark.parametrize("inline", [False, True])
def test_mcp_config_moves_into_the_environment(inline: bool) -> None:
    args = [f"--mcp-config={MCP}"] if inline else ["--mcp-config", MCP]
    _, calls = _run(["-p", *args, "--model", "x"], dict(ENV))
    _, _, argv, env = calls.events[-1]
    assert env["BALAM_AGENT_MCP_CONFIG"] == MCP
    expected = ["--mcp-config=@balam-env"] if inline else ["--mcp-config", "@balam-env"]
    assert argv[7:] == ["-p", *expected, "--model", "x"]
    assert not any("SECRET" in arg for arg in argv)


def test_no_mcp_config_means_no_env_value() -> None:
    _, calls = _run(["-p"], {**ENV, "BALAM_AGENT_MCP_CONFIG": "stale"})
    assert "BALAM_AGENT_MCP_CONFIG" not in calls.events[-1][3]


def test_default_helper() -> None:
    _, calls = _run([], {"BALAM_AGENT_USER": "foursy"})
    assert calls.events[-1][2][5] == "/usr/local/libexec/balam-agent"


@pytest.mark.parametrize(
    "environ",
    [{}, {"BALAM_AGENT_USER": "Root"}, {"BALAM_AGENT_USER": "a b"}, {"BALAM_AGENT_USER": "-x"}],
)
def test_bad_user_exits_64(environ: dict[str, str]) -> None:
    status, calls = _run(["-p"], environ)
    assert status == 64
    assert calls.events == []


def test_relative_helper_exits_64() -> None:
    status, calls = _run(["-p"], {"BALAM_AGENT_USER": "foursy", "BALAM_AGENT_HELPER": "x"})
    assert status == 64 and calls.events == []


def test_setpgid_comes_before_execve() -> None:
    _, calls = _run(["-p"], dict(ENV))
    assert [e[0] for e in calls.events] == ["setpgid", "execve"]


def test_launcher_is_stdlib_only() -> None:
    import ast

    tree = ast.parse(LAUNCHER.read_text())
    modules = {
        alias.name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    } | {
        (node.module or "").split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
    }
    assert modules - sys.stdlib_module_names == set()
    assert LAUNCHER.read_text().startswith("#!/usr/bin/python3 -I\n")
