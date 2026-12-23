# Balam — Architecture Decision Records (ADRs)

Last updated: 2026-06-05

These records capture the key architecture decisions for Balam, a Telegram bot
backed by the [OpenCode](https://opencode.ai) coding agent, running locally on
an Ubuntu VM. Each record states one decision: its context, the decision, and
its consequences.

Shared background: OpenCode is an open-source AI coding agent. It must run
locally on the VM so the model has direct access to local files and tools and
skills. Balam also has a Telegram Mini App — a web app inside Telegram — for
richer views such as git diffs and markdown.

---

## ADR-0001: OpenCode runs as a headless server; Balam is a client

Status: Accepted Date: 2026-05-20

### Context

OpenCode's programmatic model is client/server. A headless server (`opencode
serve`) is the same OpenCode engine without the terminal UI: it listens on an
HTTP port and answers requests. Running it as a long-lived process keeps
sessions in memory and tool/MCP connections warm, and lets the bot restart
without losing the agent.

### Decision

Run OpenCode as a long-lived headless server on the VM. Balam talks to it as a
client. We do not embed OpenCode as an in-process library.

### Consequences

- The server runs from the working directory we want the agent to act on.
- We manage it as a service under **systemd**: it starts on boot, restarts on
  failure, and logs to journald. The backend health-checks the server (poll
  `/doc` or connect to the event stream) and waits for it before serving
  requests. Balam runs as its own systemd unit alongside it.
- The bot stays small. Its job is to move messages between Telegram and the
  server.

---

## ADR-0002: The HTTP API is the source of truth; we call it directly

Status: Accepted Date: 2026-05-20

### Context

OpenCode generates its OpenAPI spec from the server code, then generates a
TypeScript SDK from that spec (server code → OpenAPI spec → SDK). The SDK is a
generated convenience layer and can never do more than the HTTP API.

### Decision

Treat the OpenCode HTTP API as the contract and source of truth. The backend
(Python, ADR-0011) calls it directly with a thin, hand-maintained `httpx`
client over the endpoints it needs (`/doc`, `/session`,
`/session/{id}/prompt_async`, `/event`), rather than through OpenCode's
generated TypeScript SDK.

### Consequences

- Any language has full access to OpenCode through the HTTP API, so the language
  choice never limits capability (see ADR-0011).
- The OpenAPI spec at `http://<host>:<port>/doc` stays the reference. If an
  endpoint is undocumented in the client, we call the HTTP API directly against
  that spec.
- We own the small client and track OpenCode's frequent breaking changes
  ourselves against `/doc`. The generated TypeScript SDK would absorb that
  maintenance for us, but it is a TypeScript client and the backend is Python
  (ADR-0011); consuming the `/event` SSE stream is only a handful of lines over
  `httpx`, so the cost is small and bounded.

---

## ADR-0003: Three layers, with a fixed frontend language

Status: Accepted Date: 2026-05-20

### Context

A Telegram Mini App is a web app, so its frontend must be TypeScript. OpenCode
is a separate process reached over HTTP. Only the middle layer is a free choice.
Naming the layers keeps responsibilities clear and stops agent logic leaking
into the UI, or UI logic into the agent.

### Decision

Split the system into three layers:

```
┌──────────────────────┐   The diff viewer, markdown viewer, live Chrome view.
│  Mini App frontend   │   Runs inside Telegram's webview.
│  (TypeScript — fixed)│   Always TypeScript/JavaScript. No choice here.
└──────────┬───────────┘
           │ HTTP / WebSocket
┌──────────┴───────────┐   Receives Telegram updates, serves the Mini App,
│  Balam backend       │   runs git, reads files, proxies the noVNC stream,
│  (Python: FastAPI +  │   talks to OpenCode. See ADR-0011.
│  python-telegram-bot)│
└──────────┬───────────┘
           │ HTTP + SSE
┌──────────┴───────────┐   The agent: model reasoning + local tools/files,
│  OpenCode server     │   runs the browser-use skill.
│  (separate process)  │
└──────────────────────┘
```

### Consequences

- The frontend stack (TypeScript + a JS build tool) is required regardless of
  backend language.
- The backend is Python (ADR-0011), so frontend and backend do not share a
  language. The Mini App contract is kept in sync by generating the frontend's
  TypeScript types from the backend's **FastAPI-emitted OpenAPI schema** (single
  source of truth, no hand-synced duplicate definitions).
- Some features (git diffs, markdown viewing) are mostly backend + frontend work
  and do not need OpenCode at all.

---

## ADR-0005: Browser automation is an OpenCode skill, not backend code

Status: Accepted Date: 2026-05-20

### Context

OpenCode loads Anthropic-compatible skills and runs them as part of the agent
loop. Keeping browser control inside OpenCode makes the backend language
irrelevant to it, and reuses the existing browser-use skill and its persistent
Chrome profile on the VM.

### Decision

The model uses the existing browser-use skill through OpenCode. The backend does
not drive the browser itself.

### Consequences

- OpenCode discovers skills from both user scope (`~/.config/opencode/skills`,
  `~/.claude/skills`, `~/.agents/skills`) and project scope (`.opencode/skills`,
  `.claude/skills`, `.agents/skills`, walking up from the working directory to
  the git worktree root). So `.claude/skills` _is_ a discovered path.

---

## ADR-0006: The live Chrome view is an embedded noVNC iframe, not a screenshot relay

Status: Accepted, amended 2026-06-11 Date: 2026-05-20

### Context

OpenCode has no "show the browser" feature, so this view is ours to build. noVNC
gives a smooth, real-time picture of the actual desktop over a standard,
well-tested stack (VNC server + websockify + noVNC), instead of a custom
pipeline that captures screenshots and pushes them over WebSocket. An iframe is
the least code and can be interactive later (we run it view-only for now).

### Decision

Show the running Chrome in the Mini App by embedding a noVNC viewer as an
`<iframe>`. Chrome runs on an X display on the VM, a VNC server exposes that
display, and noVNC (a JavaScript VNC client) renders it live in the browser. The
Mini App points an iframe at the noVNC page; it does not draw frames itself.

### Consequences

- The VM must run Chrome under an X display (for example Xvfb), a VNC server
  (for example x11vnc or TigerVNC), and websockify (or a WebSocket-capable VNC
  server) so noVNC can connect over WebSocket.
- **The browser-use skill's headed Chrome must run on the same X display the VNC
  server exposes.** The skill (ADR-0005) and the VNC server must agree on
  `DISPLAY`, or the iframe shows an empty desktop. This is the explicit link
  between ADR-0005 and this view.
- The backend serves the Mini App and reverse-proxies the noVNC WebSocket, so
  the viewer is same-origin and sits behind our auth.
- The Mini App's content security policy must allow the iframe (`frame-src`),
  and the page must load inside Telegram's webview.
- No screenshot frame format and no custom "browser-frame message" type to
  define and maintain.
- **Lock the endpoint.** Bind the VNC server and websockify to `127.0.0.1`,
  never expose those ports, reach them only through the backend's authenticated,
  token-checked reverse proxy, and keep the viewer view-only (see ADR-0007 and
  ADR-0008).

### Amendment (2026-06-11)

Built with the same substance — the standard noVNC/VNC stack, no screenshot
relay, a backend-authenticated proxy, view-only — but two mechanics changed now
that the Mini App shell (React + auth + design system) exists, following the
open-shrimp reference (ADR-0011):

- **The noVNC RFB client is imported in-page (`@novnc/novnc`), not an iframe.**
  The browser view renders the RFB canvas straight into its content area, inside
  the same React shell, theme, and `initData` auth context. The iframe was the
  least-code option before the shell existed; stock `vnc.html` would now bring a
  second UI chrome and a machine-level noVNC checkout into the serving path. The
  `frame-src` CSP consequence above is void.
- **The backend bridges the WebSocket straight to x11vnc** (`/api/vnc/ws` ↔ TCP
  `127.0.0.1:5900`, `balam.vnc`), so websockify and the noVNC web checkout on
  `:6081` are a dev convenience of the browser-use skill, not part of serving.
  Auth is the client's `initData` sent as the **first text frame** — a browser
  cannot set an `Authorization` header on a WebSocket, and a `?token=` query
  param would land verbatim in uvicorn's accept log (verified live). The
  ordering is safe because in RFB the server speaks first; the bridge stays
  silent until the frame passes the same owner allowlist (ADR-0008). The
  backend never starts the VNC stack: `GET /api/browser/status` probes it and
  the view shows an offline state when it is down.


### Amendment (2026-10-15): the viewer can take control

The live view stays **view-only by default**, but a **Control** toggle in the
browser view hands mouse/touch and keyboard to the viewer, so the user can do
what the agent cannot — sign in to an account, clear a CAPTCHA, fix a stuck
page — straight from Telegram. A phone never opens its on-screen keyboard for
the RFB canvas, so a keyboard button focuses a hidden text input and the view
forwards each edit as X11 keysyms (`rfb.sendKey`; `apps/frontend/src/lib/vnc-keys.ts`).

This changes no trust boundary. View-only was only ever enforced in the client:
the `/api/vnc/ws` bridge relays client bytes to x11vnc unfiltered, so anyone who
passed its allowlist check could already send input. The gate remains the
ADR-0008 allowlist — which means every `ADDITIONAL_TELEGRAM_USER_IDS` user can
also drive the agent's browser, including any session logged in there.
Default-off keeps a tap on the picture from clicking the agent's page by
accident.
---

## ADR-0007: Local, single-user deployment on the VM

Status: Accepted Date: 2026-05-20

### Context

The goal is to give the agent full local file and tool access. With one trusted
user on one machine, we do not need per-user sandboxing.

### Decision

Run the whole system locally on the Ubuntu VM for a single user.

### Consequences

- Bind the OpenCode server to `127.0.0.1` and set `OPENCODE_SERVER_PASSWORD`.
- Do not expose the OpenCode port to the internet. Only Balam reaches it.
- **Telegram reaches in from the internet.** Binding ports to `127.0.0.1` stops
  other machines from connecting to the OpenCode or VNC ports. But commands do
  not arrive over those ports — they arrive through Telegram: anyone who knows
  the bot's name can open a chat and message it, and Telegram's servers pass
  that message to the bot on the VM. Closing local ports does not block this.
  Deciding who is allowed to message the bot is its own decision — see ADR-0008.
- If this becomes multi-user or public, revisit this decision (sandbox per user,
  isolation), because the agent can edit files and run shell commands.

---

## ADR-0008: The Telegram entry point is the real trust boundary

Status: Accepted Date: 2026-05-20

### Context

ADR-0007 keeps every port on `127.0.0.1`, but the bot is driven through
Telegram, which is internet-facing by nature. Anyone who can message the bot —
or anyone holding a leaked bot token — can reach the backend, and the agent can
edit files and run shell commands on the VM. "Local single-user" describes the
deployment, not this entry point. Without an authorization check, the system is
effectively open remote code execution.

### Decision

Treat the Telegram entry point as the trust boundary and lock it to one user:

- **Allowlist by Telegram user ID.** Accept updates only from the single owner's
  numeric user ID; silently ignore everyone else. Do not rely on username or
  chat title, which can change.
- **Validate Mini App `initData`** on every Mini App request (HMAC-SHA256 with
  the bot token, per Telegram's spec), and check that the embedded user ID is
  the allowed user.
- **Protect the bot token.** Keep it out of the repo, in an environment file or
  secret read by the systemd unit, with tight file permissions.

### Consequences

- A stranger messaging the bot gets nothing; only the owner can drive the agent.
- If the token leaks, an attacker can still send updates, but the user-ID
  allowlist rejects them. Rotating the token stays the recovery step.
- **Optional chat scoping (`ALLOWED_TELEGRAM_CHAT_ID`).** Balam now targets the
  "workspace" forum **supergroup** (ADR-0010) rather than the owner's DM. When this
  `-100…` chat id is set, both handlers require it **in addition to** the owner id
  (`filters.User & filters.Chat`), so the bot acts only inside that group and
  ignores the owner everywhere else (including the old DM). It is a defense-in-depth
  narrowing of the entry point, not a replacement for the user-ID gate, which always
  applies; unset, the bot keeps the legacy owner-anywhere behavior.
- This is the control that makes ADR-0007's "minimal security surface" true. If
  the system ever goes multi-user, this ADR and ADR-0007 are revisited together.

### Amendment (2026-09-01): the allowlist may name more than one person

The boundary is unchanged in kind — it is still an allowlist of numeric Telegram
user IDs — but it is now a **list**, not a single id. `ADDITIONAL_TELEGRAM_USER_IDS`
(comma-separated) adds people next to `ALLOWED_TELEGRAM_USER_ID`, and
`Config.allowed_user_ids` is the one list the message filter (`bot.py`), the
callback checks (`auth.callback_authorized`), the Mini App dependency
(`webapp_auth.RequireUser`) and the noVNC WebSocket (`vnc.py`) all read.

What this is, and what it is deliberately not:

- **Everyone on the list is inside the *same* trust boundary, not a lesser one.**
  There is no second tenant. Turns run as the same OS user, in the same topics,
  on the same files, with the owner's Claude login, `gh`, git and ssh. Adding
  someone gives them the owner's agent, so the list is for people trusted with
  this machine.
- **Chat scoping is what keeps them in the workspace.** The user-ID gate always
  applies, but with the chat id unset a listed person could also open a private
  chat with the bot. A deployment with more than one user should set
  `ALLOWED_TELEGRAM_CHAT_ID`.
- **The owner stays distinguishable** (`allowed_telegram_user_id`), because some
  things still mean *the owner* specifically: the identity the agent runs as, and
  who needs no sender attribution.
- **Any allowed user may act.** Approval keyboards, question answers, `/cancel`,
  `/delete` and `/schedule` are open to everyone on the list, in either
  direction. Approving means authorizing work that runs with the owner's
  credentials; that is understood, not hidden.
- **A topic is still one session,** so the agent is told who is speaking:
  `message_text.sender_prefix` prepends `[From Bob Lee (@bob)]` to a non-owner's
  prompt (and to a mid-turn follow-up). The owner's prompts are unchanged.
- **A person posting as an anonymous group admin has no real `from_user`** and is
  dropped by the filter, so allowed users must post as themselves.
- **Not per-user tenancy.** The Mini App shows every allowed user the same diffs,
  markdown snapshots and live browser view; `/model` and `/effort` stay per-chat.
  Per-user identity, credentials and data scoping are a separate, much larger
  design (see `docs/multi-player-proposal.md`), which this amendment does not
  implement and does not preclude.

---

## ADR-0009: One Telegram forum topic maps to one OpenCode session

Status: Accepted Date: 2026-05-20

### Context

A coding agent needs more than one line of conversation: the user runs several
tasks and wants each to keep its own context. OpenCode models this as sessions.
Telegram forum topics give a native, built-in way to keep parallel threads in
one chat, without inventing a custom switching UI in the bot.

### Decision

Map **one Telegram forum topic to one OpenCode session**. Creating a topic
starts a new session; posting in an existing topic continues its session. The
backend keeps the topic-to-session mapping and routes each message to the right
session.

### Consequences

- The owner's chat must be a forum (topics enabled). Each topic is an isolated
  task with its own history.
- The backend persists the topic→session map so threads survive a restart
  (sessions stay warm in the long-lived server, ADR-0001).
- A new topic with no session yet triggers session creation; a topic whose
  session is gone is recreated or reported, not silently dropped.
- Telegram's "General" topic can default to a single catch-all session.
- **A topic's workspace context is fixed for its lifetime** (ADR-0012). Switching
  context never rebinds an existing topic; `/context <name>` (from any topic or General)
  **creates a new topic** bound to `<name>` and replies with a one-tap link to
  it, delivered as an inline **"Go to topic"** URL button. This keeps the
  one-context-per-topic invariant, so a topic's session always remembers its own
  history and no sessions are orphaned by rebinding. Duplicate topic names are
  allowed (many topics may share a context).
- **Balam runs in a forum _supergroup_, but topics also work in a private chat.**
  The live deployment is the "workspace" supergroup (ADR-0010), so the chat id is
  a `-100…` supergroup. Telegram's topics-in-private-chats (Bot API 9.3, Dec 2025;
  `createForumTopic` in private chats, 9.4, Feb 2026) — enabled via BotFather
  "Threaded Mode" — also makes `/context` topic creation work in the owner's DM,
  where the chat id is instead the owner's **positive** user id; that path is kept
  as a supported fallback.
- **The one-tap link is environment-dependent** because the Bot API cannot focus
  the client on a chat and has **no documented deep link to a topic in a private
  chat** (thread-targeting `t.me`/`tg://` links are supergroup/channel only). So
  `topics.topic_link` emits: for a `-100…` supergroup (the live deployment), the official
  `t.me/c/<internal>/<thread>` (all clients); for the private-chat fallback, the
  Telegram **Web** address `web.telegram.org/a/#<bot_id>_<thread>` — how the Web
  client itself routes to the topic (verified to open it cold). Web-only, but the
  owner drives Balam over Web, so it is a real one-tap link; on native apps the
  fallback is "pick it from the topic list." Either way the URL is wrapped in the
  inline "Go to topic" button.

---

## ADR-0010: Telegram over Discord as the messaging platform

Status: Accepted Date: 2026-06-04

### Context

Balam's whole purpose is to be a chat front end for a coding agent, so the
choice of messaging platform is foundational. Two requirements shape it:

- **One channel per directory path** (e.g. `~/otp`, `~/mts`, `~/projects`) — the
  top-level grouping the owner browses by.
- **One thread/topic per OpenCode session** inside that grouping (ADR-0009).

That is a two-level tree (directory → session). Discord models this natively
(server → channel → thread) and a Discord bot can create both channels and
threads programmatically. Telegram was therefore re-evaluated against Discord
rather than assumed. Two earlier beliefs that favored Discord turned out to be
wrong on inspection:

1. **"Telegram has no streaming API."** False as of Bot API 9.3 (Dec 31, 2025),
   which added `sendMessageDraft` for native, flicker-free streaming of partial
   messages; Bot API 9.5 (Mar 1, 2026) opened it to all bots. Discord still has
   **no** first-party streaming — bots fake it by editing a message as tokens
   arrive, which burns per-channel rate limits. For an agent that relays
   incremental output, this is now a clear Telegram advantage.
2. **"Telegram can't express the two-level tree."** It can: forum topics are
   single-level _within one supergroup_, but the directory level is carried by a
   **workspace context** (ADR-0012) instead of by the chat hierarchy — Balam
   tags each topic with a context that names its working directory, so a single
   supergroup holds topics across several projects, and **one forum topic per
   session** supplies the second level.

Other factors: the rich Mini App views (git diffs, markdown, live noVNC Chrome,
ADR-0006) have no Discord equivalent (Activities cannot embed an arbitrary
iframe); Telegram topics never auto-archive, whereas Discord threads do (max 7
days) and must be programmatically un-archived; and Telegram is investing
first-party effort in AI-agent primitives (streaming, managed bots, bot-to-bot),
which is precisely this project's domain. Discord's one surviving edge is fully
programmatic provisioning of the directory level.

### Decision

Build Balam on **Telegram**. Realize the directory→session tree as:

- **The directory dimension is a workspace context** (ADR-0012), not a separate
  supergroup per directory. Balam is scoped to a single forum supergroup
  ("workspace", `ALLOWED_TELEGRAM_CHAT_ID`); each topic binds to a context whose
  `directory` is the agent's working dir.
- **One forum topic per OpenCode session** within that supergroup (ADR-0009
  unchanged); `/context <name>` opens a topic for a context.

Stream agent output with `sendMessageDraft`, falling back to throttled
`editMessageText` only where the native method does not fit.

### Consequences

- A Telegram **bot cannot create supergroups** via the Bot API, so the owner
  creates the "workspace" supergroup by hand once and adds the bot as an admin
  with "Manage Topics"; the bot then creates session topics itself
  (`createForumTopic`, via `/context`). This one-time manual setup is acceptable.
- The backend's persisted topic→session row (ADR-0009) also stores each topic's
  **context binding** (ADR-0012), so a session's OpenCode prompts run against the
  right context `directory` (ADR-0001) without a per-supergroup directory map.
- The trust boundary (ADR-0008) now spans multiple supergroups: the user-ID
  allowlist still gates every update, and only owner-created groups are honored.
  `ALLOWED_TELEGRAM_CHAT_ID` scopes the bot to a single such supergroup (ADR-0008).
- **Slash commands must be registered (`setMyCommands`).** In a group, clients
  offer and route slash commands by the bot's registered command list (and send
  the disambiguated `/cmd@<bot>` form), so an unregistered `/context` is never
  surfaced. Balam publishes its commands on startup (`post_init`) for the default,
  all-group-chats, and the specific group scopes; PTB's `CommandHandler` matches
  both `/context` and the `/context@<bot>` form.
- Re-evaluate if the project ever goes multi-user or if Discord ships a
  first-party streaming primitive and iframe-capable embeds.

---

## ADR-0011: Backend language is Python

Status: Accepted Date: 2026-06-04

### Context

Capability is equal across languages (ADR-0002): any language has full access to
OpenCode through its HTTP API, so the backend language is chosen on operational
fit, not capability. The frontend is fixed TypeScript (ADR-0003), but the
backend is a free choice. Two factors decide it for Python:

- **Reference reuse.** The build leans heavily on two existing Python codebases —
  `~/projects/zog` and `~/projects/open-shrimp` — as worked examples for the
  hardest parts: animated draft streaming into forum topics (`send_message_draft`),
  GFM→Telegram-MarkdownV2 rendering (`mistune`), and the live noVNC Mini App
  (ADR-0006). In Python these are direct references; in any other language each
  would be a _translation_ (effort + divergence risk).
- **Mature Telegram tooling.** `python-telegram-bot` (22.6+) exposes everything
  this project needs, including `send_message_draft` for native streaming — so
  the streaming advantage that motivated Telegram (ADR-0010) is fully available
  in Python.

The one real cost is that frontend (TypeScript) and backend no longer share a
language, so shared types are not free. It is mitigated: FastAPI emits an OpenAPI
schema from the backend, and the frontend's types are generated from it (ADR-0003)
— arguably a cleaner contract than hand-shared types. Not using OpenCode's
generated TypeScript SDK is a second, bounded cost (ADR-0002): the SSE stream is
a handful of lines over `httpx`.

### Decision

Write the backend in **Python**. Concretely:

- **Runtime/tooling:** Python 3.12+, managed with **uv**; **ruff** for lint +
  format.
- **Telegram:** **python-telegram-bot** (long polling for this local,
  no-public-URL deployment, ADR-0007), using `send_message_draft` for streaming.
- **OpenCode client:** a thin **httpx** wrapper over the HTTP API (ADR-0002), no
  generated SDK.
- **Mini App HTTP/WS:** **FastAPI + uvicorn** (serves the Mini App, exposes the
  API, will reverse-proxy the noVNC WebSocket, ADR-0006), with its OpenAPI schema
  as the source for the frontend's generated types (ADR-0003).
- **Frontend:** TypeScript + Vite (ADR-0003), the only fixed layer.

### Consequences

- The repo is polyglot: a Python backend (`apps/backend`, uv) beside a
  TypeScript frontend (`apps/frontend`, Bun/Vite). They do not share a
  toolchain; the contract between them is the generated OpenAPI client.
- We own a small hand-written OpenCode HTTP/SSE client and track OpenCode's
  changes against the `/doc` spec ourselves (ADR-0002).
- The backend ships as a uv-managed app under systemd (ADR-0001) or a container.
- Revisit only if the Mini App's shared-contract surface grows large enough that
  a single language across both layers would clearly win.

---

## ADR-0012: Workspace contexts live in a required `config.yaml`

Status: Accepted Date: 2026-06-05

### Context

One Balam bot drives several projects, each with its own working directory and,
optionally, its own model, thinking effort, and tool-permission profile. That is
structured, multi-field, per-workspace configuration: it reads naturally as a
small mapping but awkwardly as flat environment variables. Secrets and infra
connection already live in `.env` (ADR-0008) and should not be mixed with this
workspace map. The shape is adapted from the existing open-shrimp codebase
(ADR-0011 reference reuse).

### Decision

Define named **workspace contexts** in a `config.yaml` at the repo root (path
overridable with `BALAM_CONFIG_PATH`). Each context bundles:

- `directory` — the working dir the agent acts in (the session's root).
- `description` — a human label shown by `/context`.
- `model` (optional) — `provider/model`, split to `{providerID, modelID}` on the
  OpenCode prompt.
- `effort` (optional) — one of low/medium/high/xhigh/max, sent as the prompt
  `variant`.
- `allowed_tools` / `additional_directories` (optional) — the tool-permission
  profile.

A top-level `default_context` names the context an unbound topic (e.g. General)
uses. The file is **required**: Balam fails fast with one clear message if it is
missing or malformed, and will not boot without at least one context. Each topic
binds to exactly one context for its lifetime (ADR-0009); the binding is
persisted in the topic→session row, and `/context <name>` opens a new topic for a
context. Secrets never go in `config.yaml`.

### Consequences

- Two config surfaces, one rule: secrets and infra in `.env`, the workspace map
  in `config.yaml`. Neither leaks into the other.
- The router resolves a topic's directory/model/effort from its bound context and
  passes them to the OpenCode prompt (ADR-0002). An unbound topic, or a binding to
  a context since removed from the file, falls back to `default_context`.
- `allowed_tools` and `additional_directories` are enforced via a **hybrid**
  model (`balam.permissions` + `balam.approvals`). The *opt-in* half is native:
  pre-approved tools are translated into OpenCode `allow` rules (so they run
  without prompting), `additional_directories` become `external_directory` grants,
  and bare `Edit`/`Write` entries are scoped to the workspace dirs. The *boundary*
  half stays local: reads/edits not pre-approved fall through to the approval
  layer, which auto-approves reads inside `directory` and prompts otherwise.
  Enforcement is split deliberately — OpenCode matches permission patterns against
  the *literal* path (verified live against v1.15.13: a symlink inside the
  workspace pointing out is auto-allowed by a native `read <dir>/**` rule), so the
  symlink-safe `os.path.realpath` boundary must live in Balam, not in a native
  rule. Pattern formats are category-specific and also verified live: file-path
  categories (`read`/`edit`) strip the leading slash and glob with `**`;
  `external_directory` keeps the leading slash with a `/*` glob; `bash` patterns
  are command globs.
- Adding a workspace is a config edit, not a code change.

### Amendment (2026-09-06): `respond_to` — topics where the bot waits to be asked

A context may set `respond_to: mentions` (default `all`). In its topics only a
message *aimed at the bot* becomes a turn: an `@mention` in the text or caption,
a reply to one of the bot's own messages, or a slash command — the same three
gestures Telegram itself delivers to a bot in privacy mode
(`message_text.addresses_bot`). Everything else is dropped in `bot.py` before
any attachment is downloaded, so it never reaches the agent, its session, or a
running turn's follow-up channel. The result is a topic where people talk among
themselves and call the agent in when they want it.

What this is, and what it is deliberately not:

- **Not a trust-boundary change (ADR-0008).** The allowlist filter runs first and
  still decides who is heard at all; someone not on the list is dropped whether
  or not they tag the bot. Letting outsiders tag the bot would hand them the
  owner's agent, credentials and connectors, so that stays out of scope.
- **Context-level, not per-topic.** A topic binds to one context for life
  (ADR-0009), so the policy is stable, needs no store migration, and
  `/context team` or `/new team` opens a mention-only topic. A per-topic toggle
  can come later if flipping an existing topic proves necessary.
- **General is exempt.** A message there opens a new topic, which is already an
  explicit ask, even when `default_context` is mention-only.
- **The agent does not see the chatter.** Its session holds only the tagged
  messages and its own replies, so "summarise what we discussed" cannot work.
  The obvious follow-up is a bounded in-memory buffer of recent allowlisted
  messages handed over on a tag; it is left out until the need is real, and if
  built it must never include messages from people outside the allowlist, which
  would be prompt-injection surface.
- **Mention-only topics keep their name.** They are marked auto-named at
  creation so the first tagged message never renames them, and the greeting
  states the rule for whoever reads it later.
- **The `@handle` is routing, not content.** It is stripped from the prompt
  (`strip_bot_mention`); a bare `@handle` with nothing else gets a one-line hint
  rather than silence.
- **Telegram's privacy mode stays off.** It is bot-wide with no per-topic form
  (`startup_checks.py` still warns when it is on), so the gate lives in Balam.

### Amendment (2026-09-08): `topic_title` — how a context names its topics

An auto-named topic used to be `context: first message`, hardcoded. The prefix
answers "which workspace is this?" when one chat holds topics from fifteen
contexts, but it is pure noise for a chat that only ever uses one. So the format
is now a template, `topic_title`, set at the top level of `config.yaml` (the
default for every context, itself defaulting to `{context}: {summary}`) and
overridable per context. `topic_title: "{summary}"` drops the prefix.

- **Two placeholders only**, `{context}` and `{summary}` (the whitespace-collapsed
  first message, or `message`/`attachment` when there is none). The template is
  validated at load time, so a typo like `{summry}` is a boot error rather than a
  literal brace in every topic name from then on.
- **Rendering stays in one place.** `topics.py:topic_name` renders the template
  and budgets the summary against it, so Telegram's 128-char cap eats the message
  and not the template; a template whose fixed parts alone overflow is still
  clamped. Callers ask `ContextsConfig.topic_title_template(name)` for the
  template rather than assembling a name themselves.
- **Cosmetic only.** Nothing reads the prefix back — a topic's context binding
  lives in the store (ADR-0009), never in its title — so no migration, and
  existing topics keep the names they have. The one thing lost with the prefix is
  that the `/delete` and `/schedule cancel` pickers list topics by title, so rows
  from different contexts look alike; that is the trade the setting exists to make.
- **A promptless `/context <name>` topic is still just `<name>`.** There is no
  message to summarize, so there is no template to render.

---

## ADR-0013: Expose the Mini App through an authenticated Cloudflare tunnel

Status: Accepted Date: 2026-06-07 Amends: ADR-0007

### Context

ADR-0007 keeps every port on `127.0.0.1` and ADR-0007/0006 deferred any public
URL. But a Telegram Mini App only loads inside Telegram's webview from a **public
HTTPS origin**, and `web_app` inline buttons require an HTTPS URL — so the diff
viewer (ADR-0003) cannot be exercised end-to-end inside Telegram while the backend
is localhost-only. ADR-0008 already anticipated this exact surface: "Validate Mini
App `initData` on every request." The boundary exists; it just needs to start
doing its job.

### Decision

Expose **only** the Balam FastAPI server (the Mini App + its `/api`) to the
internet through a **Cloudflare tunnel**, treating Mini App `initData` (ADR-0008)
as the trust boundary. This narrowly amends ADR-0007's "no public URL" for this
one authenticated surface; everything else stays local.

Conditions (all enforced):

- **One ingress only.** The tunnel maps a single hostname → `http://127.0.0.1:3000`
  (the FastAPI server). OpenCode (`:4096`) and the VNC/noVNC ports (ADR-0006) are
  **never** tunneled.
- **`initData` is always required.** Every `/api` request must carry valid Telegram
  `initData` (ADR-0008); there is no auth bypass. The user-ID allowlist still applies.
- **No Cloudflare Access on the hostname.** Access's interactive login cannot run
  inside Telegram's webview; `initData` is the auth, not a second gate.
- **Reduced surface.** `/docs`, `/redoc`, and the HTTP `/openapi.json` route are not
  served; type generation reads the schema in-process (`scripts/dump_openapi.py`),
  not over HTTP, so nothing is lost.
- **Reachable as the Mini App's `BALAM_PUBLIC_URL`.** The bot builds the `/diff`
  `web_app` button from it; with it unset the bot falls back to the local URL.

### Consequences

- The VM opens **no inbound port**: `cloudflared` dials Cloudflare outbound and
  proxies to the localhost socket, so ADR-0007's "don't expose ports / no firewall
  change" stays literally true — what changes is that one authenticated surface is
  reachable *through* Cloudflare.
- The trust boundary is unchanged in kind (ADR-0008): a leaked bot token still
  cannot forge `initData` past the user-ID check; the hostname being known is fine
  because obscurity is not the control.
- Services run under **systemd** (ADR-0001 already runs OpenCode this way): an
  OpenCode unit, the Balam bot+server unit, and the tunnel unit. A quick
  `trycloudflare` tunnel yields an ephemeral hostname, so a small refresh step
  rewrites `BALAM_PUBLIC_URL` and restarts the bot on each tunnel start; a named
  tunnel (stable hostname) removes that step.
- If this ever broadens beyond the single owner, revisit alongside ADR-0007/0008
  (the deployment stops being "local single-user").

---

## ADR-0014: Pluggable agent backend — OpenCode or the Claude Agent SDK

Status: Accepted Date: 2026-06-16

### Context

ADR-0001/0002/0011 made Balam a thin client of a long-lived OpenCode server over
HTTP. That contract leaked into the codebase: the streamer parsed OpenCode SSE
dicts inline, `permissions.py` emitted OpenCode's ruleset wire format, and the
router called the OpenCode client directly. Running Balam on the **Python Claude
Agent SDK** instead (e.g. to use Claude models directly rather than OpenCode's
configured provider) had no seam to slot into.

### Decision

Introduce an `AgentBackend` protocol and a normalized internal event vocabulary
(`balam.agent.events`, adapted from OpenCode's `LLMEvent`), and select the backend
with `AGENT_BACKEND` (`opencode` default, or `claude_sdk`). Two implementations:

- **`OpenCodeBackend`** wraps the existing HTTP/SSE client and translates its
  stream into `AgentEvent`s; session config (ruleset + MCP) is applied eagerly by
  the router at session creation, as before.
- **`ClaudeSdkBackend`** drives the SDK with a fresh, stateless `query(resume=…)`
  per turn — which is what lets model, reasoning effort, and `permission_mode`
  vary per turn (a persistent `ClaudeSDKClient` cannot change effort mid-session).
  Sessions are minted lazily and resume from the SDK's on-disk transcripts.

The streamer, approval keyboard, and question flow consume only `AgentEvent`s and
answer via the backend's reply methods, so they are backend-agnostic.

### Consequences

- **Claude-only in SDK mode.** The SDK runs Claude models, so `AGENT_BACKEND=claude_sdk`
  necessarily switches the model family to Claude; the `provider` half of a
  context's `model` is ignored (a bare Claude id/alias is accepted).
- **Permissions, one intent, two enforcement points.** `build_ruleset` is shipped
  to the OpenCode server; the same ruleset is evaluated **in process** by the SDK
  backend's `can_use_tool` via the ported `evaluate()` (last-match-wins). Tools the
  user pre-approved auto-allow; everything else falls through to Balam's
  symlink-safe directory boundary (`approvals.decide`) and the human keyboard —
  identical policy on both backends.
- **send_file & MCP.** Under OpenCode, `send_file` is a per-topic remote MCP server
  (scope-token URL); under the SDK it is an in-process SDK tool (closure over the
  topic) and context MCP servers are coerced to the SDK's `mcp_servers` shape — no
  HTTP server or token needed.
- **Plan mode.** *Superseded — `/plan` was removed (ADR-0015).* It used
  OpenCode's plan agent and the SDK's `permission_mode="plan"`, surfacing
  `ExitPlanMode` as a Yes/No plan-approval question. Native natural-language
  planning ("plan feature X" in a normal turn) is unaffected and remains
  available on the SDK.
- **Coarser live reasoning on the SDK.** Text streams as deltas, but extended
  thinking is not streamed token-by-token, so the "thinking…" narration is less
  granular than OpenCode's.
- **Different process model.** No agent daemon: the SDK spawns the bundled `claude`
  CLI per turn (auth via `ANTHROPIC_API_KEY` or an already-authenticated CLI), so
  the OpenCode systemd unit is not needed in SDK mode.

---

## ADR-0015: Hold an SDK turn open while its background work runs

Status: Accepted Date: 2026-07-24

### Context

Under ADR-0014 the SDK backend runs one `claude` process per turn and closes its
stdin at the `ResultMessage`. The CLI reads that as wind-down and kills every
background task it owns.

So an agent that starts background subagents, says "I'll report findings as they
land", and ends its turn has its work killed seconds later. Observed live: four
investigation subagents launched, the reply sent at 11:17:01, all four killed at
11:17:04 mid-tool-call with nothing produced and nothing said in the topic.

Two mitigations already existed and neither worked. The system-prompt note only
described the Bash tool's `run_in_background`, while the Agent tool defaults to
backgrounding and has no `setsid` equivalent. The turn-end "still running" notice
read `background_tasks_changed`, which the CLI publishes but filters out of the
SDK transport — dead code that could never fire.

### Decision

**Keep the turn open while background work is live**, instead of ending it at the
first result.

- The live set is rebuilt from the per-task lifecycle messages (`task_started`,
  `task_updated`, `task_notification`), which do reach an SDK client. A terminal
  state may arrive on either of the latter two, so both clear it.
- At a result with work still live, the backend emits `TurnStepFinished` and
  keeps consuming. The streamer commits the answer so far, so anything that
  follows lands as its own message.
- When a background task finishes, the CLI wakes the model by itself and the
  report arrives as an ordinary assistant turn. Delivery is not built here; it
  falls out of not hanging up.
- `_BACKGROUND_HOLD_S` (30 min) caps the hold. At the deadline the turn ends and
  the work stops with it — reported by the turn-end notice, now its only job.

Measured on this VM against CLI 2.1.218: with the client held open past the
result a background task keeps running and the process stays alive; disconnecting
kills it immediately. That is the whole mechanism.

### Consequences

- **Persistence is demand-driven.** A topic holds a CLI process only while it has
  background work, so the ordinary turn costs exactly what it did before. This is
  why there is no session pool: one process is ~200-500 MB here and the store has
  34 topics, so keeping one alive per topic (open-shrimp's model, a flat 30-minute
  idle timeout) would not fit in 23 GB.
- **Model and effort had to become chat-global.** A held turn cannot absorb a
  mid-flight change — the SDK can swap a model on a live client but effort is
  fixed at connect. `/model` and `/effort` are now set from General and apply
  everywhere.
- **Plan mode was removed** rather than carried through the new lifecycle; the
  CLI's native natural-language planning covers it.
- **`_is_foreign_result` still stands.** Resume still happens on a cold topic, and
  the CLI's orphan scan still injects its own prompt there.
- **A cancelled or failed turn kills background work**, as before: both close the
  stream. That is the intended reading of `/cancel`.

---

## ADR-0016: Scheduled prompts are stored, not configured

Status: Accepted Date: 2026-07-31

### Context

One prompt already runs on a timer: the Chaska daily brief, from a cron script
outside this repo. It reaches into Balam's `.env` for the bot token, hand-writes
a `topic_sessions` row to bind a topic, re-implements `topics.open_context_topic`
badly (no rollback when the bind fails) and `markdown.py` worse (a `sed` turning
`**x**` into `<b>x</b>`). It works, and it pins Balam's schema from a file no
test covers.

The machinery to do this properly now exists. `topics.open_context_topic` creates
the topic, binds it, and rolls the topic back if the bind fails. `turns.start_turn`
runs a
turn from a plain `(chat_id, thread_id, TurnJob)` — it takes no `Message`. So a
schedule is `/new <context> <prompt>` on a timer, and the work is mostly wiring.

Two things are not wiring. A turn that starts at 07:30 has **nobody watching**,
and neither the approval keyboard nor the question keyboard has a timeout. And
PTB's `JobQueue` is **in memory**, so unlike cron it does not survive a restart.

### Decision

**Schedules are user data in SQLite, driven by `/schedule`** — not `config.yaml`
entries. Contexts stay in `config.yaml` (ADR-0012) because a directory and a tool
policy are infrastructure. A schedule is created, listed and cancelled from the
phone and edited far more often; putting it in `config.yaml` would mean an SSH
session to stop a 7am message.

- A schedule is a saved `(when, context, prompt)` triple. When it fires it opens
  a **fresh forum topic** bound to that context and runs the prompt there. One
  topic per fire keeps each run's history separate — ADR-0009's reasoning
  applied to time.
- `when` covers `daily HH:MM`, `weekdays HH:MM`, and `<weekday> HH:MM`. All three
  are exactly what PTB's `run_daily` takes, so v1 has no cron parser and no
  APScheduler surface of its own. Raw cron expressions are a later extension via
  `run_custom`.
- Times resolve against a required-with-default **`BALAM_TIMEZONE`**, validated
  at boot. The VM runs UTC and the owner does not; "07:30" meaning 07:30 UTC
  would be a bug generator.

**An unattended turn denies anything past an in-workspace read.** `Verdict` gains
`DENY`, and `decide()` takes `unattended`. Reads inside the workspace still
auto-allow; everything else is refused with a reason the agent can reason about,
and the refusal is posted in the topic so the owner can read what it wanted and
re-run it by hand. Questions are rejected the same way. `unattended` is a
property of the **turn**, not the topic — the owner's reply in the morning's
topic is attended and gets the normal keyboard.

**Missed runs catch up within a bounded window.** At boot, after re-registering
every timer, each enabled schedule's most recent due time is computed; if it is
past, later than `last_run_at`, and within six hours, it runs now and says in the
topic that it is late. The window is what stops a VM that was off for a week from
producing seven topics at boot. `last_run_at` is stamped when the run **starts**,
not when its turn ends, so a crash mid-turn cannot re-fire the whole thing.

### Consequences

- **A second, timer-driven entry point to the agent now exists.** It is
  *internal* — no new external surface, and ADR-0008's Telegram gate still
  governs everything a human sends — but it is the first path that starts a turn
  with no human in the loop. That is exactly what the unattended policy above
  constrains.
- **cron survived Balam being down; this does not.** Catch-up narrows the gap to
  "Balam was down across the due time *and* stayed down more than six hours".
  That is the accepted cost of deleting the cron script.
- **`bot.py` grew again** — since resolved. The `/schedule` handlers first landed
  in `bot.py`, on top of the file that was then the largest in the repo. The
  store, the parser and the fire path went into a new `schedules.py`; the command
  surface has since moved to `commands/schedule.py` in the `commands/` split, and
  `bot.py` is now the plain-message path plus the registrar.
- **`/delete` and `/schedule cancel` share one picker.** `PendingDeletions`
  became `PendingPicks`, a paged multi-select over `(id, label)` pairs, rather
  than growing a second picker idiom.

### Amendment (2026-10-09): headless schedules run with no topic

Some scheduled jobs report somewhere else. Jambo's daily profile sync writes the
trip sheets and one log line, and the 08:00 briefing reports that line, so a
topic of its own every morning is noise. `/schedule daily 07:30 headless
<context> <prompt>` (or `/schedule headless <id>`, back with `/schedule topic
<id>`) sets `schedules.mode` (schema v4) to `headless`.

A headless run resolves a session that belongs to no topic
(`Router.resolve_headless`: nothing stored, no `send_file`) and drives the same
`AgentBackend` a topic turn does, but `balam.headless` consumes the event stream
instead of the streamer. The permission policy is the unattended one,
unchanged: the context's `allowed_tools` pre-approve, an in-workspace read is
allowed, everything else is refused, and questions are rejected. A run is `ok`
only if it finished with no error and **no refusal**, because a refused run did
not do its whole job. Runs are capped at an hour and aborted past it.

**Quiet must not mean silent.** A failed headless run posts one message to
General: the error, what was refused, and the tail of the answer. A successful
one posts nothing, except from `/schedule run <id>`, which reports either way in
the topic it was sent from, since someone is waiting on the test. A run whose
answer starts with `ALERT:` is reported in General too (as an alert, not a
failure), so a health check can finish cleanly and still raise what it found.

**Rejected alternatives.** Writing the crontab (`python-crontab`) or systemd
timers from Balam would let jobs run while Balam is down, but at the cost of a
second copy of every schedule outside SQLite that can drift from it, no catch-up
under cron, and per-job wrapper scripts to get failures back to Telegram. Catch-up
already covers most downtime. A quiet topic deleted after a clean run was also
tried, and dropped: it still flashed a topic each morning and needed turn-level
plumbing that headless runs do not.

### Amendment (2026-10-10): monthly schedules

`when` gains a fourth form, `monthly <day> HH:MM`, where `<day>` is `1`–`28` or
`last`. It maps onto PTB's `run_monthly` the way the other three map onto
`run_daily`, so there is still no cron parser. Days 29–31 are refused rather than
accepted: `run_monthly` *skips* a month without that day, so "monthly 31" would
silently not run five months a year — `last` is the honest spelling of "end of
the month". The day of the month is stored in the existing `schedules.days`
column (`-1` for last), which that kind otherwise leaves empty, so no migration.

### Amendment (2026-11-09): a schedule can name its topics

A scheduled topic was named the way a General message names one, through the
context's `topic_title` template, so its "summary" was the whole prompt. A daily
food-log check opened a topic called `charlie: Food log. Read yesterday's log
(SGT), then reply in two lines…` every morning, and seven of those can't be told
apart in the topic list. `/schedule title <id> <title>` stores a template in
`schedules.title` (schema v6), and each run names its topic from that instead.
`/schedule title <id> clear` goes back to the prompt-based name.

The template has two placeholders: `{context}`, and `{date}`, which is the
occurrence's due time in `BALAM_TIMEZONE`. A bare `{date}` reads `Mon, 9 Nov`,
and `{date:<strftime>}` takes any strftime codes. A late run uses the date it
was **due**, not when it caught up, so a run caught up after midnight isn't
labelled with the next day. The template is checked when it is saved (only bare
known fields, no `{date.year}`-style reaching into the object, and it must not
render blank), so a typo comes back as a reply and never as a failed run at 7am.
The rendered name is cut to Telegram's 128-character limit, and the topic is
marked auto-named so the first turn doesn't rename it.

**Rejected alternative.** A `{date}` placeholder in the context's `topic_title`
would be smaller, but it applies to every topic in that context. A topic opened
by a message in General shouldn't carry a date because a schedule in the same
context wanted one.

### Amendment (2026-12-23): a schedule can keep one topic

A new topic per run suits a brief the owner replies to, but a short daily check
fills the topic list. `/schedule daily 07:30 same <context> <prompt>` (or
`/schedule same <id>`, back with `/schedule topic <id>`) sets `schedules.mode` to
`same`, and every run posts into one topic. A new topic each time stays the
default.

- **One topic, one conversation.** Each run continues the topic's session, so it
  can see earlier runs and the owner's replies to them. The session grows with
  every run; the owner types `/reset` in the topic when it gets too long.
  Starting a fresh session per run was built first and dropped: a shared topic
  whose runs forget each other isn't what the owner expects. Each run opens with
  a line marking where it starts.
- **The topic is the last run's.** `schedules.thread_id` (schema v8) is recorded
  by every run that opens a topic, whatever the mode, so switching an existing
  schedule to `same` carries on in its latest topic. If that topic was deleted,
  the run opens a new one and keeps that.
- **A busy topic makes the run wait.** Reusing a topic means a run can find a turn
  already going there. It queues, and is never folded into the live turn, which
  would run it with an attended turn's permissions. The queue is in memory, so a
  restart while a run waits loses that run.
- **A `{date}` title renames the topic each run**, since it would otherwise keep
  the first run's date. A title without one is only used when the topic is opened,
  so a manual rename survives.

---

## ADR-0017: A held turn stays answerable, and holds are bounded by count

Status: Accepted Date: 2026-08-17 Amends: ADR-0015

### Context

ADR-0015 holds a turn open while its background work runs. A live session
(`9999a2fc-…`, 2026-08-16) exposed three defects in how that hold behaved.

**Messages stalled behind a hold.** `FollowUpChannel.take()` ran in exactly one
place: at a `ResultMessage` boundary. While held, the model has already answered
and no `ResultMessage` is coming, so a message offered into the live turn sat in
the channel until a background task happened to finish. That session held for
14m04s with nothing forwarded. Interactive Claude Code has no such gate — a
prompt typed while background work runs is accepted straight away — so this read
as Balam-specific breakage, and it was.

**An accepted message could be lost.** `offer()` returns `True` while the channel
is open, so the bot reacts 👀 and does *not* queue the message. `close()` only
flipped a flag. A message accepted during a hold that the turn never reached was
dropped silently — on the hold timeout, on the idle-guard timeout, and on turn
error.

**The cap measured the wrong thing.** `_BACKGROUND_HOLD_S` was armed at the first
hold and never disarmed until teardown, so it counted foreground work too. In
that session it was armed at 14:37:59 while the model was working and fired at
15:07:59 — killing a CI watcher started at 14:53:40 after 14 of its 30 minutes.
The agent had been told "background work is capped at 30 minutes", which was not
the rule the runtime implemented.

Behind all three: the cap existed to bound **memory** (a CLI process is
~200-500 MB, the VM has 23 GB), but time is a poor proxy for memory. It cut short
work that was still wanted while doing nothing about several topics holding
processes at once.

### Decision

**1. A hold is interruptible.** While held, the backend also waits on the
follow-up channel (`FollowUpChannel.wait()`) and forwards a message the moment it
lands, instead of waiting for a step boundary that is not coming. `take()` →
`put_nowait()` is one synchronous block, so cancelling that pump when the model
wakes can never strand a message it had already taken. The channel keeps its
single-consumer rule: the pump runs only while held, and ends before the
`ResultMessage` branch can run again.

**2. The hold clock measures waiting, not the turn.** It is disarmed wherever the
model proves it is producing (`note_model_active()`, the same two points that
decide `_is_foreign_result`) and at a folded-in follow-up. Each stretch of actual
waiting gets the full budget; foreground work is never charged to it.

**3. Memory is bounded by count, not by time.** `_MAX_HELD_TURNS` (3) caps how
many topics may wait at once; arming one past the cap ends the longest-idle hold
through the same teardown a timeout uses, so its topic gets the usual turn-end
notice naming what stopped. With the real resource bounded directly,
`_BACKGROUND_HOLD_S` becomes 4 hours — long enough for the CI watch or the slow
build that is the whole point of waiting.

**4. Accepted means recoverable.** `drain()` hands back anything still pending
when a turn ends, and `start_turn` re-resolves each into a job at the *head* of
the topic queue, so it runs next and in the order it was sent. Not after
`/cancel`: the owner stopped that topic on purpose. Each is resolved fresh rather
than copied, so a session minted during the finished turn is the one it runs
against.

**5. `/tasks` reports what is running.** The terminal shows a running background
task in the session; a topic had nowhere to put that, so the only report was the
turn-end notice naming what got *stopped*. The backend publishes each topic's
live set — the same data the hold cap reads — and `/tasks` reads it without
interrupting the turn. Empty on OpenCode, which has no background-task concept.

**Rejected: decoupling the CLI process from the turn.** The bigger fix is a
per-topic session that outlives its turn, so the turn can end while tasks keep
running. It would need a new out-of-turn delivery path to open a Telegram message
for an unsolicited task report, and a new meaning for `/cancel`. It buys a topic
that *looks* idle while it waits; it does not buy anything the four changes above
do not already deliver, since a held turn now answers messages as promptly as an
idle one. Not worth the rewrite until something needs the process to survive a
turn ending for another reason.

### Consequences

- **The system prompt now states the rule the runtime implements** — capped
  while idle, a few topics at a time, `setsid` for anything that must outlive the
  conversation. The old text promised a flat 30 minutes that was never what
  happened.
- **A topic can hold a CLI process for hours.** That is the point, and
  `_MAX_HELD_TURNS` is what makes it affordable. Both constants are module-level
  in `claude_sdk_backend.py`; they are the two dials for this trade.
- **Eviction is visible, not silent.** Ending the longest-idle hold reuses the
  turn-end notice, so that topic is told which tasks stopped rather than simply
  going quiet.
- **`ADR-0015`'s "delivery falls out of not hanging up" still holds.** Nothing
  here changes how a finished task's report reaches the topic; it changes how
  long the turn is willing to wait, and whether it can still hear the owner while
  it does.
- **A held turn is still one turn.** `/cancel` still ends it and its background
  work, and the streamer still commits each step's answer as its own message.

---

## ADR-0018: Integrations are config-driven buttons relayed by Balam

Status: Accepted Date: 2026-10-24

### Context

A service on the same VM (the first is a payments checker) needs to ask the team
something in Telegram with buttons, say "Approve this payment?", and act when
one of them taps. It cannot listen for the tap itself: Telegram gives each bot's
updates to exactly one consumer, by long polling or one webhook, and for this
bot that is Balam. A second bot would split the workspace into two identities
and two allowlists.

Routing the tap through the agent was the other obvious path, and the wrong one.
An Approve that records a payment must run once and exactly as offered. Putting
an LLM turn between the tap and the action adds latency, cost and a way to do
something other than what the button said.

### Decision

**Balam relays, configured in `config.yaml`, with no plugin code.** A block
under `integrations:` names the service: a loopback `url` for taps, a `secret`
that must be a `${VAR}` from `.env`, optional `tappers` (a subset of the
allowlist, checked at boot) and an optional default `topic`. Balam stays the
single consumer of updates and other installs get the same feature by adding a
block.

- **Post.** The service calls `POST /integrations/<name>/messages` on Balam's
  existing loopback server with the secret as a bearer token: text, an optional
  image (sent just above it), buttons as `[{label, action, data}]`, an optional
  topic (made the first time, remembered in SQLite, made again if someone
  deletes it, and never auto-renamed by a first message typed in it). Balam stores `{message_id, integration, text}` and each button,
  and puts only `int:<token>` in the callback data, so `data` is never limited
  by Telegram's 64 bytes. The same call with a `message_id` edits a message
  that integration posted; its old buttons die first. A new post may name an
  `idempotency_key` (1–128 chars, the service's own id for the message): a
  post with a key the integration already used gets the first message back
  instead of a second card, and one still sending is waited for. A service that
  gives up on a slow post (Telegram's flood wait can hold it for a minute) and
  retries therefore never shows the same card twice. The route is out of the
  OpenAPI schema like `/mcp`, and answers 404 to anything that did not come from
  this machine, including requests through the ADR-0013 tunnel.
- **Tap.** The `int:` handler runs the same check as every callback (allowlist
  and chat, ADR-0008), then `tappers`. It then deletes every button row of the
  message in one synchronous SQLite step with no `await` inside, which is what
  makes a second tap impossible however fast it arrives, and edits the message
  to "Working..." with no keyboard. Only then is the tap POSTed to `url` as
  `{action, data, user: {id, name}, message_id}`, with an HMAC-SHA256 of the
  body in `X-Balam-Signature`. The service answers `{text, buttons?, toast?}`
  and Balam puts it on the message. The toast only shows for an answer within
  10 seconds; after that Balam answers the tap blank so Telegram's spinner
  stops, and the edited message alone carries the outcome.
- **Failure restores nothing.** If the service errors, times out (30 seconds)
  or answers something unreadable, the message says so and gets no buttons:
  the service may already have acted, and offering the button again is how a
  payment is recorded twice. The service can put buttons back itself with an
  edit once it knows the state.
- **Delivery runs off the update loop.** PTB handles updates one at a time, so
  the POST runs as a task once "Working..." is showing; a slow service never
  stalls messages to the agent. When Balam stops, it waits up to 10 seconds
  for taps still in flight before the bot goes.

### Consequences

- **A second way into Telegram that is not the agent.** It is local only: the
  `url` must be loopback (checked at load), the post route refuses other peers,
  and the delivery client ignores proxy settings from the environment. Anyone
  who can run code on the VM could already drive the bot token, so this widens
  nothing (no longer true for agents on an instance split per ADR-0019); the secret keeps one local service from posting as another.
- **Taps never reach the agent, and the agent never sees integration messages
  as turns.** Text typed into an integration's topic is still an ordinary
  message, so it reaches the agent like any other topic (bound to
  `default_context`), and starts a session there; only the topic's name is
  kept.
- **The service owns its state.** Balam keeps only what it needs to edit the
  message and spend its buttons; what a button means lives in the service.
- **Later, not now:** remote integration URLs over HTTPS with signed,
  timestamped deliveries and replay protection; free-text replies routed to an
  integration; per-integration rate limits. Each would extend this block rather
  than replace it.

---

## ADR-0019: Balam runs as its own user; agents run as the owner

Status: Proposed Date: 2026-12-11

Amends ADR-0007 (single user), ADR-0014 (the SDK spawns the CLI) and ADR-0018
(integration secrets). Opt-in per instance: an instance without
`BALAM_AGENT_USER` behaves as it does today, apart from the two fixes in
"Part 0", which ship for every mode.

### Context

Balam and the agents it runs share one Linux user (the owner, `foursy` on the
Pi). Agents run with `Bash(*)` pre-approved, so anything Balam can read, an
agent can read too. That covers:

- the bot token and every other value in `.env`. The file is `0600`, but the
  agent is its owner;
- `INBOX_INTEGRATION_SECRET`, which signs taps to onehub (ADR-0018);
- the SQLite store, including the unattended `schedules` rows;
- `config.yaml`, where adding `${TELEGRAM_BOT_TOKEN}` to an `mcp` block makes
  Balam expand the token and hand it to the agent;
- Balam's own code, venv and `uv`. An agent can edit them and wait for the next
  restart.

Some secrets reach the agent without reading any file:

- `scrub_own_settings_from_env()` (PR #39) deletes only variables that are
  `Config` fields.
- systemd exports the whole `.env`, and the SDK spawns the CLI with
  `{**os.environ, **options.env}` (`claude_agent_sdk/_internal/transport/subprocess_cli.py`).
- So every agent turn on `balam@francis` has `INBOX_INTEGRATION_SECRET` and
  `INBOX_TOKEN_CHASKA` in its environment today.
- `balam-opencode.service` loads the whole repo `.env` through
  `EnvironmentFile=`, so in OpenCode mode the bot token is in every tool shell.

Other facts this design has to work around:

- `/home/foursy` is `drwx------`, so another user cannot reach the checkout or
  any workspace.
- The SDK's `ClaudeAgentOptions.user` calls `Popen(user=)`, which needs
  `CAP_SETUID`. An unprivileged service user cannot use it.
- Balam itself acts on agent-controlled files in five places: `send_file`, the
  attachment writer, the `/diff` git runner, the approval directory boundary and
  the browser reaper. Each one either breaks or becomes a confused deputy once
  Balam runs as a different user.
- foursy is in `docker` (root-equivalent), `sudo` and `adm`. Raspberry Pi OS
  usually also ships `/etc/sudoers.d/010_pi-nopasswd`. While any of this stays
  true, an agent can become root, and no user split protects anything.

### Decision

**Each Balam instance runs as its own system user. Agents keep running as the
owner, unchanged. Balam crosses to the owner only through one root-owned helper
that sudo runs as the owner, with a fixed set of subcommands.**

- The service user is `balam` for the primary (`balam.service`, profile `main`)
  and `balam-<name>` for an extra instance (`balam@<name>.service`, profile
  `<name>`). Every service user is in group `balam-svc`.
- The agent side does not change: the owner user, its workspaces,
  `~/.claude-<name>`, gh, ssh and the other logins all stay where they are.
- The helper is `/usr/local/libexec/balam-agent`. It is the only thing the
  sudoers rule allows. It starts the Claude CLI, and it also performs every file
  or process operation Balam needs on the agent side, so those run with exactly
  the agent's own permissions.
- Balam never opens, stats, resolves or signals an agent-side path or process
  itself in this mode.

#### Part 0: fixes that ship for every mode (separate commits, first)

These are the only default-mode behaviour changes. Each is a fix for a leak or
for a check that fails open, and each can be shipped and reverted on its own.

1. **The scrub covers every `.env` key, not just `Config` fields.**
   - `scrub_own_settings_from_env()` becomes `scrub_agent_env()`. It deletes
     from `os.environ`:
     - every `Config` field (as today);
     - every key named in the files listed in a new Config field
       `BALAM_ENV_FILES` (colon-separated absolute paths; default
       `<repo>/.env:<repo>/deploy/balam.env`, which are the unit's
       `EnvironmentFile=` paths today), read with `dotenv.dotenv_values`
       (python-dotenv already comes with pydantic-settings). The split-mode
       drop-in sets it to `/etc/balam/<p>/balam.env:/etc/balam/<p>/public.env`;
       without it the scrub would read the now-absent repo `.env` and remove
       nothing;
     - every variable a `${VAR}` in `config.yaml` references. `contexts.py`
       records the names in `ContextsConfig.referenced_env` as `_expand_env`
       sees them.
   - It keeps these names even when a file lists them or `config.yaml`
     references them: `PATH`, `HOME`, `GOPATH`,
     `CLAUDE_CONFIG_DIR`, `GH_CONFIG_DIR`, `LANG`, `LC_*`, `TZ`, `HTTP_PROXY`,
     `HTTPS_PROXY`, `NO_PROXY` and the lower-case proxy names.
   - New Config field `BALAM_AGENT_ENV_PASSTHROUGH` (str, default `""`): a
     comma-separated list of `.env` names the agent is meant to inherit. Each
     name must match `^[A-Za-z_][A-Za-z0-9_]*$`. A name that is also an
     integration secret's variable is a `ConfigError`. In split mode it is
     rejected, because agent variables go in the agent profile.
   - It is called at the same place (`app.py`, after `load_config` and
     `load_contexts`) and logs the removed names, never the values.
   - Effect: `env | grep INBOX` in a topic prints nothing. The token still
     reaches the agent on purpose, through `--mcp-config`.
2. **The approval boundary fails closed.**
   - `approvals.is_within` uses non-strict `os.path.realpath`. When a component
     cannot be `lstat`ed (EACCES), that keeps the literal name, so a symlink can
     look like it is inside a directory when it is not.
   - Replace it with `resolve_fail_closed(path) -> str | None`, which lives in
     `agent_helper.py` so the helper and Balam share it:
     - Resolve the longest existing prefix with `realpath(strict=True)`.
     - Append the remaining components only if none of them is `..`. A path
       whose tail does not exist yet, such as a new file for Edit, still
       resolves.
     - Return `None` on any `OSError`, or if the tail has `..`.
   - `None` never counts as inside a directory. The request then falls to ASK,
     or to DENY in unattended runs (ADR-0016), as an outside path does today.

#### Config surface (split mode)

All new fields go on `Config` (`config.py`). Because they are `Config` fields,
the scrub removes them from `os.environ`, so Balam passes the one value the
launcher needs through `options.env`.

| Field | Type, default | Validation (at `load_config` unless noted) |
| --- | --- | --- |
| `BALAM_AGENT_USER` | `str \| None`, unset | Unset means today's single-user behaviour. Must match `^[a-z_][a-z0-9_-]{0,31}$`. Boot preflight: the user must exist (`pwd.getpwnam`), must not be the user Balam runs as, and Balam must not run as root (euid 0). |
| `BALAM_AGENT_HELPER` | `str`, `/usr/local/libexec/balam-agent` | Absolute. Preflight: a regular file owned by root, mode with no group or other write bit, and every parent directory owned by root and not group- or other-writable. |
| `BALAM_AGENT_LAUNCHER` | `str`, `/usr/local/libexec/balam-agent-claude` | Same checks as the helper. Used as the SDK's `cli_path`. |
| `BALAM_AGENT_ENV_PASSTHROUGH` | `str`, `""` | Part 0. A `ConfigError` when `BALAM_AGENT_USER` is set. |
| `BALAM_ENV_FILES` | `str`, `<repo>/.env:<repo>/deploy/balam.env` | Part 0. Absolute paths. In split mode it must not name a path under the agent user's home. |

Other rules when `BALAM_AGENT_USER` is set:

- `CLAUDE_SDK_CLI_PATH` set is a `ConfigError`: "moves to
  /etc/balam/agent/<profile>.env as BALAM_AGENT_CLI".
- `ANTHROPIC_API_KEY` set in Balam is a `ConfigError`. API credentials stay on
  the owner's side, in the agent profile or the CLI's own login.
- Balam sets `os.environ["CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK"] = "1"`, so each
  turn makes one sudo call instead of two (the SDK otherwise runs `<cli> -v`
  first).
- `BALAM_INSTANCE`, the browser-reaper tag, is set by the helper to
  `profile:<profile>` and no longer comes from the database path. Balam does not
  send it.
- Works with `AGENT_BACKEND=claude_sdk` and `opencode`. In OpenCode mode nothing
  is spawned across the boundary, but `send_file`, `/diff` and the approval
  boundary still go through the helper.

**Boot preflight** (`agent_host.preflight()`, called from `app.py` before the
bot starts). Any failure exits with a `ConfigError`-style list. Running with a
half-working split is worse than not starting.

1. The `BALAM_AGENT_USER` checks and the helper and launcher ownership checks
   above.
2. **Self-integrity.** None of the following may be writable by the agent uid,
   where writable means owned by the uid, group-writable with a group the agent
   is in, or world-writable. Every parent directory up to `/` is checked too.
   - `Path(balam.__file__).parent` (the code);
   - `sys.prefix` (the venv) and `sys.base_prefix` (the interpreter the venv
     links to, e.g. `/opt/uv/python/...`);
   - the Mini App `dist`;
   - `config_path`;
   - every file in `BALAM_ENV_FILES` that exists;
   - the directory of `db_path`;
   - every directory on Balam's own `PATH` (a planted binary there runs as
     the service user).
3. **`selftest`.** Run `balam-agent selftest` through sudo. It must report:
   - `user` equal to `BALAM_AGENT_USER`;
   - `profile` equal to the one derived from Balam's own username;
   - `env_names` that are a subset of the profile keys plus the per-turn
     allowlist;
   - `cli` that is executable;
   - `cgroup` (its `/proc/self/cgroup`) equal to Balam's own. If it differs, the
     agent would escape `MemoryMax` and stop-kill.
4. **Warning, not refusal.** If the agent user is in `docker`, `sudo`, `wheel`,
   `lxd` or `adm`, log a WARNING: "privilege separation is not effective: agent
   user <u> is in group <g>". The installer is the hard gate (see below).

#### The launch mechanism

Three files. Two are installed by root from the root-owned checkout; the third
is the sudoers rule.

**1. Launcher shim:** `/usr/local/libexec/balam-agent-claude`.
- Source: `deploy/privsep/balam-agent-claude`. Installed `root:root 0755`, run
  as the service user, and set as the SDK's `cli_path`.
- Python, stdlib only, shebang `#!/usr/bin/python3 -I`.
- `main(argv, environ, execve=os.execve)` so tests can pass a fake `execve`:
  1. Read `BALAM_AGENT_USER` from `environ`. Exit 64 unless it matches the
     regex above.
  2. Read `BALAM_AGENT_HELPER` from `environ`, with the same default.
  3. Copy argv. If it contains `--mcp-config <value>` or `--mcp-config=<value>`,
     move `<value>` into `env["BALAM_AGENT_MCP_CONFIG"]` and replace it in argv
     with the literal `@balam-env`. This keeps MCP secrets out of sudo's argv,
     the auth log and `/proc/*/cmdline`. Those are world-readable because `/proc`
     has no `hidepid`.
  4. `os.setpgid(0, 0)`, so sudo and the agent get their own process group.
     Without it they share Balam's group (the SDK starts no new session), and
     sudo's no-pty path ignores a user-sent signal whose sender is in sudo's
     own process group, so the SDK's `terminate()` would never be relayed.
  5. `execve("/usr/bin/sudo", ["/usr/bin/sudo", "-n", "-u", user, "--", helper,
     "run-claude", *args], env)`. Using `exec` makes the SDK's child pid sudo
     itself.

**2. Helper:** `/usr/local/libexec/balam-agent`.
- Source: `apps/backend/src/balam/agent_helper.py`, so it is versioned and
  tested with Balam. Installed `root:root 0755` by copying it.
- Python, shebang `#!/usr/bin/python3 -I` (ignores `PYTHON*` variables and the
  user site).
- **It imports only the standard library.** A test enforces this. Balam imports
  shared pieces from it (`resolve_fail_closed`, size caps, framing), never the
  other way round.

Common steps for every subcommand:

1. Refuse if `os.getuid() == 0`.
2. Derive the profile from `SUDO_USER`, never from argv:
   - `balam` gives `main`, and `balam-<name>` gives `<name>`. Anything else
     exits 77.
   - `<name>` must match `^[a-z][a-z0-9-]{0,20}$`.
   - `pwd.getpwnam(SUDO_USER).pw_uid` must equal `int(SUDO_UID)`.
3. Load `/etc/balam/agent/<profile>.env`:
   - It must be a regular file owned by root with no group- or other-write
     bit (its group is the owner, see the ownership table), in a root-owned
     `0755` directory.
   - Format: `KEY=VALUE` lines, `#` comments, no quoting or expansion. Keys
     match `^[A-Z_][A-Z0-9_]*$`.
   - Required keys: `HOME`, `PATH`, `BALAM_AGENT_CLI`, which is the absolute path
     of the owner's `claude`, e.g. `/home/foursy/.local/bin/claude`.
   - Reserved, rejected if present: `BALAM_TOPIC`, `BALAM_INSTANCE`,
     `BALAM_AGENT_CWD`, `BALAM_AGENT_TURN`, `BALAM_AGENT_MCP_CONFIG`.
4. Build the child environment from nothing:
   - `USER`, `LOGNAME` and `SHELL` from `pwd.getpwuid(os.getuid())`;
   - then the profile keys, except `BALAM_AGENT_CLI`;
   - then, for `run-claude` only, the per-turn allowlist copied from its own
     environment: `BALAM_TOPIC`, `CLAUDE_CODE_ENTRYPOINT`,
     `CLAUDE_AGENT_SDK_VERSION`, `CLAUDE_CODE_ARTIFACT` and `BALAM_AGENT_TURN`;
   - then `BALAM_INSTANCE=profile:<profile>`.

   Nothing else crosses. The helper also calls `os.umask(0o022)` (or the
   profile's `UMASK` key, if set). sudo's default is the union of the caller's
   umask and sudoers' `022`, so without this every agent would inherit the
   service unit's `UMask=0077` and create `0600` files where it creates `0644`
   today.
5. Every subcommand except `run-claude` sets `signal.alarm(<timeout>)` on itself
   and prints JSON on stdout. On error it exits 1 with
   `{"error": "<code>", "message": "..."}`.

| Subcommand | Args, stdin | Output | Timeout (helper, and Balam's `wait_for`) |
| --- | --- | --- | --- |
| `run-claude` | claude argv; stdin and stdout are the SDK's stream-json pipes | passthrough | none (lives as long as the turn) |
| `selftest` | none | `{user, uid, profile, instance, cli, env_names, cgroup}` | 10 s |
| `read-file` | `<abs path>` | one JSON line `{"size": N}` then N raw bytes | 60 s |
| `put-attachments` | `<workspace>`; stdin: JSON line `{"files":[{"name","size"}...]}` then the bytes, concatenated | `{"batch": "<dir>", "paths": [str or null, ...]}` | 60 s |
| `git-diff` | `<directory>` | `{"staged": str, "unstaged": str, "untracked": str}` or error `not_a_repo` | 30 s |
| `realpath` | `<path>...` (at most 64) | `[{"path": str} or {"error": str}, ...]` | 5 s |
| `list-browsers` | none | `["<topic tag>", ...]` for live `cliDaemon.js` processes of this profile | 10 s |
| `reap-browsers` | `<topic tag>...` | `{"closed": [tags]}` | 15 s |
| `kill-turn` | `<turn token>` | `{"signalled": n}` | 15 s |

**`run-claude`, in order:**

1. Do the common steps.
2. If argv is exactly `["-v"]` or `["--version"]`, skip steps 3 and 4.
3. **Working directory.**
   - `BALAM_AGENT_CWD` is required and must be absolute.
   - `os.chdir()` to it, as the owner. On failure, write
     `balam-agent: cannot enter <dir>: <err>` to stderr (which goes to the
     journal) and exit 70.
   - Set `PWD`.
4. **MCP config.**
   - If `BALAM_AGENT_MCP_CONFIG` is set, it must parse as a JSON object with
     `mcpServers`.
   - Write it to `os.memfd_create("balam-mcp", 0)`, which is inheritable, and
     seek to 0.
   - Replace the argv value `@balam-env` with `/proc/self/fd/<n>`.
   - A `--mcp-config` whose value is anything other than `@balam-env` exits 65.
     This stops secrets on argv from creeping back in.
   - `BALAM_AGENT_MCP_CONFIG` is not passed on to the child.
   - **Fallback**, if verification step V4 shows the CLI rejects `/proc/self/fd`
     paths: write the JSON with `O_CREAT|O_EXCL|O_NOFOLLOW`, mode `0600`, to
     `~/.cache/balam-agent/mcp-<turn token>.json`, pass that path, and at each
     start delete files there older than one day.
5. **Orphan protection.**
   - No `setsid()`: process-group layout stays as today, apart from the
     launcher's own group (launcher step 4).
   - `prctl(PR_SET_PDEATHSIG, SIGKILL)` through `ctypes`. It survives `execve`
     of a non-setuid binary.
   - Then, if `os.getppid() == 1`, exit at once, because the parent is already
     gone.
6. `os.execve(BALAM_AGENT_CLI, [BALAM_AGENT_CLI, *argv], env)`.

**Other subcommands (design constraints the implementation must keep):**

- **`read-file`**
  - `open(path, O_RDONLY|O_NOCTTY|O_NONBLOCK)`, then `fstat` the descriptor.
  - Reject anything that is not a regular file (`not_regular`). That covers
    FIFOs, devices and directories, and closes the `isfile` race.
  - Empty gives `empty`; more than 50 MB gives `too_large`; a missing file gives
    `not_found`; EACCES gives `permission`.
  - It reads exactly the size reported by `fstat`.
- **`put-attachments`**
  - `realpath(strict=True)` the workspace. It must be a directory. Ownership is
    not checked: the helper writes with the owner's permissions, so the kernel
    decides, as it does for Balam today (a group-writable workspace owned by
    someone else keeps working).
  - Walk `<ws>/.balam/attachments/<stamp>-<6 hex>` with `openat` and
    `O_DIRECTORY|O_NOFOLLOW` at every step, creating missing directories with
    `mkdirat`.
  - Names must match `^[^/\x00]{1,255}$` and must not be `.` or `..`. Balam
    keeps running `safe_filename` before sending.
  - Create files with `O_CREAT|O_EXCL|O_NOFOLLOW`.
  - Write `.balam/.gitignore` with `O_NOFOLLOW|O_CREAT|O_TRUNC`. If that fails
    (for example ELOOP), skip it and say so in the output.
  - Prune batches older than 14 days with `shutil.rmtree(..., dir_fd=)`, which
    resists symlink attacks.
  - At most 20 files and 50 MB per file.
- **`git-diff`** runs the same commands as `git_diff.get_hunks`:
  - `rev-parse --git-dir`, `diff`, `diff --cached` and
    `ls-files --others --exclude-standard`;
  - binary and over-1 MB sniffing, with the same synthetic headers;
  - `diff --no-index` for each untracked file, at most 16 at once.

  It uses the profile environment and caps the output at 20 MB. Balam runs
  `parse_diff` on each field and keeps today's ordering (staged, unstaged,
  untracked). Malicious `.git/config` (`core.fsmonitor`, `diff.external`,
  textconv) can now only run code as the owner, which is no escalation.
- **`realpath`** applies `resolve_fail_closed` to each path.
- **`list-browsers` and `reap-browsers`**
  - Scan `/proc` for this uid's processes whose cmdline contains
    `cliDaemon.js` and whose environment has
    `BALAM_INSTANCE=profile:<profile>`. The value comes from `SUDO_USER` and is
    never trusted from Balam.
  - For each match, check the topic tag, then `pidfd_open`, check it again, and
    `pidfd_send_signal` SIGTERM. Send SIGKILL after 5 s.
  - PIDs never cross the boundary, so there is no PID-reuse race.
- **`kill-turn <token>`**
  - Token: 32 hex characters.
  - Match only the turn's CLI process: this uid's processes whose environment
    has `BALAM_AGENT_TURN=<token>` and this profile's `BALAM_INSTANCE`, **and**
    whose `/proc/<pid>/exe` (less a ` (deleted)` suffix) is the CLI it was
    started as. `run-claude` execs the resolved `BALAM_AGENT_CLI` and records
    that path as `BALAM_AGENT_CLI_EXE`, because the native CLI re-points its
    symlink when it updates itself, mid-turn included; what `BALAM_AGENT_CLI`
    resolves to now also matches.
  - Send it SIGTERM through a pidfd (re-checked after `pidfd_open`). Wait up to
    5 s, then SIGKILL.
  - It never signals other processes carrying the token, and never uses
    `killpg`. Every descendant of the CLI inherits the token, including the
    services the system prompt tells the agent to detach with
    `setsid nohup ... &` and the browser's `cliDaemon.js`; both must outlive
    the turn, exactly as they outlive today's SIGTERM to the CLI. The CLI
    cleans up its own tool shells on SIGTERM, as today.
  - Running it twice does no harm.

**3. Sudoers drop-in:** `/etc/sudoers.d/balam-agent`.
- Rendered from `deploy/privsep/sudoers.in`, with `@AGENT_USER@` as the owner.
- The file name has no dot, or sudo ignores it. Mode `0440 root:root`.
- Check it with `visudo -cf` before installing and with `visudo -c` after.

```
# Balam privilege separation (ADR-0019). Service users (group balam-svc) may run
# exactly one root-owned helper as the owner, with no password and no tty.
Cmnd_Alias BALAM_AGENT = /usr/local/libexec/balam-agent
Defaults!BALAM_AGENT env_reset, !use_pty, !log_output, !log_allowed, !lecture, !setenv
Defaults!BALAM_AGENT env_keep = "BALAM_TOPIC BALAM_AGENT_CWD BALAM_AGENT_TURN BALAM_AGENT_MCP_CONFIG CLAUDE_CODE_ENTRYPOINT CLAUDE_AGENT_SDK_VERSION CLAUDE_CODE_ARTIFACT"
%balam-svc ALL=(@AGENT_USER@) NOPASSWD: BALAM_AGENT
```

- `env_keep =`, not `+=`, replaces Debian's default keep list.
- sudo's `env_reset` and the helper's own rebuild are two independent
  allowlists. Either one alone stops the `.env` secrets.
- `!log_allowed` (sudo 1.8.29 and later, so 1.9.16 has it) stops each call's
  argv from being logged: the appended system prompt on every turn and every
  `realpath`/`read-file` path on every tool check, which would otherwise flood
  the journal the owner can read through `adm`. If `visudo -cf` rejects it,
  the installer fails before anything is installed. `pam_unix`'s
  session-open/close lines still appear, two per call.
- `!setenv` (the default, stated) means the service user cannot pass
  `sudo VAR=...` or `--preserve-env=` for anything outside `env_keep`, so
  `LD_PRELOAD`, `PYTHON*` and the like never reach the helper. The
  `env_keep` names are all values the helper validates or forwards as data.
- sudo's `secure_path` does not matter: the command is an absolute path and
  the helper sets `PATH` from the profile.
- `pam_session` stays at its default (on). That keeps sudo as a parent process
  that relays SIGTERM. The design does not depend on this (see cancellation).

**Balam side (`agent/claude_sdk_backend.py::_options`, split mode only):**

- `cwd=None`: no `Popen(cwd=)` into a directory the service user cannot enter.
- `cli_path=BALAM_AGENT_LAUNCHER`.
- `env={"BALAM_AGENT_USER": ..., "BALAM_AGENT_HELPER": ...,
  "BALAM_AGENT_CWD": turn.directory, "BALAM_AGENT_TURN": secrets.token_hex(16),
  "BALAM_TOPIC": ..., "CLAUDE_CODE_ARTIFACT": "1"}`. There is no
  `ANTHROPIC_API_KEY` and no `BALAM_INSTANCE`.
- `add_dirs`, `mcp_servers`, `resume`, `model`, `effort`, `allowed_tools`,
  `setting_sources` and the system prompt are unchanged. The CLI reads
  `CLAUDE_CONFIG_DIR` and transcripts itself, as the owner.
- The in-process `balam` MCP server (`send_file`) and `can_use_tool` still work.
  They are control messages on the stdio pipes, which pass through sudo
  unchanged with no pty. Held turns (ADR-0015/0017) need only stdin to stay open
  and then close, so they are unaffected.

**Cancellation, signals and process groups:**

- **Normal end.** The SDK's `transport.close()` closes stdin and waits 5 s. The
  CLI exits on EOF, as it does today. This is the main teardown path, and it
  needs no signal across users.
- **`terminate()` and `kill()`** go to the SDK's direct child: sudo if sudo
  stays a parent, or the helper running as the owner if sudo execs directly. The
  call may succeed (sudo relays SIGTERM, which needs the launcher's own process
  group), succeed but be silently dropped by sudo, or raise `PermissionError`.
  Balam already swallows errors from `stream.aclose()`. In split mode it logs
  them at INFO, not DEBUG.
- **Backstop, timed to match today.** The SDK's `close()` sends SIGTERM 5 s
  after closing stdin and SIGKILL 5 s later. A SIGKILL to sudo is never relayed,
  and `PR_SET_PDEATHSIG` then SIGKILLs the CLI, so a backstop that only ran
  *after* `stream.aclose()` would always come too late and turn every
  cancellation into a SIGKILL with orphaned tool shells. So whenever a turn is
  cut short, Balam starts `host.kill_turn(token)` **concurrently** with the
  SDK's teardown, delayed 4 s (just before the SDK's own SIGTERM), and cancels
  it if the teardown finishes first. It starts in `run_turn`'s `finally`,
  *before* the driver is cancelled: the SDK's `query()` is an async generator,
  so a cancel delivered while the driver waits on it unwinds through the SDK's
  own `finally` (`query.close()`) before the driver's `finally` runs, and a
  backstop started there would always come after the close. Cut short covers
  `/cancel`, idle-guard or hold eviction, and the consumer closing the stream
  early; a turn that ended on its own after a `ResultMessage` is clean. An SDK
  exception surfaces only after the generator has closed the CLI itself, so it
  gets no backstop.
  `kill-turn` finds the CLI by its token and executable, never by pid.
- **SIGKILL to sudo** cannot be relayed. `PR_SET_PDEATHSIG` kills the CLI when
  its parent dies. Its tool shells are then orphaned, as they are today when
  the SDK's SIGKILL reaches the CLI directly; `systemctl stop` still reaps them
  through the cgroup.
- **cgroup.** `/etc/pam.d/sudo` uses `common-session-noninteractive`, which has
  no `pam_systemd`, so the agent stays in the `balam@<name>` cgroup.
  `MemoryMax=75%`, `OOMPolicy=continue` and `systemctl stop` (which kills the
  whole cgroup as root) all still apply. The preflight `cgroup` check enforces
  this.
- SIGINT and `interrupt` are not used today and are not added.

#### Every touchpoint and its handling

Balam gets one seam, `balam/agent_host.py`:

- `AgentHost` is a protocol with these methods: `read_file(path) -> bytes`,
  `put_attachments(workspace, files) -> list[str | None]`,
  `git_diff(directory) -> DiffTexts`,
  `resolve_paths(paths) -> dict[str, str | None]`, `list_browsers()`,
  `reap_browsers(tags)` and `kill_turn(token)`.
- `LocalHost` is today's in-process code, unchanged. It is used when
  `BALAM_AGENT_USER` is unset.
- `HelperHost(user, helper, runner)` calls the helper through
  `asyncio.create_subprocess_exec("/usr/bin/sudo", "-n", "-u", user, "--",
  helper, sub, *args)` with `env={"PATH": "/usr/bin:/bin"}`.
  - stderr is captured, and up to 2 KB of it is logged on failure.
  - **Helper output is agent-controlled input.** The helper runs as the
    owner, so any agent can ptrace it (no Yama) or race it and write what it
    likes to the pipe. Balam enforces every size cap itself while reading
    (it never trusts the helper's own cap or the `size` header beyond the
    cap), kills the call on timeout, and parses JSON defensively. A forged
    answer can only claim what the agent could do anyway (send a file it can
    read, mark a path inside a workspace it can already write through
    `Bash(*)`), never reach Balam's files.
  - `sudo -n` failing ("a password is required") raises `HelperUnavailable`.
  - `runner` can be injected for tests.
- `app.py` builds the host once and passes it to the backend, `agent_tools`,
  `server`, the streamer, `headless` and the reaper.

| Touchpoint (file) | Today | Split-mode handling |
| --- | --- | --- |
| Spawn the CLI (`agent/claude_sdk_backend.py:328-422`) | `Popen` as the owner, `cwd=` the workspace, environment = all of `os.environ` | Launcher, sudo, `run-claude` as above. `cwd` reaches the CLI through `BALAM_AGENT_CWD`; the environment is built from an allowlist. |
| `send_file` (`agent_tools.py:118-179`; SDK in-process tool and OpenCode `/mcp/<token>`) | Balam opens any path the agent names | `host.read_file(path)`, then Balam uploads from `BytesIO`, guessing the mime type from the path. The `.md` preview decodes the same bytes. Errors map to today's messages; `permission` reads "File not readable by the agent user". Balam no longer stats or opens the path, so the agent can send only what it can read itself, and Balam's `.env` and SQLite are out of reach. |
| Attachments (`attachments.py:285-334`, called at `claude_sdk_backend.py:767`) | Balam writes `<ws>/.balam/attachments`, rewrites `.gitignore` and prunes | `save_attachments` takes the host. Split mode calls `put-attachments`. Same layout and the same paths given to the agent; the files are owned by the owner, as today. If the helper fails, attachments pass through inline-only (as on an OSError today), and Balam now also tells the topic "attachments could not be saved to the workspace". |
| `/diff` (`git_diff.py:258-400`, `server.py:119-135`) | `git` runs as Balam, with Balam's environment, in an agent-controlled repo | `get_hunks(directory, host)`. Split mode runs `git-diff` and `parse_diff` on the three fields; `not_a_repo` maps to `NotAGitRepo`, which is the 422 today. The directory is the context's, from Balam-owned `config.yaml`. |
| Approval boundary (`approvals.py:66-83`; `streamer.py:689`, `headless.py:110`) | Non-strict `realpath`, run as Balam | Part 0 makes it fail closed. `decide()` gains `resolve: Callable[[str], str \| None]`. `streamer` and `headless` first `await host.resolve_paths(targets + allowed_dirs)` and pass a lookup into `decide`; `allowed_dirs` are resolved once per turn and cached. A helper error or timeout gives `None` for those paths, so ASK (or DENY when unattended). |
| Browser reaper (`browser_reaper.py:77-141`) | Reads `/proc/<pid>/environ` and calls `os.kill` | Balam keeps the idle decision, since only it knows which topics are running. It calls `list-browsers`, then `reap-browsers <idle tags>`. `find_agent_browsers` and `close_browser` remain in `LocalHost`. |
| Cancellation (`turns.py:514`, `claude_sdk_backend.py:959-1001`) | SIGTERM, then SIGKILL, to the direct child | As above: stdin EOF, then sudo's relay, then `kill-turn` and `PDEATHSIG`. |
| OpenCode (`deploy/balam-opencode.service.in`, `opencode.py`) | Separate unit as the owner, with `EnvironmentFile=` the whole repo `.env` | It stays `User=<owner>`. A drop-in resets `EnvironmentFile=` to `/etc/balam/main/opencode.env` (`root:<owner> 0640`), which holds only `OPENCODE_SERVER_USERNAME` and `OPENCODE_SERVER_PASSWORD`. Balam keeps reaching it over loopback HTTP. |
| VNC and noVNC (`vnc.py`) | Loopback TCP to `:5900` | No change, because TCP works across users. |
| Voice (`voice.py`) | Model cache in `$HOME` | `HOME=/var/lib/balam/<profile>`. The weights download once more. |
| Schedules and headless runs | Same spawn path and boundary | Covered by the spawn and approval rows above. |
| Content store, `topics`, `router`, startup checks | In memory, or the Telegram API only | No change. |
| CLI transcripts, `~/.claude*`, `session_exists` | Balam never reads them | No change. |
| Loopback HTTP from the agent (`/api`, `/mcp/<token>`, `/integrations`) | Gated by secrets the agent could read | Unchanged code. Now safe, because the secrets no longer reach the agent. |

#### File ownership and modes

`<owner>` is the agent user (`foursy`) and `<p>` is the profile (`main`,
`francis`). `<svc>` is `balam` for `main` and `balam-<p>` otherwise.

| Path | Owner:group, mode | Notes |
| --- | --- | --- |
| `/opt/balam/<p>/` (checkout, `apps/backend/.venv`, `apps/frontend/dist`) | `root:root`, dirs `0755`, files `0644` (`0755` for executables) | A root-only clone of origin at a reviewed commit, not the dev checkout. The venv is editable (`uv sync`, **without** `--no-editable`), because `config.py` and `server.py` find the repo root from `__file__`. |
| `/opt/uv/python/` (Python used by the venv) | `root:root 0755` | `UV_PYTHON_INSTALL_DIR`, so the venv does not point into `/root`. Or use the system `python3`. |
| `/usr/local/bin/uv`, `/usr/local/bin/bun` | `root:root 0755` | Fresh installs used only at install time, not copies from `~<owner>`. |
| `/etc/balam/` | `root:root 0755` | |
| `/etc/balam/<p>/` | `root:<svc> 0750` | |
| `/etc/balam/<p>/balam.env` (the old `.env`) | `root:<svc> 0640` | The installer refuses `BALAM_AGENT_*`, `BALAM_CONFIG_PATH`, `BALAM_DB_PATH`, `BALAM_ENV_FILES`, `CLAUDE_SDK_CLI_PATH`, `ANTHROPIC_API_KEY`, `CLAUDE_CONFIG_DIR` and `GH_CONFIG_DIR` here, because `EnvironmentFile=` beats `Environment=`. |
| `/etc/balam/<p>/public.env` (the old `deploy/balam.env`) | `root:<svc> 0640` | |
| `/etc/balam/<p>/config.yaml` | `root:<svc> 0640` | Edited by the admin with `sudoedit`. |
| `/etc/balam/main/opencode.env` (OpenCode mode only) | `root:<owner> 0640` | |
| `/etc/balam/agent/` | `root:root 0755` | |
| `/etc/balam/agent/<p>.env` | `root:<owner> 0640` | `HOME`, `PATH` (today's rendered toolchain PATH), `GOPATH`, `CLAUDE_CONFIG_DIR`, `GH_CONFIG_DIR`, `BALAM_AGENT_CLI`, optionally `LANG`, `TZ`, proxies and `ANTHROPIC_API_KEY`. These are the agent's own values, so the agent reading them is fine. |
| `/var/lib/balam/` | `root:root 0755` | |
| `/var/lib/balam/<p>/` (`StateDirectory`, the service user's `HOME`) | `<svc>:<svc> 0700` | `balam.sqlite` plus `-wal` and `-shm` at `0600` (`UMask=0077`), and the faster-whisper cache. |
| `/usr/local/libexec/balam-agent`, `/usr/local/libexec/balam-agent-claude` | `root:root 0755` | |
| `/etc/sudoers.d/balam-agent` | `root:root 0440` | |
| `/etc/systemd/system/<unit>.d/privsep.conf` | `root:root 0644` | |
| `/etc/cloudflared/<p>.json` (tunnel credentials) | `<svc>:<svc> 0600` | Moved out of `~<owner>/.cloudflared`. |
| Logs | journald | No files. The owner can still read them while it is in `adm`. |
| `/home/<owner>` and all workspaces, `~/.claude-<p>`, `~/.config/gh-<p>`, `<ws>/.balam/attachments` | `<owner>`, unchanged (home `0700`) | No ACL or group access for the service user: Balam reaches them only through the helper. |
| Old dev checkout (e.g. `~/shared/balam-francis`) | `<owner>`, unchanged | It stays an agent workspace. Its `.env`, `.env.bak*` and `balam.sqlite*` are shredded after cutover. |

#### systemd

The base templates (`balam.service.in`, `balam@.service.in`) do not change.
Split mode is a per-unit drop-in, so one `balam@` template can serve split and
non-split instances side by side, and rollback means deleting one file. The
template is `deploy/privsep/privsep.conf.in`, rendered to
`/etc/systemd/system/balam.service.d/privsep.conf` or
`/etc/systemd/system/balam@<p>.service.d/privsep.conf`:

```
[Service]
User=@SVC@
Group=@SVC@
WorkingDirectory=/var/lib/balam/@P@
StateDirectory=balam/@P@
StateDirectoryMode=0700
UMask=0077
EnvironmentFile=
EnvironmentFile=/etc/balam/@P@/balam.env
EnvironmentFile=-/etc/balam/@P@/public.env
Environment=
Environment=HOME=/var/lib/balam/@P@
Environment=PATH=/usr/local/bin:/usr/bin:/bin
Environment=BALAM_CONFIG_PATH=/etc/balam/@P@/config.yaml
Environment=BALAM_DB_PATH=/var/lib/balam/@P@/balam.sqlite
Environment=BALAM_ENV_FILES=/etc/balam/@P@/balam.env:/etc/balam/@P@/public.env
Environment=BALAM_AGENT_USER=@AGENT_USER@
ExecStart=
ExecStart=/opt/balam/@P@/apps/backend/.venv/bin/balam
AmbientCapabilities=CAP_NET_BIND_SERVICE
# No NoNewPrivileges=, ProtectHome=, PrivateTmp=, ProtectSystem=,
# SystemCallFilter= or RestrictSUIDSGID=: they break setuid sudo, or they leak
# into the agent's namespace, because agents are children of this unit.
```

- `AmbientCapabilities=CAP_NET_BIND_SERVICE` lets Balam bind a `BALAM_PORT`
  below 1024. Every loopback port is one machine-wide namespace, so an
  unprivileged port is one the owner (and so an agent, from a `@reboot` cron
  entry or a lingering user unit) can bind while Balam is down, and then
  receive what onehub, the tunnel and OpenCode send to it: onehub's bearer
  `INBOX_INTEGRATION_SECRET` above all. Ambient capabilities are cleared when
  sudo, a setuid binary, runs, and sudo's switch to the owner drops the rest;
  the helper's `selftest` reports its `CapPrm`, `CapEff` and `CapAmb`, and the
  preflight refuses any that is not zero.
- The empty `EnvironmentFile=` and `Environment=` lines reset the base unit's
  lists. That drops `CLAUDE_CONFIG_DIR`, `GH_CONFIG_DIR` and `GOPATH`, which
  move to the agent profile.
- `MemoryMax`, `OOMPolicy`, `Restart` and `After=time-sync.target` are
  inherited unchanged. The primary's installed unit is older than the template
  (it has no `MemoryMax`), so run `install.sh` once to re-render it before the
  drop-in.
- `balam-opencode.service.d/privsep.conf` resets `EnvironmentFile=` to
  `/etc/balam/main/opencode.env` and keeps `User=<owner>`.
- `cloudflared-balam[@<p>].service.d/privsep.conf` sets `User=<svc>` and points
  `--credentials-file` at `/etc/cloudflared/<p>.json`. The ingress file moves
  next to it.

#### Install script changes

- **New: `deploy/install-privsep.sh <profile> [--start] [--update <commit>]
  [--accept-owner-root]`**, run as root from `/opt/balam/<profile>`.
  - Idempotent. With `--update`, it fetches the commit, checks it out, syncs,
    builds and restarts.
  - Use `--update` only for commits someone has reviewed. The agent can push to
    origin, so review is now the security boundary.
- What it does, in order. It aborts on the first failure.
  1. **Refuse** if `$0` is not under a root-owned, non-group/other-writable
     `/opt/balam/<profile>`, or if the profile fails the regex. An extra
     instance named `main` is refused.
  2. **Owner-is-root gate.** Run `sudo -l -U <owner>` (as root) and check group
     membership.
     - If the owner has any passwordless sudo rule (e.g. `010_pi-nopasswd`) or
       is in `docker` or `lxd`, print why the split is then pointless, and exit
       unless `--accept-owner-root` is given. That flag only makes sense while
       migrating.
     - If the owner is in `sudo` with a password, warn: an agent can capture
       that password from the owner's shell.
  3. `addgroup --system balam-svc`. Then
     `adduser --system --group --home /var/lib/balam/<p> --no-create-home
     --shell /usr/sbin/nologin <svc>` and `adduser <svc> balam-svc`.
  4. As root, run
     `UV_PYTHON_INSTALL_DIR=/opt/uv/python UV_PYTHON_DOWNLOADS=automatic uv sync --frozen --no-dev`
     in `apps/backend`, and `bun install --frozen-lockfile && bun run build` in
     `apps/frontend`. Then `chown -R root:root` and `chmod -R go-w`.
  5. Install the helper and the launcher (`install -o root -g root -m 0755`).
     Render and validate the sudoers file:
     `visudo -cf tmp && install -m 0440 tmp /etc/sudoers.d/balam-agent && visudo -c`.
  6. **Render `/etc/balam/agent/<p>.env`** from the values `deploy/lib.sh`
     derives today:
     - the toolchain `PATH`, `GOPATH`, `HOME`;
     - `CLAUDE_CONFIG_DIR` (`~/.claude-<p>`, or the deploy.env pin for `main`);
     - `GH_CONFIG_DIR`;
     - `LANG` and any `LC_*` from `systemctl show-environment` (what system
       units, and so today's agents, inherit), and any proxy variables in the
       current unit's environment;
     - `BALAM_AGENT_CLI`, taken from the old `CLAUDE_SDK_CLI_PATH` or from
       `command -v claude` as the owner.

     An existing file is kept, and a diff is shown.
  7. If missing, create `/etc/balam/<p>/` with the modes from the table.
     - If `balam.env` or `config.yaml` is not there yet, **stop here** with
       "copy the instance's secrets and state (runbook step 5), then re-run".
       The script never imports secrets itself, and nothing so far has touched
       the running unit.
     - Otherwise, validate `balam.env` against the refused keys.
  8. Render the unit drop-ins and run `systemctl daemon-reload`. Then run
     `sudo -u <svc> sudo -n -u <owner> /usr/local/libexec/balam-agent selftest`.
     It must print the owner and only allowlisted names.
  9. Restart the unit, only with `--update` or `--start`.
- **`install.sh` and `install-instance.sh`** refuse to run for a unit that has a
  `privsep.conf` drop-in. They would `uv sync` the dev checkout and restart a
  unit that no longer runs it. The message points to `install-privsep.sh`.
- **`deploy/deploy.env.example`, `.env.example` and `deploy/README.md`** (a new
  section, "Privilege separation", next to "A Balam on its own OS account")
  document the fields, the layout and the runbook.

#### Migration runbook (per instance, `francis` first, then `main`)

Before starting: run verification V1 to V5 below on a throwaway VM or test
user, **never first on the Pi's live instances.** Work from a separate admin
account that has sudo with a password, never from an owner shell. An agent can
plant a fake `sudo` on the owner's `PATH` or rc files and capture the password.

1. Create the admin account and confirm SSH login to it. Back up the current
   state: `cp -a /etc/systemd/system/balam*.service /etc/systemd/system/cloudflared-balam* /root/pre-privsep/`.
2. Install root-owned `uv` and `bun` into `/usr/local/bin`. Then
   `git clone <origin> /opt/balam/francis` and check out the commit currently
   deployed, after reviewing the diff from the last reviewed commit.
3. `/opt/balam/francis/deploy/install-privsep.sh francis --accept-owner-root`.
   It creates the users, directories, helper, launcher, sudoers rule and agent
   profile, then stops at the missing secrets. The live unit is untouched. The
   flag is accepted here only because step 11 removes the reason for it.
4. Announce the window and wait until no turn is running or held in the
   instance (stopping it ends every turn and every held background task, and
   the migration must not be driven from an agent turn of that instance). Then
   `systemctl stop balam@francis cloudflared-balam@francis`.
5. Copy secrets and state into place:
   - With `install -o root -g balam-francis -m 0640`, copy `.env` to
     `/etc/balam/francis/balam.env`, `config.yaml` to
     `/etc/balam/francis/config.yaml`, and `deploy/balam.env` to
     `/etc/balam/francis/public.env`. Remove `CLAUDE_SDK_CLI_PATH` and any
     other refused keys from `balam.env`.
   - Copy `apps/backend/balam.sqlite`, `-wal` and `-shm` into
     `/var/lib/balam/francis/` and `chown balam-francis`. Move the tunnel
     credentials to `/etc/cloudflared/francis.json` (`balam-francis 0600`).
6. Re-run `install-privsep.sh francis --accept-owner-root`. It renders the
   drop-ins, including cloudflared's, and the `selftest` must pass.
7. **Rotate every secret the agent could read.** Do it here so the old values
   die at cutover, **and again after step 11**: until then the owner is still
   root-equivalent, so an agent can read the new values from
   `/etc/balam` through docker or sudo. Only the post-step-11 rotation is
   authoritative. The list:
   - the bot token (BotFather `/revoke`);
   - `INBOX_INTEGRATION_SECRET` (regenerate it on the onehub side, update both
     ends, restart onehub);
   - `INBOX_TOKEN_CHASKA`;
   - the OpenCode password (OpenCode mode; the agent can still read it in
     `opencode.env`, which is fine because it guards the owner's OpenCode, not
     Balam);
   - the tunnel credentials. Move `cert.pem` to the admin account.

   Without rotation, anything already copied stays usable.
8. `systemctl start balam@francis cloudflared-balam@francis`. In the journal,
   check for the preflight lines, "Application started" and
   `integrations: inbox`. Then run a turn, `/cancel` during a long tool call (the
   CLI gets SIGTERM, not SIGKILL, within about 5 s: no `claude` process with
   that turn's `BALAM_AGENT_TURN` is left, while a `setsid nohup` service the
   turn started and the browser daemon keep running, as today), a held
   background task, `/diff`, a photo attachment,
   `send_file` of a workspace file and an `.md` preview, a scheduled run, and an
   integration tap.
9. From an agent turn, confirm each of these fails or prints nothing:
   - `cat /etc/balam/francis/balam.env`;
   - `ls /var/lib/balam/francis`;
   - `kill -0 <balam pid>`;
   - `env | grep -iE 'TELEGRAM|INTEGRATION|INBOX|OPENCODE'`;
   - `send_file /etc/balam/francis/balam.env`, which must reply "not readable".
10. Shred the copies the owner can read: `.env`, `.env.bak-*` and
    `balam.sqlite*` in the old checkout, and `~/.cloudflared/*.json`. The old
    checkout stays an agent workspace, now a dev clone only.
11. After both instances are migrated: remove the owner from `docker` (use
    rootless docker if agents need it), from `sudo`, and optionally from `adm`.
    Delete `/etc/sudoers.d/010_pi-nopasswd`. Before removing anything, check
    that nothing the owner runs needs docker (containers, compose stacks,
    onehub or connector deploys) and that every root task the owner did with
    sudo now has a home in the admin account (e.g. onehub's
    `sudo ./deploy/install.sh`).
    Group changes do not reach processes that are already running: the
    owner's `user@` manager, tmux and shell sessions, interactive Claude
    sessions and `balam-opencode.service` keep `docker` and `sudo` until they
    restart. Reboot (or `loginctl terminate-user <owner>` and restart the
    owner's units), then confirm `id` in a fresh agent turn and that no owner
    process lists the docker gid: `grep -l "^Groups:.*\b<docker gid>\b" /proc/[0-9]*/status`
    shows none of the owner's processes. Re-run `install-privsep.sh`
    without `--accept-owner-root` to confirm the gate passes. Then do the
    second rotation from step 7. **Until this step,
    the split is bookkeeping, not protection.**

**Rollback** (per instance, from the admin account):

1. `systemctl stop balam@<p>`.
2. `rm /etc/systemd/system/balam@<p>.service.d/privsep.conf` and the
   cloudflared and OpenCode drop-ins, then `systemctl daemon-reload`.
3. Copy `/var/lib/balam/<p>/balam.sqlite*` back into the old checkout's
   `apps/backend/` and `chown <owner>`. Write `.env` there from
   `/etc/balam/<p>/balam.env` with the **rotated** values, and restore
   `CLAUDE_SDK_CLI_PATH`, `BALAM_DB_PATH` and any other key step 5 removed.
   Copy the tunnel credentials back. The secrets are readable by agents again
   from this point, so rotate them once more when the instance is migrated
   back. The old checkout is an agent-editable dev clone: review what changed
   in it since cutover before running it.
4. `systemctl start balam@<p>`. With `BALAM_AGENT_USER` gone, the code is in
   today's mode.
5. Once no instance uses it, remove `/etc/sudoers.d/balam-agent`, the helper
   and the launcher. The service users and `/etc/balam` can stay, since they are
   inert.
6. Re-add the owner to `sudo` or `docker` only if really needed.

#### Threats: removed and remaining

This assumes step 11 is done. Before it, an agent becomes root through docker or
sudo and **nothing in the "removed" column holds.**

| Agent action (running as the owner) | After this ADR |
| --- | --- |
| Read `.env`, `.env.bak*`, `config.yaml` or the SQLite store | Removed (`/etc/balam`, `/var/lib/balam`, other uid) |
| Inherit Balam's secrets in its environment | Removed: Part 0 in every mode; sudo `env_reset` plus the helper's rebuild in split mode |
| Read `/proc/<balam>/environ`, ptrace Balam, `kill` or `SIGSTOP` it | Removed (different uid) |
| Edit `config.yaml` to pull secrets into MCP, widen tools or change an integration `url` | Removed (root-owned) |
| Edit Balam's code, venv, `uv` or a unit `PATH` directory and wait for a restart | Removed (root-owned `/opt`; `ExecStart` is the venv binary; unit `PATH` is root-only) |
| Write rows into the store (e.g. unattended schedules) | Removed |
| Forge onehub taps, integration posts, or `initData` with the bot token | Removed once the secrets are rotated |
| Run a second tunnel connector with stolen credentials | Removed once the credentials move and are rotated |
| Make Balam read its own files (`send_file`), write into them (attachment symlinks), or run code as Balam (`/diff` git config) | Removed (each runs as the owner through the helper) |
| Use an approval-boundary symlink that fails open | Removed (Part 0) |
| See MCP secrets of other contexts through `/proc/*/cmdline` (and other local users seeing them) | Mostly removed (memfd). A window remains while the launcher, a Python process, starts up and still holds the JSON in its world-readable argv before it execs sudo: tens of milliseconds on the Pi per turn, not microseconds. `hidepid=invisible` closes it. |
| **Use the owner's sudo or docker to become root** | **Remains until runbook step 11.** The installer gate and the boot warning make it visible, but cannot fix it. |
| **Push agent-written Balam code to origin, which the admin deploys** | **Remains. Reviewing commits before `install-privsep.sh --update` is the boundary.** The same applies to any root install script run from an agent-editable checkout (e.g. onehub's). |
| Read the journal (Balam logs hold message text, not secrets) | Remains while the owner is in `adm` |
| Exhaust memory, tasks or disk inside Balam's cgroup, or fill `/tmp` | Remains, bounded by `MemoryMax`, `OOMPolicy=continue` and `Restart=` |
| Send malformed stream-json or control messages to Balam (the agent can ptrace its own CLI) | Remains: an input-validation surface. A parser bug in the SDK or Balam would give code execution as the service user. |
| Bind `BALAM_PORT` while Balam is down and receive onehub's bearer `INBOX_INTEGRATION_SECRET`, tunnelled `initData` and OpenCode's `/mcp` calls | Removed: in split mode `BALAM_PORT` must be below `ip_unprivileged_port_start` (the installer and the preflight refuse otherwise) and the drop-in grants Balam `CAP_NET_BIND_SERVICE`, which the selftest shows never reaches the agent |
| Use other topics' `/mcp/<token>` URLs held by the OpenCode server | Remains (as today; OpenCode mode only) |
| Read another instance's Claude or gh login | Remains: instances and contexts are not boundaries between agents |
| **The reverse direction:** a compromised Balam, or any allowlisted Telegram user, runs anything as the owner | **Remains by design.** The service user can make the owner run `claude` with `Bash(*)`. This protects Balam from agents, not the owner from Balam. ADR-0008's allowlist is still the owner's boundary. |

#### Testing plan

There is no real sudo, no second user and no root in any test. The CI runs as
one user.

- **`tests/test_agent_helper.py`** imports `balam.agent_helper` and calls the
  subcommand functions directly, with `SUDO_USER`, `SUDO_UID`, the profile
  directory and `proc_root` passed in.
  - Profile derivation (`balam`, `balam-x`, bad names, a uid mismatch).
  - Profile parsing: reserved keys, bad lines, a missing required key, and a
    file not owned by the expected uid (the owner check takes an injectable
    expected uid).
  - The environment is built only from the allowlist, and an arbitrary
    `INBOX_*` in the input never appears in the output.
  - `run-claude` with `execve` monkeypatched to capture `(path, argv, env)`:
    - the chdir;
    - the exit codes 70 and 65;
    - the memfd replacement of `@balam-env`, checked by reading the fd;
    - the `-v` short-cut;
    - `prctl` called through a stub, no `setsid`, and `umask` set to `022`
      (or the profile's `UMASK`) whatever umask the test starts with.
  - `read-file`: a regular file, an empty file, a cap overridden to be tiny, a
    FIFO, a directory, a symlink to a directory, `/dev/zero`, and `permission`
    (a `chmod 000` file; skipped if euid is 0).
  - `put-attachments`: the normal layout; `.balam` as a symlink (refused, and
    nothing written outside); `.gitignore` as a symlink (not followed); names
    that collide or are invalid; pruning of an old batch, with a symlinked batch
    directory that must not be followed.
  - `realpath` and `resolve_fail_closed`: a symlink escape, a missing tail, `..`
    in a missing tail, and EACCES on a middle component (returns `None`).
  - `git-diff` against a temp repo with staged, unstaged, untracked, binary and
    over-cap files. The output parses with `parse_diff` into the same hunks as
    `LocalHost`.
  - `list-browsers`, `reap-browsers` and `kill-turn` against a fake `/proc`
    tree, with `pidfd_open` and `pidfd_send_signal` injected. Check the
    matching by token, instance and topic, the TERM-then-KILL sequence, and
    that another profile's processes are never touched. `kill-turn` signals
    only the process whose `exe` is the CLI: a `bash`, a `setsid`-detached
    service and a `cliDaemon.js` carrying the same token are left alone.
  - A static test parses `agent_helper.py`'s imports with `ast` and asserts
    they are all in `sys.stdlib_module_names`.
- **`tests/test_agent_launcher.py`** loads `deploy/privsep/balam-agent-claude`
  with `importlib` and calls `main(argv, environ, execve=fake)`. It checks the
  exact sudo argv, the `--mcp-config` value moved into the environment in both
  spellings, a bad user (exit 64), that no argv element contains the MCP
  JSON, and that `setpgid(0, 0)` (injected) is called before `execve`.
- **`tests/test_agent_host.py`** uses `HelperHost` with an injected `runner`
  that records argv and env and returns canned stdout, stderr and exit codes.
  - argv is exactly `/usr/bin/sudo -n -u <user> -- <helper> <sub> …`, and env is
    only `PATH`.
  - Timeouts are mapped.
  - "a password is required" raises `HelperUnavailable`.
  - Malformed JSON is an error, not a crash.
  - `read-file` framing handles short reads.
- **`test_claude_sdk_backend.py`**, split mode, with the SDK `query` stubbed as
  today:
  - `options.cwd is None`, `cli_path == launcher`, and `options.env` has exactly
    the expected keys, with no `ANTHROPIC_API_KEY` or `BALAM_INSTANCE`.
  - `kill_turn` is started on `/cancel` and on idle eviction, concurrently
    with the SDK's teardown and after the 4 s delay (fake clock), including
    when the stream is a real async generator whose own `finally` is the
    teardown; it is cancelled when the teardown returns first, and is not
    called on a clean end or after an SDK exception.
  - In default mode the options are byte-for-byte today's.
- **`test_config.py`**: each validation rule in the config table, the
  `CLAUDE_SDK_CLI_PATH` and `ANTHROPIC_API_KEY` conflicts, and
  `BALAM_AGENT_ENV_PASSTHROUGH` rules. `scrub_agent_env` removes the keys of
  every `BALAM_ENV_FILES` file (default and an `/etc`-style override) and
  `${VAR}` names, and keeps the keep-list and the passthrough names.
- **`test_approvals.py`, `test_streamer.py`, `test_headless.py`**: a resolver
  returning `None` gives ASK, or DENY when unattended. A host error during
  resolution gives the same. The per-turn cache of `allowed_dirs` is used.
- **`test_agent_tools.py`, `test_attachments.py`, `test_git_diff.py`,
  `test_browser_reaper.py`** run with a fake `HelperHost`. In split mode no
  `open`, `os.stat` or `os.kill` happens on agent paths (monkeypatch them to
  raise). `LocalHost` keeps the existing tests unchanged.
- **Preflight**: `test_agent_host.py` builds fake `stat` results and fake
  `getpwnam` and `getgrall` data. It covers a writable code directory, a
  non-root helper, a cgroup mismatch, a `selftest` user mismatch, and the
  docker-group warning.
- **Deploy**: run `shellcheck` and `bash -n` on `install-privsep.sh`. A render
  test checks that `privsep.conf.in` and `sudoers.in` contain no `@TOKEN@`
  after rendering. `visudo -cf` runs only in the manual verification, not in CI.
- **Manual verification on a throwaway VM or test user (V1 to V5), before the
  runbook:**
  - **V1.** A service user can SIGTERM its own `sudo -n -u <owner>` child with
    no tty, and sudo relays it, both with and without the launcher's
    `setpgid` (expect no relay without it: sudo drops user-sent signals from
    its own process group). Whether `pam_session` keeps sudo as a parent. If
    relay fails anyway, `kill-turn` is the path, which is fine.
  - **V2.** `visudo -cf` accepts the drop-in (`!log_allowed`, `!setenv`), and
    a call leaves no command line in the journal.
  - **V3.** `!use_pty` with piped stdio: stream-json, `can_use_tool` and
    `send_file` round trips, and a held turn ending on stdin EOF.
  - **V4.** The CLI accepts `--mcp-config /proc/self/fd/N` from a memfd. If
    not, switch to the documented file fallback.
  - **V5.** `/proc/self/cgroup` of the agent equals the unit's.
    `systemctl stop` kills a running turn and its tool shells. Compare
    `umask`, `ulimit -a` and `locale` in an agent turn before and after the
    split.

#### Out of scope

- Running agents as a new unprivileged user instead of the owner. That is the
  fallback if the owner cannot give up sudo or docker, and it means moving every
  workspace and login. It is a later ADR if needed.
- Sandboxing agents (bubblewrap, namespaces, seccomp, AppArmor), or protecting
  the owner from Balam (see "the reverse direction" above).
- Multi-user Balam (the multi-player proposal's per-user sudo wrapper). This
  ADR is its single-user case and must not be read as solving it.
- Isolation between contexts, topics or instances on the agent side.
- systemd sandboxing of the Balam unit, which is incompatible with setuid sudo.
- Remounting `/proc` with `hidepid=invisible`, enabling Yama ptrace, and
  socket-activating `BALAM_PORT`. All are recommended host hardening, none is
  required here.
- Automating the host prerequisites: removing the owner from `docker`, `sudo`
  or `adm`, creating the admin account, and secret rotation. The installer
  checks and the runbook instructs; neither performs them.
- OpenCode in extra instances (still `claude_sdk` only, per `balam@.service.in`).
- Changes to the Claude Agent SDK.
- Changes to onehub. Only its docs (`docs/setup.md` steps 2, 7, 8, 10 and 11,
  and `docs/phase2-spec.md` security notes) need updating to the new paths.
- A socket-activated owner-side spawner (`balam-agent@.socket` with
  `SO_PEERCRED` and fds over `SCM_RIGHTS`). It is the documented alternative
  **only if** V1 or V3 shows that sudo cannot carry stdio or teardown. The
  helper's subcommand set and `AgentHost` would stay the same; only
  `HelperHost`'s transport would change.

### Consequences

- **Agents keep everything they had.** Same user, same workspaces, logins,
  `CLAUDE_CONFIG_DIR`, gh accounts, toolchain `PATH`, locale and umask (the
  helper resets the latter, which sudo would otherwise inherit from the unit's
  `UMask=0077`). The only things that move are Balam's own secrets, state and
  code. Two small differences remain: systemd-only variables
  (`INVOCATION_ID`, `JOURNAL_STREAM`) no longer reach the agent, and resource
  limits come from `pam_limits` for the owner rather than the unit's
  `Limit*=` (checked in V5).
- **Agents never see Balam's secrets.** This holds in every mode for the
  environment (Part 0), and in split mode for files and processes as well.
  ADR-0018's line "anyone who can run code on the VM could already drive the bot
  token" no longer describes agents on a split instance.
- **Balam no longer touches agent files directly.** `send_file`, attachments,
  `/diff`, the approval boundary and the browser reaper act with the agent's own
  permissions. That makes them correct across users, and stops them being
  confused deputies.
- **There is a cost per call.** Each helper call is one sudo plus a Python
  start, about 50 to 100 ms on the Pi. That is one per turn spawn, one per
  boundary check batch (`allowed_dirs` are cached per turn), and one per
  `send_file`, `/diff` or attachment batch.
- **Deploying now needs review.** The running code is a root-owned clone. The
  agent edits a dev clone and can push, so reviewing a commit before
  `install-privsep.sh --update` is the boundary.
- **This means nothing until the host prerequisite is met.** While the owner
  has docker, passwordless sudo or `010_pi-nopasswd`, the split organises files
  but protects nothing. The installer refuses without `--accept-owner-root`,
  and Balam warns at every boot.
- **Implementation order.** Each step is its own commit and keeps tests green:
  1. Part 0 scrub;
  2. Part 0 fail-closed boundary;
  3. the `AgentHost` seam with `LocalHost` only (no behaviour change);
  4. `agent_helper.py`, the launcher and `HelperHost`, behind
     `BALAM_AGENT_USER`;
  5. the backend options and the `kill-turn` backstop;
  6. the deploy files and `install-privsep.sh`;
  7. the docs.

---

## ADR-0020: The agent can open and delete topics through Balam's own tools

Status: Accepted Date: 2026-12-13

### Context

The owner increasingly talks to Balam through a phone dictation keyboard, which
turns speech into text before it is sent. Two everyday actions then need typing:
`/new <context>`, whose context name has to be spelled exactly (and names like
`cowen` or `kako` are what dictation gets wrong), and `/delete`, whose picker has
to be walked by hand. Matching misheard names in Balam would mean fuzzy and
phonetic heuristics with a threshold to tune. The model already understands
"start a new Cohen chat to check the logs" perfectly well. What it lacked was a
way to act on that.

### Decision

**Three more per-topic agent tools next to `send_file`, in `topic_tools.py`.**
They ride the same path (an in-process SDK server, or `/mcp/{token}` for
OpenCode) and are pre-approved the same way.

- **`open_topic(context, prompt?)`** opens a topic bound to a context (the `/new`
  flow) and, with a prompt, starts its first turn (the `/schedule` path,
  `start_prompt`). The `context` parameter is an `enum` of the configured
  names, and its description lists each context's description and directory,
  so the model can only pick a real one and has something to match a misheard
  name against.
- **`list_topics()`** is read-only. It lets the agent find "the monies chat" by
  title.
- **`rename_topic(name, thread_id?)`** renames a topic (the current one by
  default) exactly as `/rename` does, and marks it named so first-message
  auto-naming leaves it alone. A rename is trivially undone, so it runs
  without asking.
- **`delete_topics(thread_ids?)`** never deletes. It posts the `/delete` picker
  pre-ticked with those topics (the current one by default) in the topic the
  owner is talking in, and the existing confirm callback does the deleting.

### Consequences

- **Deletion keeps a human tap.** It is irreversible, and an agent can be steered
  by what it reads, so the tool only asks.
- **Opening runs unprompted.** The new turn is still governed by *its* context's
  `allowed_tools` and approval keyboard, so an `open_topic` call can do nothing
  a typed `/new <context> <prompt>` could not. It can, however, start a turn in a
  more permissive context than the one the agent was in. That is accepted:
  that context's tool approvals still go to the owner.
- **Every topic now carries four Balam tools.** The SDK loads them all up front
  (`alwaysLoad`) so their when-to-use guidance is seen. On OpenCode,
  `balam_tool_rules` hides the other topics' copies, as before.
- **Commands stay.** `/new` and `/delete` are unchanged; these tools are the
  conversational path to the same code.

### Amendment (2026-12-13): General messages are routed before their topic opens

Trying `open_topic` from General showed a hop: a General message first opens a
topic in `default_context`, and only then does the agent read it and open the
topic actually asked for. That leaves an extra topic and two links to tap.

With `route_general: true` in `config.yaml`, `general_router.py` reads a
General message **before** its topic exists. One tool-less, session-less
completion (`ClaudeSdkBackend.complete`, the `haiku` alias) gets the context
names and descriptions and returns the context plus, for an explicit
open-a-topic ask, the request with that instruction removed. Balam then opens
the topic itself. "slash new 4C, check the logs" opens `foursy` on "check the
logs". "Check the monies traffic" goes to `monies`. Nothing that fits goes to
`default_context`.

- **A typed `/new <context>` naming a real context skips the router** and opens
  straight away. Only a name that isn't a context (`/new 4C`) is routed.
- **The model only chooses.** It has no tools, and a timeout, unparseable reply
  or unknown name falls back to the old behaviour. The message is labelled
  before it is sent, because the CLI takes a prompt starting with `/` as one of
  its own commands.
- **Cost:** a few seconds (about 4–6 on the Pi) before a General message's topic
  appears, and the occasional message landing in an unexpected context. It is
  off by default and needs the SDK backend.

---

## Summary

| ADR  | Decision                                                                    | Core reason                                                     |
| ---- | --------------------------------------------------------------------------- | --------------------------------------------------------------- |
| 0001 | OpenCode as headless server (systemd), Balam as client                      | Keeps sessions/tools warm; bot stays small                      |
| 0002 | HTTP API is source of truth; thin `httpx` client, no SDK                    | Contract-first; language never limits capability                |
| 0003 | Three layers; frontend is fixed TypeScript                                  | Clear responsibilities; Mini App must be web                    |
| 0005 | Browser-use as an OpenCode skill                                            | Reuse skill; backend language irrelevant to it                  |
| 0006 | Live Chrome via noVNC (amended: RFB client in-page, backend WS↔TCP bridge)  | Real-time view from a standard stack; least UI code             |
| 0007 | Local single-user on the VM                                                 | Full local access; minimal security surface                     |
| 0008 | Telegram entry point is the trust boundary; allowlist one user ID           | The bot is internet-facing even when ports are local            |
| 0009 | One Telegram forum topic = one OpenCode session                             | Native parallel task threads, no custom UI                      |
| 0010 | Telegram over Discord; one supergroup, context-per-topic, session-per-topic | Native streaming + Mini App + no archiving; two-level tree fits |
| 0011 | Backend in Python (FastAPI + PTB), OpenCode over HTTP                       | Reference reuse (zog/open-shrimp); HTTP is the contract (0002)  |
| 0012 | Workspace contexts in a required `config.yaml`                              | Per-project dir/model/effort/tools; structured config, not env  |
| 0013 | Expose only the Mini App via an authenticated Cloudflare tunnel (amends 0007) | Mini App needs a public HTTPS origin; `initData` is the boundary |
| 0014 | Pluggable agent backend (OpenCode or the Claude Agent SDK) via `AGENT_BACKEND` | One seam, normalized events; SDK = Claude models + per-turn config |
| 0015 | Hold an SDK turn open while its background work runs (amends 0014)          | Closing stdin kills background tasks; holding also delivers their report |
| 0016 | Scheduled prompts are stored in SQLite (`/schedule`), not `config.yaml`     | Schedules are user data; unattended turns deny, missed runs catch up |
| 0017 | A held turn stays answerable; holds bounded by count, not time (amends 0015) | Messages must not stall behind background work; memory is the real bound |
| 0018 | Integrations: config-driven buttons, posted and tapped through Balam | Balam is the bot's one update consumer; a tap must run once, not via the agent |
| 0019 | Opt-in: Balam runs as its own user, agents stay the owner, crossing via one sudo-run helper | Agents with `Bash(*)` could read every Balam secret; the helper keeps agents' access unchanged |
| 0020 | Agent tools to open, list, rename and delete topics (delete only asks)           | Dictated messages can't spell context names; the model can map them |
