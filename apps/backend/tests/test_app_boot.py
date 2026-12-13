"""How a failed boot check in ``post_init`` reaches the exit status.

PTB's ``run_polling`` catches ``SystemExit`` (it is how it stops on a signal)
and returns normally, so a ``SystemExit`` raised in ``post_init`` would exit 0
and ``Restart=on-failure`` would never restart the unit.
"""

from __future__ import annotations

import asyncio

import pytest
from telegram.ext import Application, ApplicationBuilder

from balam.app import BootFailure, run_bot


class _OfflineApplication(Application):
    """No network: initialize/shutdown would call getMe and close HTTP sessions.
    (PTB's Application has read-only attributes, so subclass instead of patching.)"""

    async def initialize(self) -> None:
        return None

    async def shutdown(self) -> None:
        return None


def _application(post_init) -> Application:
    return (
        ApplicationBuilder()
        .token("123:test")
        .application_class(_OfflineApplication)
        .post_init(post_init)
        .build()
    )


@pytest.fixture
def fresh_loop():
    # run_polling drives (and closes) the current event loop itself.
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    yield
    asyncio.set_event_loop(None)


def test_ptb_swallows_system_exit_from_post_init(fresh_loop) -> None:
    """Why post_init must not raise SystemExit: run_polling returns normally."""

    async def post_init(_app: Application) -> None:
        raise SystemExit(1)

    _application(post_init).run_polling()  # no exception: the process would exit 0


def test_boot_failure_in_post_init_exits_1(fresh_loop, capsys) -> None:
    shut_down: list[bool] = []

    async def post_init(_app: Application) -> None:
        raise BootFailure("Privilege separation preflight failed:\n  - x")

    async def post_shutdown(_app: Application) -> None:
        shut_down.append(True)

    app = _application(post_init)
    app.post_shutdown = post_shutdown
    with pytest.raises(SystemExit) as exc:
        run_bot(app)
    assert exc.value.code == 1
    assert shut_down == [True]  # the backend and the store are still released
    assert "preflight failed" in capsys.readouterr().err
