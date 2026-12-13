"""Every ADR-0019 touchpoint, driven through a fake out-of-process host.

With such a host Balam must never open, stat, resolve or signal an agent-side
path or process itself, so each test also makes those calls blow up.
"""

from __future__ import annotations

import builtins
import contextlib
import os
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

from balam.agent_host import DiffTexts, HostError, LocalHost
from balam.agent_tools import create_send_file_tool
from balam.approvals import Verdict, boundary_resolver, decide
from balam.attachments import PromptFile, store_attachments, to_data_url
from balam.browser_reaper import BrowserReaper
from balam.config import Config
from balam.content_store import ContentStore
from balam.git_diff import NotAGitRepo, get_hunks, parse_diff
from balam.turns import TurnRegistry


class FakeHost:
    """An out-of-process host that records every call."""

    in_process = False

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.files: dict[str, bytes] = {}
        self.read_error: HostError | None = None
        self.put_result: list[str | None] | None = None
        self.put_error: Exception | None = None
        self.diff: DiffTexts | HostError = DiffTexts("", "", "")
        self.resolved: dict[str, str | None] = {}
        self.resolve_error: Exception | None = None
        self.browsers: list[str] = []

    async def read_file(self, path: str) -> bytes:
        self.calls.append(("read_file", path))
        if self.read_error is not None:
            raise self.read_error
        if path not in self.files:
            raise HostError("not_found")
        return self.files[path]

    async def put_attachments(
        self, workspace: str, files: list[tuple[str, bytes]]
    ) -> list[str | None]:
        self.calls.append(("put_attachments", (workspace, files)))
        if self.put_error is not None:
            raise self.put_error
        if self.put_result is not None:
            return self.put_result
        return [f"{workspace}/.balam/attachments/b/{name}" for name, _ in files]

    async def git_diff(self, directory: str) -> DiffTexts:
        self.calls.append(("git_diff", directory))
        if isinstance(self.diff, HostError):
            raise self.diff
        return self.diff

    async def resolve_paths(self, paths: Iterable[str]) -> dict[str, str | None]:
        paths = list(paths)
        self.calls.append(("resolve_paths", paths))
        if self.resolve_error is not None:
            raise self.resolve_error
        return {p: self.resolved.get(p, p) for p in paths}

    async def list_browsers(self) -> list[str]:
        self.calls.append(("list_browsers", None))
        return list(self.browsers)

    async def reap_browsers(self, tags: Iterable[str]) -> list[str]:
        tags = list(tags)
        self.calls.append(("reap_browsers", tags))
        return tags

    async def kill_turn(self, token: str) -> int:
        self.calls.append(("kill_turn", token))
        return 1


#: The agent-side paths these tests use; Balam must not touch any of them.
_AGENT_SIDE = ("/ws", "/etc/balam")


@contextlib.contextmanager
def _forbidden() -> Iterator[None]:
    """Make Balam's own open/stat on an agent-side path, and any kill, raise."""

    def guard(original: Callable[..., Any]) -> Callable[..., Any]:
        def check(*args: Any, **kwargs: Any) -> Any:
            target = os.fspath(args[0]) if args and isinstance(args[0], (str, Path)) else ""
            if isinstance(target, str) and target.startswith(_AGENT_SIDE):
                raise AssertionError(f"Balam touched agent-side {target} itself")
            return original(*args, **kwargs)

        return check

    def no_kill(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("Balam signalled a process itself")

    with contextlib.ExitStack() as stack:
        for target, name in [
            (builtins, "open"),
            (os, "open"),
            (os, "stat"),
            (os, "lstat"),
            (os.path, "isfile"),
            (os.path, "getsize"),
            (os.path, "realpath"),
        ]:
            stack.enter_context(mock.patch.object(target, name, guard(getattr(target, name))))
        stack.enter_context(mock.patch.object(os, "kill", no_kill))
        yield


@pytest.fixture
def no_local_fs() -> Callable[[], contextlib.AbstractContextManager[None]]:
    return _forbidden


class FakeBot:
    def __init__(self) -> None:
        self.photos: list[dict[str, Any]] = []
        self.documents: list[dict[str, Any]] = []

    async def send_photo(self, **kwargs: Any) -> None:
        kwargs["photo"] = kwargs["photo"].read()
        self.photos.append(kwargs)

    async def send_document(self, **kwargs: Any) -> None:
        kwargs["document"] = kwargs["document"].read()
        self.documents.append(kwargs)


def _send_file(make_config: Callable[..., Config], bot: FakeBot, host: Any, store=None):
    return create_send_file_tool(
        bot,
        100,
        7,
        config=make_config(
            balam_public_url="https://balam.example.com", balam_miniapp_shortname="app"
        ),
        bot_username="balam_bot",
        content_store=store or ContentStore(),
        host=host,
    )


# --- send_file -----------------------------------------------------------------


async def test_send_file_reads_through_the_host(make_config, no_local_fs) -> None:
    host = FakeHost()
    host.files["/ws/report.pdf"] = b"%PDF-1.4"
    bot = FakeBot()
    tool = _send_file(make_config, bot, host)
    with no_local_fs():
        result = await tool.handler({"file_path": "/ws/report.pdf"})

    assert result["content"][0]["text"] == "File sent successfully: report.pdf"
    assert bot.documents[0]["document"] == b"%PDF-1.4"
    assert bot.documents[0]["filename"] == "report.pdf"
    assert host.calls == [("read_file", "/ws/report.pdf")]


async def test_send_file_markdown_preview_uses_the_same_bytes(make_config, no_local_fs) -> None:
    host = FakeHost()
    host.files["/ws/notes.md"] = b"# Title\r\nbody\n"
    store = ContentStore()
    bot = FakeBot()
    tool = _send_file(make_config, bot, host, store)
    with no_local_fs():
        await tool.handler({"file_path": "/ws/notes.md"})

    markup = bot.documents[0]["reply_markup"]
    assert markup is not None
    content_id = markup.inline_keyboard[0][0].url.rsplit("c_", 1)[-1]
    entry = store.get(content_id)
    assert entry is not None and entry.content == "# Title\nbody\n"


async def test_send_file_photo_from_memory(make_config, no_local_fs) -> None:
    host = FakeHost()
    host.files["/ws/shot.png"] = b"\x89PNG"
    bot = FakeBot()
    tool = _send_file(make_config, bot, host)
    with no_local_fs():
        await tool.handler({"file_path": "/ws/shot.png"})

    assert bot.photos[0]["photo"] == b"\x89PNG"


@pytest.mark.parametrize(
    ("code", "text"),
    [
        ("not_found", "Error: File not found: /etc/balam/main/balam.env"),
        ("not_regular", "Error: File not found: /etc/balam/main/balam.env"),
        ("empty", "Error: File is empty."),
        ("too_large", "Error: File too large (over 50 MB). Telegram limit is 50 MB."),
        ("permission", "Error: File not readable by the agent user: /etc/balam/main/balam.env"),
    ],
)
async def test_send_file_maps_helper_errors(make_config, no_local_fs, code, text) -> None:
    host = FakeHost()
    host.read_error = HostError(code)
    bot = FakeBot()
    tool = _send_file(make_config, bot, host)
    with no_local_fs():
        result = await tool.handler({"file_path": "/etc/balam/main/balam.env"})

    assert result["isError"] is True
    assert result["content"][0]["text"] == text
    assert not bot.documents and not bot.photos


# --- attachments -----------------------------------------------------------------


def _file(name: str, data: bytes = b"x", error: str | None = None) -> PromptFile:
    return PromptFile(
        mime="text/plain", filename=name, url=to_data_url(data, "text/plain"), error=error
    )


async def test_attachments_go_through_the_host(no_local_fs) -> None:
    host = FakeHost()
    files = [_file("a.txt", b"A"), _file("../a.txt", b"B"), _file("gone", error="too big")]
    with no_local_fs():
        saved, failed = await store_attachments(files, "/ws", host)

    assert failed is False
    (_, (workspace, batch)) = host.calls[0]
    assert workspace == "/ws"
    assert batch[0] == ("a.txt", b"A")
    assert batch[1][0].startswith("a_") and batch[1][1] == b"B"  # collision renamed
    assert len(batch) == 2  # the failed download is not sent
    assert saved[0].path == "/ws/.balam/attachments/b/a.txt"
    assert saved[2].path is None and saved[2].error == "too big"


async def test_attachments_helper_failure_passes_files_through(no_local_fs) -> None:
    host = FakeHost()
    host.put_error = HostError("timeout")
    files = [_file("a.txt")]
    with no_local_fs():
        saved, failed = await store_attachments(files, "/ws", host)

    assert failed is True
    assert saved == files


async def test_attachments_partial_failure_is_reported(no_local_fs) -> None:
    host = FakeHost()
    host.put_result = ["/ws/.balam/attachments/b/a.txt", None]
    with no_local_fs():
        saved, failed = await store_attachments([_file("a.txt"), _file("b.txt")], "/ws", host)

    assert failed is True
    assert saved[0].path is not None and saved[1].path is None


async def test_attachments_in_process_never_report_failure(tmp_path: Path) -> None:
    saved, failed = await store_attachments([_file("a.txt")], str(tmp_path), LocalHost())
    assert failed is False
    assert saved[0].path is not None and Path(saved[0].path).read_bytes() == b"x"


# --- /diff -----------------------------------------------------------------------

_DIFF = "diff --git a/f.py b/f.py\n--- a/f.py\n+++ b/f.py\n@@ -1 +1 @@\n-a\n+b\n"


async def test_get_hunks_through_the_host(no_local_fs) -> None:
    host = FakeHost()
    host.diff = DiffTexts(staged=_DIFF, unstaged="", untracked=_DIFF.replace("f.py", "g.py"))
    with no_local_fs():
        hunks = await get_hunks("/ws", host)

    assert [h.file_path for h in hunks] == ["f.py", "g.py"]
    assert hunks == parse_diff(_DIFF) + parse_diff(_DIFF.replace("f.py", "g.py"))


async def test_get_hunks_not_a_repo_through_the_host() -> None:
    host = FakeHost()
    host.diff = HostError("not_a_repo")
    with pytest.raises(NotAGitRepo):
        await get_hunks("/ws", host)


async def test_local_host_git_diff_matches_get_hunks(git_repo: Path) -> None:
    (git_repo / "hello.py").write_text("def hello():\n    return 2\n")
    (git_repo / "new.txt").write_text("new\n")
    texts = await LocalHost().git_diff(str(git_repo))
    assert parse_diff(texts.staged) + parse_diff(texts.unstaged) + parse_diff(
        texts.untracked
    ) == await get_hunks(str(git_repo))


# --- approval boundary -----------------------------------------------------------


async def test_boundary_resolves_through_the_host_and_caches_dirs(no_local_fs) -> None:
    host = FakeHost()
    host.resolved = {"/ws/link/x": "/etc/x"}
    cache: dict[str, str | None] = {}
    with no_local_fs():
        resolve = await boundary_resolver(host, ["/ws/a.py"], ["/ws"], cache)
        assert (
            decide(
                "read", ["/ws/a.py"], allowed_dirs=["/ws"], accept_all_edits=False, resolve=resolve
            )
            is Verdict.ALLOW
        )
        resolve = await boundary_resolver(host, ["/ws/link/x"], ["/ws"], cache)
        assert (
            decide(
                "read",
                ["/ws/link/x"],
                allowed_dirs=["/ws"],
                accept_all_edits=False,
                resolve=resolve,
            )
            is Verdict.ASK
        )

    assert host.calls == [("resolve_paths", ["/ws/a.py", "/ws"]), ("resolve_paths", ["/ws/link/x"])]
    assert cache == {"/ws": "/ws"}


@pytest.mark.parametrize("unattended", [False, True])
async def test_boundary_host_error_asks_or_denies(no_local_fs, unattended: bool) -> None:
    host = FakeHost()
    host.resolve_error = HostError("timeout")
    with no_local_fs():
        resolve = await boundary_resolver(host, ["/ws/a.py"], ["/ws"], {})
        verdict = decide(
            "read",
            ["/ws/a.py"],
            allowed_dirs=["/ws"],
            accept_all_edits=False,
            unattended=unattended,
            resolve=resolve,
        )

    assert verdict is (Verdict.DENY if unattended else Verdict.ASK)


async def test_boundary_in_process_resolves_locally() -> None:
    from balam.agent_helper import resolve_fail_closed

    assert await boundary_resolver(None, [], [], {}) is resolve_fail_closed
    assert await boundary_resolver(LocalHost(), [], [], {}) is resolve_fail_closed


# --- browser reaper --------------------------------------------------------------


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


async def test_reaper_decides_and_the_host_signals(no_local_fs) -> None:
    import asyncio

    clock = _Clock()
    turns = TurnRegistry(clock=clock)
    host = FakeHost()
    host.browsers = ["-1:1", "-1:2", "garbage"]
    reaper = BrowserReaper(turns, "profile:main", idle_s=60, clock=clock, host=host)
    running = asyncio.create_task(asyncio.sleep(3600))
    turns.register(-1, 1, running, "ses", "/ws")
    clock.now = 120
    try:
        with no_local_fs():
            assert await reaper.sweep() == 1
    finally:
        running.cancel()

    assert host.calls == [("list_browsers", None), ("reap_browsers", ["-1:2"])]
