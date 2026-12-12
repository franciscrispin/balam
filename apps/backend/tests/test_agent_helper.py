"""The agent-side helper (ADR-0019): ``balam.agent_helper``."""

from __future__ import annotations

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
