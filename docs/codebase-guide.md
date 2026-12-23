# Balam — Codebase Guide

A quick orientation for someone new to the repo. For the *why* behind every
design choice, read `docs/architecture-decisions.md` (the ADRs are authoritative);
this doc maps **features → code** so you know what to read first.

## The one-paragraph mental model

Balam is a **Telegram bot, for one user, that fronts a coding agent**. You
message a Telegram forum topic; the backend maps that topic to an agent
*session*, forwards your text as a prompt, and streams the reply back into the
same topic — live, as it is generated. A Telegram Mini App adds richer views: a
git diff viewer, a markdown viewer, and a live view of the agent's Chrome.

The agent runtime is **pluggable** (ADR-0014): `AGENT_BACKEND` selects OpenCode
(a separate long-lived server) or the in-process Claude Agent SDK. Both implement
`AgentBackend` and emit the same normalized event vocabulary, so nothing above
that seam knows which one is running.

```
Telegram  ──(message)──▶  Balam backend (Python)  ──▶  OpenCode server  (AGENT_BACKEND=opencode)
   ▲                       bot · turns · streamer   └─▶  Claude Agent SDK (AGENT_BACKEND=claude_sdk)
   └──────(streamed reply, tool lines, approval buttons)─────────────────┘
```

## Two toolchains

| Half | Path | Stack | Role |
| --- | --- | --- | --- |
| **Backend** | `apps/backend` | Python, `uv`, FastAPI + python-telegram-bot (PTB) | The bot, the Mini App server, the agent client |
| **Frontend** | `apps/frontend` + `packages/shared` | TypeScript, Bun, React+Vite | The Mini App views |

The contract between halves is the backend's FastAPI OpenAPI schema; frontend
types are generated from it by `bun run gen:api`, and CI fails if the committed
types drift from the schema.

## Backend modules

All under `apps/backend/src/balam/`. Grouped by job rather than listed
alphabetically — the groups are the shape of the system.

### Entry and configuration

- **`app.py`** *(entry point)* — `uv run balam` lands here. Loads config and
  contexts, selects the agent backend, opens SQLite, starts the Mini App server
  as an asyncio task, re-arms `/schedule` timers, then long-polls.
- **`config.py`** — env/`.env` validation via pydantic-settings, failing fast
  with one combined message.
- **`contexts.py`** — loads the **required** `config.yaml`. A *context* = a
  working `directory` + optional `model`/`effort` + `allowed_tools` +
  `additional_directories` + `mcp` servers + `respond_to` (`all`, or
  `mentions` for topics where the bot answers only when @mentioned, replied
  to, or sent a slash command — the gate is in `bot.py`, the detection in
  `message_text.addresses_bot`) + `topic_title` (how its topics are auto-named;
  `{context}` and `{summary}`, defaulting to the file-level `topic_title`, which
  itself defaults to `{context}: {summary}` — rendered in `topics.topic_name`).
- **`auth.py`** — the ADR-0008 trust boundary: `is_allowed_user` and
  `callback_authorized`, both gating on `Config.allowed_user_ids` (the owner plus
  `ADDITIONAL_TELEGRAM_USER_IDS` — one trust boundary, several people). Message
  handlers get it as a PTB filter; callback queries carry no filter and must ask
  for it themselves.
- **`startup_checks.py`** — asks Telegram, once at boot, about the two setups
  that fail silently: group privacy mode still on (the bot then hears only
  commands in the group) and a target chat it cannot see, or that has Topics
  off. Returns warnings; `app.py` logs them. The *shape* of a wrong chat id
  (not `-100…`) is refused earlier, in `config.py`.

### The Telegram surface

- **`bot.py`** — the plain-message path plus the registrar. It builds the PTB
  application, puts shared state in `bot_data`, and wires each handler to its
  command or callback pattern. Everything a handler *does* lives elsewhere; the
  dependency arrow points out of this file only.
- **`commands/`** — one module per command group: `session.py` (`/context`
  `/new` `/status` `/model` `/effort` `/rename` `/cancel`), `views.py` (`/diff`
  `/browser` `/artifacts`), `delete.py`, `schedule.py`, `tasks.py` (`/tasks`).
- **`callbacks.py`** — the other end of the agent's questions: approval and
  question keyboard taps, resolving the future the turn is parked on.
- **`integrations.py`** (ADR-0018): local services named under `integrations:`
  in `config.yaml` post messages with buttons through Balam's loopback
  `POST /integrations/<name>/messages` (in `server.py`), and `int:<token>` taps
  are relayed back to them, signed, after the ADR-0008 check plus the
  integration's `tappers`. Buttons are spent in SQLite on the first tap, so a
  second one is impossible. A tap never reaches the agent.
- **`pickers.py`** — the paged multi-select shared by `/delete` and
  `/schedule cancel`.
- **`topics.py`** — naming, opening and linking forum topics. Takes no
  originating message, so `/context`, a General message and a `/schedule` timer
  all open topics the same way. `topic_name` renders the bound context's
  `topic_title` template and fits the result into Telegram's 128-char cap.
- **`message_text.py`** — turns a Telegram message into the text the agent sees,
  rendering back the forward/reply/quote gestures Telegram otherwise drops, plus
  `sender_prefix` (`[From Bob Lee (@bob)]`) when the sender is not the owner.
- **`telegram_utils.py`** — `thread_kwargs` (route a send to a topic) and
  `clear_keyboard`.

### Running a turn

- **`router.py`** — `TopicRef` → `ResolvedSession`. Maps a topic to its session
  within its bound context, lazily creating one and recreating one that vanished.
- **`store.py`** — the persistence behind the router: dependency-free `sqlite3`
  holding the topic→session map, the `schedules` table, and the integrations'
  topics, messages and live buttons (ADR-0018).
- **`turns.py`** — both the data (`TurnJob`, `TurnRegistry`: one in-flight turn
  per topic) and the act of running one — resolving the session, starting the
  background task, handing the slot to the next queued message, aborting on
  `/cancel`.
- **`streamer.py`** — the streaming transport. `DraftSession` and `stream_reply`:
  the animated draft / live-edit fallback, the flush loop, and the tail check
  that keeps the answer at the bottom of the topic.
- **`stream_render.py`** — the pure rendering half: tool lines and groups, the
  todo checklist, approval/question formatting and keyboards. Takes data, returns
  strings — no message is ever sent from here.
- **`markdown.py`** — GFM (what the agent emits) → Telegram MarkdownV2, chunked
  to ≤4096 chars at code-block-aware boundaries. The per-message fallback when
  Telegram rejects a rich payload, and the renderer for keyboard prompts.
- **`rich_messages.py`** — the Bot API 10.1 native-GFM path every reply takes.
  Also where the agent's GFM is reconciled with Telegram's dialect on the way
  out: `$` escaped so prices are not read as LaTeX, and a blank line put before
  a table glued to a paragraph (Telegram will not start one otherwise). Both run
  in `_rich_payload`, so send, edit and draft cannot diverge.
- **`schedules.py`** — `/schedule`'s timers (ADR-0016): the `<when>` parser,
  `JobQueue` registration, the fire path, and boot catch-up. `commands/schedule.py`
  holds only the command surface. A schedule runs in a new topic each time, in
  one topic it keeps (`same`), or in none (`headless`).
- **`browser_reaper.py`** — closes the browsers agents leave behind. An SDK
  turn's CLI exits with the turn, but a `playwright-cli` browser it opened
  lives on so the next turn can reuse it. The SDK backend tags each turn's env
  with `BALAM_INSTANCE` + `BALAM_TOPIC`, which the browser daemon inherits; a
  `JobQueue` sweep closes this instance's tagged daemons once their topic has
  had no turn for `BROWSER_IDLE_MINUTES` (default 30; idle clock from
  `TurnRegistry.last_active`). Untagged browsers (another instance, an
  interactive session) are never touched.

### Permissions and tools

- **`tools.py`** — the canonical tool registry. One `REGISTRY` of `ToolSpec`
  entries (wire name, display label, permission category, SDK spellings) that the
  streamer, the SDK backend and the permission layer all derive from.
- **`permissions.py`** — translates a context's `allowed_tools` into a native
  OpenCode permission ruleset, and evaluates that same ruleset in-process for the
  SDK backend.
- **`approvals.py`** — the local half of the hybrid model: the symlink-safe
  directory boundary (`realpath`) and the human approval keyboard. Decisions key
  on the **permission category**, not tool names, so no mutating tool is missed.
- **`attachments.py`** — downloads **every** Telegram media kind (photo,
  document, video, audio, voice, video note, animation, sticker) as raw bytes in
  a `data:` URL, and saves each one under `<workspace>/.balam/attachments/` so
  the agent's own tools can open the types it cannot be *shown*. The inbox lives
  inside the workspace on purpose — outside it, every read would hit the ADR-0012
  approval boundary — and carries a self-matching `.gitignore`, so it never
  appears in `git status` or `/diff`. Deciding what gets inlined for the model is
  a per-backend question, answered in `sdk_translate`.
  Two limits are the platform's, not ours: the Bot API refuses `getFile` above
  **20 MB** (carried as `PromptFile.error`, not raised, so the caption survives),
  and an album arrives as one message per item, i.e. one turn each.
- **`voice.py`** — transcribes a voice note or video note to text with
  faster-whisper (CPU, int8) *before* the turn starts, so everything downstream
  sees an ordinary typed message — the approach OpenShrimp uses. The transcript
  is echoed back as a reply (so a mis-hearing is visible) and becomes
  `[Transcribed from voice note] …` in the prompt; the recording is dropped. If
  transcription fails, the note falls back to being a plain audio attachment.
  The model loads lazily on the first note and unloads after 15 minutes idle; transcriptions
  run one at a time. `VOICE_TRANSCRIPTION_MODEL` (`small`; `off` disables) and
  `VOICE_TRANSCRIPTION_LANGUAGE` (`en`; `auto` detects per note) configure it. Plain `audio` files are not
  transcribed — they are material to work on, not speech to the bot.

### The agent seam (ADR-0014)

- **`agent/backend.py`** — the `AgentBackend` protocol and `TurnRequest`.
- **`agent/events.py`** — the normalized event vocabulary both runtimes emit.
- **`agent/opencode_backend.py`** + **`opencode.py`** — the OpenCode runtime and
  the hand-written `httpx` HTTP/SSE client under it.
- **`agent/claude_sdk_backend.py`** — the Claude Agent SDK runtime: the query
  loop, foreign-result detection, and the background-work turn policy —
  ADR-0015's hold, plus ADR-0017's interruptible hold, idle-only clock and
  `_MAX_HELD_TURNS` cap. It also publishes each topic's live task set, which is
  what `/tasks` and the hold cap both read.
- **`agent/sdk_tasks.py`** — mirrors the CLI's `TaskCreate`/`TaskUpdate` pair into
  the todo vocabulary the streamer's checklist expects.
- **`agent/sdk_translate.py`** — the SDK↔OpenCode vocabulary boundary: tool
  names, input keys, MCP config shape, permission eval targets. Also turns
  attachments into Anthropic content blocks. Only three shapes can be inlined —
  a JPEG/PNG/GIF/WebP image, a PDF, or text — and nothing else is ever emitted as
  a block, because one unsupported source fails the *whole* turn at the API's
  schema check. Two traps this encodes: the `base64` document source accepts
  **only** `application/pdf` (so a CSV must be decoded into a `text` document),
  and `image/*` is wider than what the API decodes (HEIC, what an iPhone sends
  when a photo goes as a file, would 400 the turn). Every attachment — inlined or
  not — is then listed in a closing manifest naming its path on disk, which is
  how the agent reaches spreadsheets, archives, audio and video.
- **`mcp_config.py`** — per-context MCP server parsing (`${VAR}` from `.env`).
- **`agent_host.py`** — the seam for everything Balam does on the agent's side
  (ADR-0019): reading a file for `send_file`, writing attachments, `/diff`,
  the approval boundary's realpaths, browser reaping, the `/cancel` backstop.
  `LocalHost` keeps every caller on its in-process path; `HelperHost` runs
  `sudo -n -u <owner> -- balam-agent <sub>` when `BALAM_AGENT_USER` is set, and
  `preflight()` refuses to boot a half-working split.
- **`agent_helper.py`** — that helper, installed root-owned at
  `/usr/local/libexec/balam-agent`. Stdlib only; it rebuilds the agent's
  environment from `/etc/balam/agent/<profile>.env`. Also home of
  `resolve_fail_closed`, the approval boundary's resolver in every mode.

### The Mini App

- **`server.py`** — FastAPI: serves the built SPA, the `/api` routes, and `/mcp`.
- **`webapp_auth.py`** — verifies Telegram `initData` HMAC (ADR-0008).
- **`miniapp.py`** — launch links and buttons.
- **`git_diff.py`** — the diff the viewer renders.
- **`content_store.py`** — ephemeral markdown snapshots.
- **`vnc.py`** — the WebSocket↔TCP bridge to x11vnc for the live Chrome view.
- **`agent_tools.py`** — the agent-facing `send_file` tool, served to OpenCode as
  a remote MCP server and to the SDK in-process.
- **`topic_tools.py`** — agent-facing `open_topic` / `list_topics` /
  `rename_topic` / `delete_topics` (ADR-0020), served alongside `send_file`; `delete_topics` only
  posts the pre-ticked `/delete` picker.
- **`general_router.py`** — with `route_general: true`, picks the context for a
  General message (and for `/new` with an unknown name) with one model
  completion, before the topic opens (ADR-0020 amendment).

## Features → where to look

| Feature | Code |
| --- | --- |
| Message round-trip (text in → streamed reply) | `bot.py:_handle_message` → `turns.py:submit_turn` → `streamer.py:stream_reply` |
| Live animated streaming | `streamer.py` (`DraftSession`, the flush loop) |
| Tool-call lines and collapsed bursts | `stream_render.py` (`_render_tool_part`, `_render_tool_group`) |
| Interactive tool approval | `approvals.py` + `permissions.py` + `callbacks.py` |
| Which tools exist, and how each backend spells them | `tools.py` |
| Workspace contexts | `contexts.py`, `config.yaml` (`config.example.yaml`) |
| Topic ↔ session mapping | `router.py` + `store.py` |
| Opening / naming / linking topics | `topics.py` |
| Slash commands | `commands/` + `bot.py` (`BOT_COMMANDS`, `register_commands`) |
| Cancel a running turn | `commands/session.py` → `turns.py:abort_turn` |
| Trust boundary / allowlist | `auth.py` + `bot.py:build_application` |
| Choosing the agent runtime | `app.py` + `agent/` |
| Scheduled tasks (ADR-0016) | `schedules.py` + `commands/schedule.py` + `store.py` |
| Background work while a turn waits (ADR-0015/0017) | `agent/claude_sdk_backend.py` + `agent/sdk_tasks.py` + `commands/tasks.py` |
| Live browser view (ADR-0006) | `vnc.py` + `server.py` + `browser-view.tsx` |

## Running it

From `apps/backend` (or `uv --directory apps/backend`):

```
uv sync                                      # create venv + install
uv run balam                                 # run the bot (needs config.yaml + .env)
uv run pytest                                # tests  (uv run pytest -k <name> to filter)
uv run ruff check . && uv run ruff format .  # lint + format
```

From the repo root, for the Mini App: `bun install`, `bun run build`,
`bun run typecheck`, `bun run lint`, `bun run test`.

Prereqs: `.env` (copy `.env.example`), `config.yaml` (copy `config.example.yaml`),
and — only when `AGENT_BACKEND=opencode` — a running OpenCode server. The
`run-balam` skill is the canonical way to start everything locally.

## Things that will trip you up

- **Nothing imports `bot.py`.** Commands, callbacks, topics and turns are
  imported *by* it. If you find yourself wanting to import back into `bot.py`,
  the thing you want probably belongs in `topics.py` or `turns.py` — that is
  exactly the cycle `schedules.py` used to have.
- **`directory` is everywhere on purpose.** With the OpenCode backend, session
  create, prompt, abort *and* the event subscription all carry it; omitting it on
  the event stream silently breaks streaming.
- **One context per topic, for life.** Switching context never rebinds — it opens
  a new topic, so each topic's session history stays coherent.
- **Tests must stay hermetic.** `Config` reads real environment variables ahead
  of `.env`, and Balam runs under systemd with its whole environment exported. An
  autouse fixture in `conftest.py` strips it; without that, five tests fail only
  on the deployment machine.
- **The Mini App needs a build.** The backend serves `apps/frontend/dist`, so run
  `bun run build` after frontend changes or the SPA will not update.
- **`gen:api` is checked in CI.** Change a `server.py` route and you must run
  `bun run gen:api` and commit the result.
