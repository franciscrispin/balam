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
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from balam.agent_helper import resolve_fail_closed
from balam.browser_reaper import close_browser, find_agent_browsers, topic_tag
from balam.git_diff import diff_texts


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
