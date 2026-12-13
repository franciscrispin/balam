# CLAUDE.md

Guidance for Claude Code when working in this repository.

## What Balam is

A Telegram bot fronting a coding agent — [OpenCode](https://opencode.ai) or the
Claude Agent SDK, selected by `AGENT_BACKEND` — plus a Telegram Mini App for
richer views (git diffs, markdown, a live view of the agent's Chrome). Runs
locally on an Ubuntu VM for **one** user.

**Read `docs/architecture-decisions.md` first** — the ADRs are the authoritative
design and the reasons behind the choices summarized here. Load-bearing:
**ADR-0011, the backend is Python** (FastAPI + python-telegram-bot, OpenCode over
HTTP); the frontend stays TypeScript (ADR-0003). The agent runtime is
**pluggable** (ADR-0014): `AGENT_BACKEND` selects OpenCode (default) or the
in-process **Claude Agent SDK**; both implement `AgentBackend` and emit the
normalized `balam.agent.events` vocabulary, so the streamer/router/permissions
stay backend-agnostic. SDK mode runs Claude models (a context `model` is then a
bare Claude id) and **holds a turn open while background work it started is still
running** (ADR-0015) — closing stdin would kill that work, and staying connected
is also what lets the CLI deliver the finished task's report into the topic. A
held turn stays answerable and the wait is bounded by how many topics may hold at
once rather than by a clock (ADR-0017); `/tasks` shows what is running.

> Status: core features built — the bot↔agent round-trip over forum topics,
> workspace contexts + `/context`, the Mini App (diff viewer, markdown
> viewer, live noVNC browser view via `/browser`), and scheduled prompts
> (`/schedule`, ADR-0016). Plan mode (`/plan`) was removed — the CLI's native
> natural-language planning covers it.

## Repo layout — two toolchains

**Polyglot** repo with no shared toolchain; the contract between halves is the
backend's FastAPI OpenAPI schema, from which frontend types are generated.

- `apps/backend` — **Python**, managed by **uv**. The core of the system.
- `apps/frontend` + `packages/shared` — **TypeScript**, in a **Bun workspace**.

## Commands

### Backend (Python / uv) — run from `apps/backend` or with `uv --directory apps/backend`

| Command                                       | What it does                  |
| --------------------------------------------- | ----------------------------- |
| `uv sync`                                     | Create the venv, install deps |
| `uv run balam`                                | Run the bot (long polling)    |
| `uv run pytest`                               | Run all backend tests         |
| `uv run pytest -k <name>`                     | Run tests matching a name     |
| `uv run ruff check . && uv run ruff format .` | Lint + format                 |

### Frontend + shared (TypeScript / Bun) — run from the repo root

| Command             | What it does                             |
| ------------------- | ---------------------------------------- |
| `bun install`       | Install frontend + shared deps           |
| `bun run dev`       | Run the Mini App (Vite) in watch mode    |
| `bun run build`     | Build the Mini App                       |
| `bun run typecheck` | Type-check `packages/*` + the frontend   |
| `bun run lint`      | Biome lint/format (`lint:fix` autofixes) |
| `bun run test`      | Frontend tests (`bun test`)              |
| `bun run gen:api`   | Regenerate `packages/shared/src/api.ts`  |

**CI** (`.github/workflows/ci.yml`) runs on every push to `main` and every PR:
backend (`ruff check`, `ruff format --check`, `pytest`), frontend (`typecheck`,
`lint`, `test`), and an **API drift check** — it regenerates `api.ts` and fails
if the committed file differs. Change a `server.py` route and you must run
`bun run gen:api` and commit the result.

Tooling gotchas:

- **Backend:** Python 3.12+, ruff (line width 100), pytest-asyncio with
  `asyncio_mode = auto` (so `async def test_*` just works). The OpenCode client
  is hand-written over `httpx` (ADR-0002/0011) — no TypeScript SDK in the
  backend. GFM→Telegram-MarkdownV2 uses `mistune`.
- **Tests are isolated from the environment on purpose.** `Config` is a
  pydantic-settings model, so it reads real environment variables *ahead of*
  `.env` — and Balam runs under systemd with its whole deployment environment
  exported. An autouse fixture in `conftest.py` strips any variable matching a
  `Config` field and neutralizes `.env`. Do not remove it: without it five tests
  fail only on the deployment machine, and pass everywhere else.
- **Frontend:** Biome (2-space, width 100, double quotes); TypeScript `strict`
  with `verbatimModuleSyntax`, so type-only imports **must** use `import type`.
- Frontend dev server is pinned to port **5180** (`strictPort`); 5173 is taken
  by another local project.

## Architecture

Three layers (ADR-0003) — keep agent logic out of the UI and UI logic out of the
agent:

```
Mini App frontend (apps/frontend, React+Vite, TS) — diff/markdown viewers, live Chrome iframe
        │ HTTP / WebSocket
Balam backend (apps/backend, Python: FastAPI + python-telegram-bot) — bot, serves Mini App, runs git, proxies noVNC, drives the agent
        │
        ├─ AGENT_BACKEND=opencode    → HTTP + SSE (httpx, raw OpenCode API) to a
        │                              separate OpenCode server, NOT in this repo
        └─ AGENT_BACKEND=claude_sdk  → the Claude Agent SDK, in-process
                                       (the agent: model + local tools/files + browser-use skill)
```

Backend modules (`apps/backend/src/balam/`) — `docs/codebase-guide.md` has the
full map; the load-bearing ones:

- **Entry / config:** `app.py` (boot), `config.py` (env validation), `contexts.py`
  (`config.yaml` workspace contexts), `auth.py` (the ADR-0008 allowlist),
  `startup_checks.py` (boot-time Telegram warnings: privacy mode, unreachable chat).
- **Telegram surface:** `bot.py` is *only* the plain-message path plus the
  registrar — it builds the PTB app, fills `bot_data`, and wires handlers.
  Handlers live in `commands/` (`session.py`, `views.py`, `delete.py`, `prune.py`,
  `schedule.py`, `tasks.py`), `callbacks.py` (approval/question taps), `pickers.py` (the
  paged multi-select shared by `/delete` and `/schedule cancel`), `topics.py`
  (naming/opening/linking topics), `message_text.py` (forward/reply/quote
  gestures → agent-visible text), `integrations.py` (config-driven buttons for
  local services, relayed by `int:` taps; ADR-0018), `voice.py` (voice/video notes → text with
  faster-whisper, before the turn starts). **Nothing imports `bot.py`** — keep it that way.
- **Running a turn:** `router.py` (topic→context→session, lazy create),
  `store.py` (sqlite3 map + `schedules` table), `turns.py` (turn data *and*
  running one), `streamer.py` (draft/live-edit transport + the answer-at-tail
  check), `stream_render.py` (the pure rendering half), `markdown.py`
  (GFM→MarkdownV2), `rich_messages.py`, `schedules.py` (`/schedule` timers on
  PTB's `JobQueue`; ADR-0016), `browser_reaper.py` (closes agent browsers in
  topics idle past `BROWSER_IDLE_MINUTES`; SDK backend only).
- **Permissions/tools:** `tools.py` is the canonical tool registry (wire name,
  display label, permission category, SDK spellings) that `streamer`,
  `claude_sdk_backend` and `permissions` all derive from; `permissions.py`
  (native ruleset + in-process eval), `approvals.py` (directory boundary +
  keyboard), `attachments.py`.
- **Agent seam (ADR-0014):** `agent/backend.py` (protocol + `TurnRequest`),
  `agent/events.py` (normalized events), `agent/opencode_backend.py` +
  `opencode.py` (httpx HTTP/SSE), `agent/claude_sdk_backend.py` (query loop,
  ADR-0015 background hold), `agent/sdk_tasks.py` (CLI task-list mirror),
  `agent/sdk_translate.py` (SDK↔OpenCode vocabulary), `mcp_config.py`.
- **Privilege separation (ADR-0019):** `agent_host.py` (`AgentHost`: `LocalHost`
  in-process, `HelperHost` over sudo, boot `preflight()`), `agent_helper.py` (the
  root-installed, stdlib-only helper that runs as the owner),
  `deploy/privsep/balam-agent-claude` (the SDK `cli_path` launcher). Off unless
  `BALAM_AGENT_USER` is set; see `deploy/README.md` "Privilege separation".
- **Mini App:** `server.py` (FastAPI + `/api` + `/mcp`), `webapp_auth.py`
  (`initData` HMAC), `miniapp.py` (launch links), `git_diff.py`,
  `content_store.py` (ephemeral markdown snapshots), `vnc.py` (noVNC bridge,
  ADR-0006), `agent_tools.py` (agent-facing `send_file`), `topic_tools.py`
  (agent-facing open/list/rename/delete topics; delete only posts a confirm, ADR-0020).

Slash commands (registered in `bot.py`'s `BOT_COMMANDS`, handled in `commands/`):
`/new` `/rename` `/status` `/model` `/effort` `/cancel` `/reset` `/tasks` `/context`
`/diff` `/browser` `/artifacts` `/delete` `/prune` `/schedule`. Anything *not* in that list falls
through a catch-all handler and is forwarded verbatim to the agent, so a Claude
slash command like `/goal` reaches it instead of being dropped.

Telegram specifics (ADR-0009/0010): forum topics are addressed by
`message_thread_id`. Streaming picks its transport from the chat type, and the
distinction matters when reading `streamer.py`: native `sendMessageDraft` is
**private-chat only** (a supergroup is rejected with `Textdraft_peer_invalid`),
so the live deployment — a forum supergroup — streams by **live-editing one real
message** instead. Both paths converge on the same finalize, including the check
that keeps the answer at the bottom of the topic. Bot API ref:
https://core.telegram.org/bots/api.

**Workspace contexts** (ADR-0012, adapted from open-shrimp). A _context_ bundles
a working `directory` with optional `model`/`effort`, an `allowed_tools` list, and
optional `mcp` servers (local stdio or remote http/sse; `${VAR}` in values is
filled from `.env` — registered with OpenCode before each session, or passed to
the SDK per turn), so one bot drives several projects. Defined in the **required** `config.yaml`
(see `config.example.yaml`). Each topic binds to one context for its lifetime
(`default_context` for unbound topics like General). `/context` lists contexts +
the current binding; `/context <name>` **creates a new topic** bound to `<name>`
and replies with a "Go to topic" link — it does not rebind the current topic.
`allowed_tools`/`additional_directories` are enforced via the **hybrid** model in
ADR-0012: `permissions.py` translates them into a native OpenCode permission
ruleset (pre-approved tools run without prompting), while the symlink-safe
directory boundary and the human-approval keyboard stay local in `approvals.py`.
`topic_title` sets how a context's topics are auto-named — `{context}` and
`{summary}` (the first message), defaulting to the file-level `topic_title`,
itself `"{context}: {summary}"`; a context that sets `"{summary}"` gets topics
named after the message alone (ADR-0012 amendment).
`respond_to: mentions` makes a context's topics places people talk among
themselves: the agent answers only when @mentioned, replied to, or sent a slash
command (`message_text.addresses_bot`, gated in `bot.py`; ADR-0012 amendment).
The allowlist still decides who is heard at all — this only picks which of an
allowed user's messages become turns.

## Configuration

- **Secrets / env:** copy `.env.example` → `.env` (loaded by pydantic-settings;
  systemd env vars take precedence). `ALLOWED_TELEGRAM_CHAT_ID` (optional `-100…`
  id) scopes the bot to the "workspace" forum supergroup; unset → legacy
  owner-anywhere DM behavior (ADR-0008 trust boundary unchanged).
  `ADDITIONAL_TELEGRAM_USER_IDS` (optional, comma-separated) lets other people
  drive the same bot in that chat — **one** trust boundary, not a second tenant:
  their turns run as the same OS user with the owner's files and credentials, so
  set the chat id too. `Config.allowed_user_ids` is the single list every check
  reads; non-owner prompts are labelled `[From …]` (ADR-0008 amendment).
- **Contexts:** copy `config.example.yaml` → `config.yaml` (**required**; path
  via `BALAM_CONFIG_PATH`). Secrets stay in `.env`, never `config.yaml`.
