"""Balam backend entry point (ADR-0011).

Boot sequence:
  1. Validate configuration — fail fast on a bad trust boundary (ADR-0008).
  2. Ask Telegram about the two setups that fail silently — group privacy mode
     still on, a target chat the bot cannot see — and log a warning for each
     (:mod:`balam.startup_checks`). Done in PTB's ``post_init`` hook.
  3. Wait for the OpenCode server — we are its client (ADR-0001). Also in
     ``post_init``, before polling starts.
  4. Open the SQLite topic→session map (ADR-0009).
  5. Start the FastAPI Mini App server (ADR-0003) as an asyncio task alongside
     the bot, bound to 127.0.0.1 (ADR-0007). Done in ``post_init``.
  6. Re-arm the ``/schedule`` timers and run anything missed while Balam was
     down (ADR-0016) — last in ``post_init``, so a caught-up run finds a ready
     backend and a listening tool server.
  7. Start the bot via long polling (ADR-0007: no public URL).
  8. Stop the Mini App server, close OpenCode + SQLite on shutdown
     (``post_shutdown``).

The same FastAPI server also bridges the noVNC WebSocket for the live-Chrome
view (ADR-0006, :mod:`balam.vnc`).
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys

import uvicorn
from telegram.ext import Application, CallbackContext

from balam import schedules
from balam.agent.backend import AgentBackend
from balam.agent.claude_sdk_backend import ClaudeSdkBackend, SplitLaunch
from balam.agent.opencode_backend import OpenCodeBackend
from balam.agent_host import AgentHost, HelperHost, LocalHost, preflight
from balam.agent_tools import AgentTool, ToolScopes, create_send_file_tool
from balam.bot import build_application, register_commands
from balam.browser_reaper import BrowserReaper
from balam.config import (
    ConfigError,
    agent_forbidden_env,
    load_config,
    passthrough_problems,
    scrub_agent_env,
)
from balam.content_store import ContentStore
from balam.contexts import ContextsConfigError, load_contexts
from balam.general_router import GeneralRouter
from balam.integrations import DRAIN_ON_STOP_S, Integrations, tapper_problems
from balam.opencode import OpenCode
from balam.router import Router
from balam.server import create_app
from balam.startup_checks import check_telegram_setup
from balam.store import SessionStore
from balam.topic_tools import create_topic_tools

logger = logging.getLogger("balam")


class BootFailure(Exception):
    """A boot check in ``post_init`` failed; the process must exit 1.

    Never raise ``SystemExit`` from ``post_init``: PTB's ``run_polling`` catches
    it (that is how it stops on a signal) and returns normally, so the process
    would exit 0 and ``Restart=on-failure`` would not restart it.
    """


def run_bot(app: Application) -> None:
    """Run the bot until it stops; a :class:`BootFailure` exits 1."""
    # run_polling blocks, manages the event loop, and runs post_init/post_shutdown
    # plus graceful shutdown on SIGINT/SIGTERM. We need both ``message`` (the
    # round-trip) and ``callback_query`` (taps on the tool-approval inline
    # keyboard, ADR-0012) delivered — Telegram omits any update type not listed.
    try:
        app.run_polling(allowed_updates=["message", "callback_query"])
    except BootFailure as exc:
        # run_polling has shut down (post_shutdown included) before re-raising.
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from exc


#: How often the browser reaper looks for idle agent browsers.
BROWSER_SWEEP_INTERVAL_S = 120


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s %(message)s",
    )
    # httpx logs every request URL at INFO, and Telegram's URLs carry the bot
    # token, so INFO would write the token into the journal on every poll.
    logging.getLogger("httpx").setLevel(logging.WARNING)

    try:
        config = load_config()
    except ConfigError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from exc

    try:
        contexts = load_contexts(config.config_path)
    except ContextsConfigError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from exc
    if problems := passthrough_problems(config, contexts.secret_env):
        print("Invalid configuration:\n" + "\n".join(f"  - {p}" for p in problems), file=sys.stderr)
        raise SystemExit(1)
    # Both files are read; keep Balam's settings and every other .env value (the
    # bot token and integration secrets above all) out of the environment every
    # child process — the agent included — inherits (ADR-0019 Part 0).
    removed = scrub_agent_env(config, contexts.referenced_env)
    logger.info("removed from the agent's environment: %s", ", ".join(sorted(removed)) or "none")
    # Integrations (ADR-0018) need both files: a tapper must be on the allowlist.
    if problems := tapper_problems(contexts.integrations, config.allowed_user_ids):
        print(
            "Invalid integrations config:\n" + "\n".join(f"  - {p}" for p in problems),
            file=sys.stderr,
        )
        raise SystemExit(1)

    store = SessionStore(config.db_path)
    # Names this instance in the env of every process its turns start, so the
    # browser reaper never closes another Balam instance's browsers. The DB file
    # is the one thing two instances on a host can't share.
    instance_id: str | None = os.path.abspath(config.db_path)
    # Everything Balam does on the agent's side of the machine (ADR-0019). In
    # split mode that is the root-owned helper, run as the agent user via sudo;
    # the helper tags turns by profile, so Balam sends no instance id.
    host: AgentHost
    split: SplitLaunch | None = None
    if config.balam_agent_user is not None:
        host = HelperHost(config.balam_agent_user, config.balam_agent_helper)
        split = SplitLaunch(
            config.balam_agent_user, config.balam_agent_helper, config.balam_agent_launcher
        )
        instance_id = None
        # One sudo call per turn instead of two: the SDK otherwise runs `<cli> -v`.
        os.environ["CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK"] = "1"
        logger.info("privilege separation: agents run as %s", config.balam_agent_user)
    else:
        host = LocalHost(instance_id)
    # The viewer snapshots + per-topic tool scopes feed both the bot (buttons,
    # send_file delivery) and the FastAPI server (the /api + /mcp routes).
    content_store = ContentStore()
    tool_scopes = ToolScopes()

    # Select the agent backend (ADR-0013). OpenCode is a long-lived server we
    # configure per session (router eagerly creates sessions + registers MCP);
    # the Claude Agent SDK mints sessions lazily per turn and serves send_file
    # as an in-process tool, so the router maps rows only and the OpenCode client
    # is absent.
    backend: AgentBackend
    opencode: OpenCode | None
    if config.agent_backend == "claude_sdk":
        opencode = None
        sdk_backend = ClaudeSdkBackend(
            api_key=config.anthropic_api_key,
            cli_path=config.claude_sdk_cli_path,
            instance_id=instance_id,
            host=host,
            split=split,
        )
        backend = sdk_backend
        router = Router(store, None, contexts)
    else:
        opencode = OpenCode(
            base_url=config.opencode_base_url,
            username=config.opencode_server_username,
            password=config.opencode_server_password,
        )
        backend = OpenCodeBackend(opencode)
        router = Router(
            store,
            opencode,
            contexts,
            tool_scopes=tool_scopes,
            # OpenCode dials Balam's own Mini App server for agent tools (ADR-0007:
            # both live on this VM, loopback only).
            mcp_base_url=f"http://127.0.0.1:{config.balam_port}",
            qualify_chat=config.allowed_telegram_chat_id is None,
        )

    # The Mini App server runs in the bot's event loop (one asyncio task), so the
    # bot, OpenCode SSE, and HTTP share a process (ADR-0007). Created in
    # post_init (inside the loop), torn down in post_shutdown.
    server: uvicorn.Server | None = None

    async def _post_init(application: Application) -> None:
        nonlocal server
        if isinstance(host, HelperHost):
            # A half-working split is worse than not starting (ADR-0019).
            result = await preflight(config, host, forbidden_env=agent_forbidden_env(config))
            for warning in result.warnings:
                logger.warning(warning)
            if result.problems:
                raise BootFailure(
                    "Privilege separation preflight failed:\n"
                    + "\n".join(f"  - {p}" for p in result.problems)
                )
            logger.info("privilege separation preflight passed")
        # Publish slash commands so /context is discoverable and routed to the
        # bot in the workspace group (clients dispatch group commands by the
        # registered list, not just by delivery).
        await register_commands(application.bot, config.allowed_telegram_chat_id)
        logger.info("registered bot commands (chat scope %s)", config.allowed_telegram_chat_id)
        # Privacy mode left on, or a chat id that is no longer the group's, makes
        # a bot that answers /status and ignores every plain message — with
        # nothing from Telegram to say so. One WARNING each, here, instead.
        for problem in await check_telegram_setup(application.bot, config):
            logger.warning(problem)
        logger.info("waiting for the %s backend ...", config.agent_backend)
        await backend.wait_for_ready()
        logger.info("%s backend is ready.", config.agent_backend)

        # Balam's own agent tools for one topic: send_file plus the topic tools
        # (open/list/delete, balam.topic_tools). Built now that the bot (and its
        # username) exists. The SDK serves them in-process; OpenCode reaches the
        # same list through the /mcp route.
        bot_username = application.bot.username

        def _agent_tools(chat_id: int, thread_id: int | None) -> list[AgentTool]:
            return [
                create_send_file_tool(
                    application.bot,
                    chat_id,
                    thread_id,
                    config=config,
                    bot_username=bot_username,
                    content_store=content_store,
                    host=host,
                ),
                *create_topic_tools(application, chat_id, thread_id),
            ]

        if isinstance(backend, ClaudeSdkBackend):
            backend.set_tools_factory(_agent_tools)

        # The bot is initialized by post_init time, so its username is available
        # for t.me Mini App links; bot_data carries the store to the streamer's
        # plan-view button.
        application.bot_data["content_store"] = content_store
        # Local services posting buttons through Balam (ADR-0018). Their messages
        # go to the workspace supergroup, or the owner's DM when there is none.
        integrations = None
        if contexts.integrations:
            integrations = Integrations(
                contexts.integrations,
                store,
                application.bot,
                config.allowed_telegram_chat_id or config.allowed_telegram_user_id,
                forum=config.allowed_telegram_chat_id is not None,
            )
            application.bot_data["integrations"] = integrations
            logger.info("integrations: %s", ", ".join(sorted(contexts.integrations)))
        api = create_app(
            config,
            router,
            content_store=content_store,
            tool_scopes=tool_scopes,
            agent_tools=_agent_tools,
            bot=application.bot,
            bot_username=application.bot.username,
            integrations=integrations,
            host=host,
        )
        server = uvicorn.Server(
            uvicorn.Config(api, host="127.0.0.1", port=config.balam_port, log_level="info")
        )
        # serve() runs until server.should_exit; keep the task so post_shutdown
        # can stop it (and the loop's weak task ref can't GC it mid-flight).
        application.bot_data["uvicorn_task"] = asyncio.create_task(server.serve())
        logger.info("Mini App server listening on http://127.0.0.1:%s", config.balam_port)

        # Scheduled prompts (ADR-0016). The JobQueue is in memory, so every
        # schedule is re-registered on each boot, and anything that came due
        # while Balam was down is caught up here — both last, so a caught-up run
        # starts with the backend ready and the tool server listening.
        await _start_schedules(application)
        _start_browser_reaper(application)

    def _start_browser_reaper(application: Application) -> None:
        """Close agent browsers left open in idle topics (browser_reaper.py).

        Only the SDK backend tags its turns' processes, so on OpenCode there is
        nothing this could identify safely."""
        if not isinstance(backend, ClaudeSdkBackend) or config.browser_idle_minutes <= 0:
            return
        job_queue = application.job_queue
        if job_queue is None:
            logger.warning("job queue unavailable — idle agent browsers will not be closed")
            return
        reaper = BrowserReaper(
            application.bot_data["turns"],
            instance_id or "",
            idle_s=config.browser_idle_minutes * 60,
            host=host,
        )

        async def _sweep(_context: CallbackContext) -> None:
            try:
                await reaper.sweep()
            except Exception:
                logger.exception("browser reaper sweep failed")

        job_queue.run_repeating(
            _sweep, interval=BROWSER_SWEEP_INTERVAL_S, first=BROWSER_SWEEP_INTERVAL_S
        )
        logger.info(
            "closing agent browsers idle for %s min (checked every %ss)",
            config.browser_idle_minutes,
            BROWSER_SWEEP_INTERVAL_S,
        )

    async def _start_schedules(application: Application) -> None:
        """Re-arm the ``/schedule`` timers and run whatever was missed."""
        job_queue = application.job_queue
        if job_queue is None:
            # A silent None here would mean every schedule quietly never fires,
            # which is the one failure mode a scheduled feature cannot have.
            logger.error(
                "job queue unavailable — /schedule timers will NOT fire. "
                "Install python-telegram-bot[job-queue] (APScheduler) and restart."
            )
            return
        registered = schedules.register_all(job_queue, store, config.timezone)
        logger.info(
            "registered %s scheduled task(s) (timezone %s)", registered, config.balam_timezone
        )
        # The scheduled path is written against the CallbackContext a job callback
        # receives; post_init holds only the Application, so build the real thing
        # around it rather than a stand-in.
        caught_up = await schedules.catch_up(CallbackContext(application))
        if caught_up:
            logger.info("caught up %s missed schedule(s)", caught_up)

    async def _post_stop(application: Application) -> None:
        # Updates have stopped but the bot can still talk to Telegram: let taps
        # already with their service finish, so their messages get an outcome
        # rather than staying on "Working..." (ADR-0018).
        integrations = application.bot_data.get("integrations")
        if integrations is not None:
            await integrations.drain(timeout_s=DRAIN_ON_STOP_S)

    async def _post_shutdown(application: Application) -> None:
        try:
            if server is not None:
                server.should_exit = True
                task = application.bot_data.get("uvicorn_task")
                if task is not None:
                    await task
        finally:
            # Always release process resources, even if the server task raised
            # (e.g. a bind failure surfacing here) — its exception must not skip
            # backend/SQLite teardown.
            await backend.aclose()
            store.close()

    app = build_application(
        config,
        backend,
        router,
        store=store,
        post_init=_post_init,
        post_stop=_post_stop,
        post_shutdown=_post_shutdown,
    )
    app.bot_data["agent_host"] = host
    # Pick the context for General messages with a quick model call (route_general,
    # balam.general_router). It needs the SDK's one-shot completion.
    if contexts.route_general:
        if isinstance(backend, ClaudeSdkBackend):
            route_dir = contexts.contexts[contexts.default_context].directory
            sdk = backend

            async def _complete(system: str, prompt: str) -> str:
                return await sdk.complete(system, prompt, directory=route_dir)

            app.bot_data["general_router"] = GeneralRouter(contexts, _complete)
            logger.info("General routing is on")
        else:
            logger.warning("route_general needs AGENT_BACKEND=claude_sdk; ignoring it")

    logger.info(
        "starting bot (users %s, chat %s, contexts %s, default %s) ...",
        ", ".join(str(uid) for uid in config.allowed_user_ids),
        config.allowed_telegram_chat_id or "any",
        sorted(contexts.contexts),
        contexts.default_context,
    )
    run_bot(app)


if __name__ == "__main__":
    main()
