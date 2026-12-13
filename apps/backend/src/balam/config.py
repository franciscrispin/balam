"""Load and validate the backend's environment configuration (ADR-0008/0007).

A misconfigured trust boundary (ADR-0008) or a missing OpenCode endpoint
(ADR-0001/0007) must never boot half-working, so this fails fast with a single,
clear message listing every problem. Real environment variables (e.g. from the
systemd unit) take precedence over the repo-root ``.env`` used in local dev.
"""

from __future__ import annotations

import os
import pwd
import re
from collections.abc import Iterable, MutableMapping
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import dotenv_values
from pydantic import ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from balam.agent_helper import DEFAULT_HELPER, DEFAULT_LAUNCHER, USER_RE

#: Fallback when ``BALAM_TIMEZONE`` is unset or blank. The VM runs UTC but the
#: owner does not, and a schedule is written in the owner's wall clock.
DEFAULT_TIMEZONE = "Asia/Singapore"

# apps/backend/src/balam/config.py -> repo root is five parents up.
_REPO_ROOT = Path(__file__).resolve().parents[4]

#: The files systemd loads into Balam's environment (the units'
#: ``EnvironmentFile=`` lines), read by :func:`scrub_agent_env` for the names to
#: remove. Overridden by ``BALAM_ENV_FILES``; the split-mode drop-in points it at
#: ``/etc/balam/<profile>/`` (ADR-0019).
DEFAULT_ENV_FILES = (str(_REPO_ROOT / ".env"), str(_REPO_ROOT / "deploy" / "balam.env"))

#: Names the agent keeps even when an env file lists them or ``config.yaml``
#: references them: what its tools need to find themselves, their accounts, the
#: locale and the network (ADR-0019 Part 0). ``LC_*`` is matched by prefix.
AGENT_ENV_KEEP = frozenset(
    {
        "PATH",
        "HOME",
        "GOPATH",
        "CLAUDE_CONFIG_DIR",
        "GH_CONFIG_DIR",
        "LANG",
        "TZ",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
    }
)

#: The spelling of an environment variable name ``BALAM_AGENT_ENV_PASSTHROUGH``
#: may list.
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class ConfigError(Exception):
    """Raised when one or more required settings are missing or invalid."""

    def __init__(self, problems: list[str]) -> None:
        body = "\n".join(f"  - {p}" for p in problems)
        super().__init__(
            "Invalid configuration:\n"
            f"{body}\n"
            "Copy .env.example to .env and fill in the missing values."
        )


def _home_of(user: str) -> str | None:
    try:
        return pwd.getpwnam(user).pw_dir or None
    except KeyError:
        return None  # the boot preflight reports a missing user


def _split_names(raw: str) -> list[str]:
    return [name.strip() for name in raw.split(",") if name.strip()]


def _parse_user_ids(raw: str) -> tuple[int, ...]:
    """Parse a comma- or space-separated list of Telegram user ids.

    Deliberately a ``str`` field parsed here rather than a ``list[int]`` field:
    pydantic-settings JSON-decodes complex types from the environment, so a
    ``list[int]`` would need ``[222,333]`` in ``.env`` and would fail obscurely on
    the ``222,333`` anyone would actually write.
    """
    ids: list[int] = []
    for token in raw.replace(",", " ").split():
        try:
            value = int(token)
        except ValueError as exc:
            raise ValueError(f"{token!r} is not a numeric Telegram user ID") from exc
        if value <= 0:
            raise ValueError(f"{value} must be a positive integer (a numeric Telegram user ID)")
        ids.append(value)
    return tuple(ids)


class Config(BaseSettings):
    """Validated settings, read from the environment / repo-root ``.env``."""

    model_config = SettingsConfigDict(
        env_file=str(_REPO_ROOT / ".env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # --- Telegram trust boundary (ADR-0008) ---
    telegram_bot_token: str
    allowed_telegram_user_id: int
    # Optional: scope the bot to a single forum supergroup (ADR-0010). When set,
    # handlers gate on this chat id in addition to the owner id; unset → the
    # legacy owner-anywhere behavior.
    allowed_telegram_chat_id: int | None = None
    # Optional: other Telegram user ids allowed to drive the bot, comma-separated
    # ("222333444,555666777"). They are inside the same trust boundary as the
    # owner (ADR-0008), not a lesser one: turns run as the same OS user, with the
    # owner's files, credentials and agent session, so add only people you trust
    # with this machine. Pair with ALLOWED_TELEGRAM_CHAT_ID so they are confined
    # to the workspace supergroup instead of also getting a private bot.
    additional_telegram_user_ids: str = ""

    # --- Agent backend (ADR-0013) ---
    # Which coding-agent runtime drives Balam: the OpenCode server (default) or
    # the in-process Claude Agent SDK. The OpenCode settings below matter only for
    # "opencode"; the SDK auth below matters only for "claude_sdk".
    agent_backend: Literal["opencode", "claude_sdk"] = "opencode"

    # --- OpenCode server (ADR-0001/0002/0007) ---
    opencode_base_url: str = "http://127.0.0.1:4096"
    opencode_server_username: str = "opencode"
    opencode_server_password: str | None = None

    # --- Claude Agent SDK (ADR-0013) ---
    # API key for the SDK's subprocess. Optional: if unset, the SDK falls back to
    # ANTHROPIC_API_KEY in the environment or an already-authenticated Claude CLI
    # (e.g. a subscription login), so we never hard-require it here.
    anthropic_api_key: str | None = None
    # Override the bundled `claude` CLI path the SDK spawns, if needed.
    claude_sdk_cli_path: str | None = None

    # --- Balam backend ---
    balam_db_path: str | None = None
    balam_config_path: str | None = None
    # Port the FastAPI Mini App server listens on (Mini App + API), bound to
    # 127.0.0.1 (ADR-0007). Mirrors BALAM_PORT in .env.example.
    balam_port: int = 3000
    # Public HTTPS base URL the Mini App is reachable at (e.g. a tunnel). When
    # set, /diff offers a native in-Telegram ``web_app`` button (Telegram requires
    # HTTPS); unset → /diff replies with the local 127.0.0.1 URL to open in a
    # browser (ADR-0007: no public URL by default). No trailing slash.
    balam_public_url: str | None = None
    # BotFather Mini App short name (ADR-0013). When set, /diff sends a direct
    # Mini App link ``t.me/<bot>/<shortname>?startapp=…`` that opens the app inside
    # Telegram's webview in ANY chat type (groups included) — unlike a ``web_app``
    # inline button, which Telegram permits only in private chats.
    balam_miniapp_shortname: str | None = None
    # IANA timezone every ``/schedule`` is resolved against (ADR-0016). The VM's
    # clock is UTC and the owner's is not, so "daily 07:30" would otherwise mean
    # 07:30 UTC — a silent 8-hour error that only shows up at the wrong hour.
    # Validated at load (below) so a typo fails at boot, not at 07:30.
    balam_timezone: str = DEFAULT_TIMEZONE

    # --- Streaming verbosity ---
    # How tool calls render in the progress stream. "collapsed" folds a burst of
    # consecutive calls into one summary line ("Ran 3 commands, read a file")
    # with the per-call detail inside a tap-to-expand blockquote; "full" keeps
    # the legacy one-line-per-call stream. Mirrors TOOL_STREAM in .env.example.
    tool_stream: Literal["collapsed", "full"] = "collapsed"

    # --- Voice notes ---
    # The faster-whisper model voice notes are transcribed with, locally on the
    # CPU ("tiny", "base", "small", "medium", "large-v3-turbo", …). "off" turns
    # transcription off, and voice notes then reach the agent as audio files.
    # Weights download from Hugging Face on the first voice note.
    voice_transcription_model: str = "small"
    # Spoken language as an ISO code ("en", "id", …); English by default. "auto"
    # → Whisper detects it per note, which is slower and less reliable on very
    # short notes.
    voice_transcription_language: str | None = "en"

    # --- noVNC live browser view (ADR-0006) ---
    # The x11vnc server exposing the agent's headed Chrome (started on demand by
    # the browser-use skill, .claude/skills/browser-use/headed-browser/). The
    # backend bridges /api/vnc/ws straight to this TCP endpoint; it never starts
    # the stack itself.
    balam_vnc_host: str = "127.0.0.1"
    balam_vnc_port: int = 5900
    # An agent's browser outlives its turn, so the next turn in the topic can
    # carry on with the open page. Once the topic has had no turn for this many
    # minutes, Balam closes it (browser_reaper.py; SDK backend only). 0 = never.
    browser_idle_minutes: int = 30

    # --- What the agent inherits (ADR-0019 Part 0) ---
    # Colon-separated absolute paths of the env files systemd loads into Balam.
    # Every key they hold is removed from the environment the agent inherits.
    # Unset: the repo .env and deploy/balam.env, the units' EnvironmentFile= paths.
    balam_env_files: str | None = None
    # Comma-separated names from those files the agent is meant to inherit after
    # all (a token a tool in a topic needs). Never an integration secret.
    balam_agent_env_passthrough: str = ""

    # --- Privilege separation (ADR-0019) ---
    # The user agents run as, when Balam runs as its own service user. Unset:
    # Balam and its agents are one user, as before. Set: every agent-side action
    # goes through BALAM_AGENT_HELPER via sudo, and the SDK spawns
    # BALAM_AGENT_LAUNCHER instead of the CLI.
    balam_agent_user: str | None = None
    balam_agent_helper: str = DEFAULT_HELPER
    balam_agent_launcher: str = DEFAULT_LAUNCHER

    @field_validator(
        "opencode_server_password",
        "anthropic_api_key",
        "claude_sdk_cli_path",
        "balam_db_path",
        "balam_config_path",
        "allowed_telegram_chat_id",
        "balam_public_url",
        "balam_miniapp_shortname",
        "balam_env_files",
        "balam_agent_user",
        mode="before",
    )
    @classmethod
    def _blank_to_default(cls, value: object) -> object:
        # Treat an empty/whitespace env value as "unset" so defaults apply.
        if isinstance(value, str) and value.strip() == "":
            return None
        return value

    @field_validator("tool_stream", mode="before")
    @classmethod
    def _blank_tool_stream_to_default(cls, value: object) -> object:
        # A blank TOOL_STREAM means "unset"; the field is non-optional so the
        # generic blank→None validator above would fail its Literal check.
        if isinstance(value, str) and value.strip() == "":
            return "collapsed"
        return value

    @field_validator("voice_transcription_model", mode="before")
    @classmethod
    def _blank_voice_model_to_default(cls, value: object) -> object:
        # Blank means "unset", not "off" — turning it off is an explicit "off".
        if isinstance(value, str) and value.strip() == "":
            return "small"
        return value

    @field_validator("voice_transcription_language", mode="before")
    @classmethod
    def _voice_language(cls, value: object) -> object:
        # Blank means "unset" (English); "auto" asks Whisper to detect per note.
        if isinstance(value, str):
            value = value.strip()
            if value == "":
                return "en"
            if value.lower() == "auto":
                return None
        return value

    @field_validator("balam_timezone", mode="before")
    @classmethod
    def _blank_timezone_to_default(cls, value: object) -> object:
        # Same reason as TOOL_STREAM: the field is a plain ``str``, so a blank
        # env value must fall back to the default rather than become ``None``.
        if isinstance(value, str) and value.strip() == "":
            return DEFAULT_TIMEZONE
        return value

    @field_validator("balam_timezone")
    @classmethod
    def _known_timezone(cls, value: str) -> str:
        # Fail fast next to the other trust-boundary checks: a typo'd zone would
        # otherwise surface as a schedule firing at the wrong hour, or not at all.
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown IANA timezone {value!r} (e.g. Asia/Singapore, UTC)") from exc
        return value

    @field_validator("allowed_telegram_user_id")
    @classmethod
    def _positive_user_id(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("must be a positive integer (your numeric Telegram user ID)")
        return value

    @field_validator("allowed_telegram_chat_id")
    @classmethod
    def _forum_supergroup_chat_id(cls, value: int | None) -> int | None:
        # A forum lives in a supergroup, and every supergroup id starts with
        # -100. The shorter negative id of a basic group is the classic trap:
        # enabling Topics upgrades the group to a supergroup with a NEW id, and
        # the old one keeps looking valid while every update silently fails the
        # chat filter. Refuse it here, where the message can say what to do.
        if value is not None and not str(value).startswith("-100"):
            raise ValueError(
                f"{value} is not a forum supergroup id (those start with -100). A shorter "
                "negative id is a basic group, which has no topics; enabling Topics upgrades it "
                "to a supergroup with a NEW id. Read the current id with getUpdates "
                "(.env.example, deploy/README.md)."
            )
        return value

    @field_validator("additional_telegram_user_ids")
    @classmethod
    def _parseable_user_ids(cls, value: str) -> str:
        # Parse at load so a typo'd id is a boot error, not a person who silently
        # can't talk to the bot.
        _parse_user_ids(value)
        return value

    @field_validator("balam_env_files")
    @classmethod
    def _absolute_env_files(cls, value: str | None) -> str | None:
        # Relative paths would resolve against the unit's WorkingDirectory, which
        # is not where systemd read them from.
        if value is not None:
            for path in value.split(":"):
                if path and not os.path.isabs(path):
                    raise ValueError(f"{path!r} is not an absolute path")
        return value

    @field_validator("balam_agent_env_passthrough")
    @classmethod
    def _passthrough_names(cls, value: str) -> str:
        for name in _split_names(value):
            if not _ENV_NAME.fullmatch(name):
                raise ValueError(f"{name!r} is not an environment variable name")
            if name.lower() in Config.model_fields:
                raise ValueError(f"{name} is a Balam setting and never reaches the agent")
        return value

    @field_validator("balam_agent_user")
    @classmethod
    def _agent_user_name(cls, value: str | None) -> str | None:
        if value is not None and not USER_RE.fullmatch(value):
            raise ValueError(f"{value!r} is not a valid user name")
        return value

    @field_validator("balam_agent_helper", "balam_agent_launcher")
    @classmethod
    def _absolute_executable(cls, value: str) -> str:
        if not os.path.isabs(value):
            raise ValueError(f"{value!r} is not an absolute path")
        return value

    @model_validator(mode="after")
    def _split_mode_rules(self) -> Config:
        if self.balam_agent_user is None:
            return self
        problems: list[str] = []
        if self.claude_sdk_cli_path is not None:
            problems.append(
                "CLAUDE_SDK_CLI_PATH must be unset when BALAM_AGENT_USER is set: it moves to "
                "/etc/balam/agent/<profile>.env as BALAM_AGENT_CLI"
            )
        if self.anthropic_api_key is not None:
            problems.append(
                "ANTHROPIC_API_KEY must be unset when BALAM_AGENT_USER is set: API credentials "
                "stay on the agent's side (its profile, or the CLI's own login)"
            )
        if self.agent_env_passthrough:
            problems.append(
                "BALAM_AGENT_ENV_PASSTHROUGH must be unset when BALAM_AGENT_USER is set: agent "
                "variables go in /etc/balam/agent/<profile>.env"
            )
        home = _home_of(self.balam_agent_user)
        if home:
            for path in self.env_files:
                if path == home or path.startswith(home.rstrip("/") + "/"):
                    problems.append(
                        f"BALAM_ENV_FILES: {path} is under the agent user's home ({home})"
                    )
        if problems:
            raise ValueError("; ".join(problems))
        return self

    @property
    def split_mode(self) -> bool:
        """Whether agents run as another user (``BALAM_AGENT_USER``, ADR-0019)."""
        return self.balam_agent_user is not None

    @property
    def env_files(self) -> tuple[str, ...]:
        """The env files whose keys :func:`scrub_agent_env` removes."""
        if self.balam_env_files is None:
            return DEFAULT_ENV_FILES
        return tuple(p for p in self.balam_env_files.split(":") if p)

    @property
    def agent_env_passthrough(self) -> frozenset[str]:
        """Names from the env files the agent still inherits."""
        return frozenset(_split_names(self.balam_agent_env_passthrough))

    @property
    def allowed_user_ids(self) -> tuple[int, ...]:
        """Every Telegram user id allowed to drive the bot (ADR-0008): the owner
        first, then ``ADDITIONAL_TELEGRAM_USER_IDS``.

        The single list the message filter, the callback checks and the Mini App
        auth all gate on, so widening the allowlist happens in one place. The
        owner stays distinguishable because some things still mean *the owner*
        specifically — the account the agent runs as, and who needs no sender
        attribution in a prompt.
        """
        extra = tuple(
            uid
            for uid in _parse_user_ids(self.additional_telegram_user_ids)
            if uid != self.allowed_telegram_user_id
        )
        return (self.allowed_telegram_user_id, *extra)

    @property
    def db_path(self) -> str:
        """SQLite file backing the topic→session map (ADR-0009)."""
        return self.balam_db_path or "balam.sqlite"

    @property
    def voice_transcription_enabled(self) -> bool:
        """Whether voice notes are transcribed (any model other than "off")."""
        return self.voice_transcription_model.strip().lower() != "off"

    @property
    def timezone(self) -> ZoneInfo:
        """The zone ``/schedule`` times are written in (ADR-0016). Validated at
        load, so constructing it here cannot fail."""
        return ZoneInfo(self.balam_timezone)

    @property
    def config_path(self) -> str:
        """The (mandatory) ``config.yaml`` defining workspace contexts; repo-root
        by default. :func:`balam.contexts.load_contexts` fails fast if it is
        absent."""
        return self.balam_config_path or str(_REPO_ROOT / "config.yaml")


def load_config() -> Config:
    """Build a validated :class:`Config`, or raise :class:`ConfigError` listing
    every problem at once so the operator fixes them in a single pass."""
    try:
        return Config()  # type: ignore[call-arg]  # values come from env/.env
    except ValidationError as exc:
        problems: list[str] = []
        for err in exc.errors():
            field = ".".join(str(part) for part in err["loc"]) or "(root)"
            problems.append(f"{field.upper()}: {err['msg']}")
        raise ConfigError(problems) from exc


def passthrough_problems(config: Config, secret_names: Iterable[str]) -> list[str]:
    """What is wrong with ``BALAM_AGENT_ENV_PASSTHROUGH`` given ``config.yaml``.

    An integration secret signs taps to a local service (ADR-0018); an agent
    holding it could forge them, so it may never be passed through. Needs both
    files, so it runs at boot after each is loaded.
    """
    clash = sorted(config.agent_env_passthrough & set(secret_names))
    return [
        f"BALAM_AGENT_ENV_PASSTHROUGH: {name} is an integration secret and never reaches the agent"
        for name in clash
    ]


def _keeps(name: str) -> bool:
    return name in AGENT_ENV_KEEP or name.startswith("LC_")


def _env_file_keys(paths: Iterable[str]) -> set[str]:
    keys: set[str] = set()
    for path in paths:
        if not os.path.isfile(path):
            continue
        try:
            keys.update(dotenv_values(path))
        except (OSError, UnicodeDecodeError):
            continue
    return keys


def agent_forbidden_env(config: Config) -> set[str]:
    """Names the agent's environment must never carry: Balam's settings and the
    keys of its env files, less the keep-list (ADR-0019 preflight).

    ``ANTHROPIC_API_KEY`` is the one setting allowed on the agent's side: in
    split mode it belongs in the agent profile, not in Balam.
    """
    fields = {name.upper() for name in Config.model_fields if name != "anthropic_api_key"}
    files = {name for name in _env_file_keys(config.env_files) if not _keeps(name)}
    return (fields | files) - {"ANTHROPIC_API_KEY"}


def scrub_agent_env(
    config: Config,
    referenced: Iterable[str] = (),
    environ: MutableMapping[str, str] | None = None,
) -> list[str]:
    """Remove from the process environment everything the agent must not
    inherit, and return the names removed (ADR-0019 Part 0).

    systemd exports the whole ``.env`` (``EnvironmentFile=``), and every child
    process inherits it: the Claude CLI the SDK spawns merges its options over
    ``os.environ``, so the agent's tool shells — and anything they launch — could
    read ``TELEGRAM_BOT_TOKEN``, ``INBOX_INTEGRATION_SECRET`` and every other
    Balam secret. A Telegram bot the agent started from a topic once picked up
    *this* bot's token, polled it, and stole the topic's updates.

    Three sets go:

    - every :class:`Config` field;
    - every key in the files of ``BALAM_ENV_FILES`` (default: the repo ``.env``
      and ``deploy/balam.env``), whatever it is called;
    - every ``${VAR}`` ``config.yaml`` references (``referenced``), which reach
      the agent on purpose through the MCP config instead.

    :data:`AGENT_ENV_KEEP` and ``LC_*`` stay even when a file lists them, and so
    do the ``BALAM_AGENT_ENV_PASSTHROUGH`` names. Call once, after
    :func:`load_config` and the contexts file (whose ``${VAR}`` expansion reads
    the environment) are loaded; nothing reads these afterwards.
    """
    env = os.environ if environ is None else environ
    others = (_env_file_keys(config.env_files) | set(referenced)) - config.agent_env_passthrough
    removed = [
        name
        for name in env
        if name.lower() in Config.model_fields or (name in others and not _keeps(name))
    ]
    for name in removed:
        del env[name]
    return removed
