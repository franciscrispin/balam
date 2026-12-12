#!/usr/bin/python3 -I
"""The agent-side helper (ADR-0019), and the pieces Balam shares with it.

Installed as ``/usr/local/libexec/balam-agent``. This module imports only the
standard library — a test enforces it — because it runs under the system
``python3`` as the agent user, outside Balam's venv. Balam imports shared
pieces from here, never the other way round.
"""

from __future__ import annotations

import os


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
