"""Backend-selection + SDK auth settings (ADR-0013)."""

import pytest
from pydantic import ValidationError

from balam.config import Config

# _env_file=None keeps these hermetic — the real repo-root .env (which may set
# AGENT_BACKEND for a live run) must not leak into the defaults under test.
_BASE = {"telegram_bot_token": "t", "allowed_telegram_user_id": 1, "_env_file": None}


def test_agent_backend_defaults_to_opencode() -> None:
    cfg = Config(**_BASE)  # type: ignore[arg-type]
    assert cfg.agent_backend == "opencode"
    assert cfg.anthropic_api_key is None


def test_agent_backend_accepts_claude_sdk() -> None:
    cfg = Config(**_BASE, agent_backend="claude_sdk", anthropic_api_key="sk-x")  # type: ignore[arg-type]
    assert cfg.agent_backend == "claude_sdk"
    assert cfg.anthropic_api_key == "sk-x"


def test_agent_backend_rejects_unknown_value() -> None:
    with pytest.raises(ValidationError):
        Config(**_BASE, agent_backend="bogus")  # type: ignore[arg-type]


def test_blank_sdk_auth_is_treated_as_unset() -> None:
    cfg = Config(**_BASE, anthropic_api_key="  ", claude_sdk_cli_path="")  # type: ignore[arg-type]
    assert cfg.anthropic_api_key is None
    assert cfg.claude_sdk_cli_path is None


def test_tool_stream_defaults_to_collapsed() -> None:
    cfg = Config(**_BASE)  # type: ignore[arg-type]
    assert cfg.tool_stream == "collapsed"


def test_tool_stream_accepts_full_and_blank_means_default() -> None:
    assert Config(**_BASE, tool_stream="full").tool_stream == "full"  # type: ignore[arg-type]
    assert Config(**_BASE, tool_stream=" ").tool_stream == "collapsed"  # type: ignore[arg-type]


def test_tool_stream_rejects_unknown_value() -> None:
    with pytest.raises(ValidationError):
        Config(**_BASE, tool_stream="verbose")  # type: ignore[arg-type]


# --- Voice notes ----------------------------------------------------------------


def test_voice_transcription_defaults_to_small_in_english() -> None:
    cfg = Config(**_BASE)  # type: ignore[arg-type]
    assert cfg.voice_transcription_model == "small"
    assert cfg.voice_transcription_enabled is True
    assert cfg.voice_transcription_language == "en"


def test_voice_transcription_language_auto_means_detect() -> None:
    cfg = Config(**_BASE, voice_transcription_language=" Auto ")  # type: ignore[arg-type]
    assert cfg.voice_transcription_language is None


def test_voice_transcription_blank_means_default_and_off_disables() -> None:
    blank = Config(**_BASE, voice_transcription_model=" ", voice_transcription_language="")  # type: ignore[arg-type]
    assert blank.voice_transcription_model == "small"
    assert blank.voice_transcription_language == "en"
    assert Config(**_BASE, voice_transcription_model="OFF").voice_transcription_enabled is False  # type: ignore[arg-type]


# --- BALAM_TIMEZONE: what a /schedule time means (ADR-0016) -------------------


def test_timezone_defaults_to_singapore() -> None:
    cfg = Config(**_BASE)  # type: ignore[arg-type]
    assert cfg.balam_timezone == "Asia/Singapore"
    assert cfg.timezone.key == "Asia/Singapore"


def test_timezone_accepts_another_zone_and_blank_means_default() -> None:
    assert Config(**_BASE, balam_timezone="UTC").timezone.key == "UTC"  # type: ignore[arg-type]
    assert Config(**_BASE, balam_timezone=" ").balam_timezone == "Asia/Singapore"  # type: ignore[arg-type]


def test_timezone_rejects_a_typo_at_load() -> None:
    # The whole point of validating here: a typo must fail at boot, next to the
    # other trust-boundary checks — not at 07:30 when the schedule doesn't fire.
    with pytest.raises(ValidationError):
        Config(**_BASE, balam_timezone="Asia/Singapura")  # type: ignore[arg-type]


# --- the allowlist: owner plus ADDITIONAL_TELEGRAM_USER_IDS (ADR-0008) --------


def test_allowed_user_ids_defaults_to_just_the_owner() -> None:
    assert Config(**_BASE).allowed_user_ids == (1,)  # type: ignore[arg-type]


def test_allowed_user_ids_appends_additional_users() -> None:
    cfg = Config(**_BASE, additional_telegram_user_ids="222,333")  # type: ignore[arg-type]
    assert cfg.allowed_user_ids == (1, 222, 333)


def test_allowed_user_ids_tolerates_spaces_and_blanks() -> None:
    cfg = Config(**_BASE, additional_telegram_user_ids=" 222 , 333, ")  # type: ignore[arg-type]
    assert cfg.allowed_user_ids == (1, 222, 333)
    assert Config(**_BASE, additional_telegram_user_ids="  ").allowed_user_ids == (1,)  # type: ignore[arg-type]


def test_allowed_user_ids_keeps_the_owner_first_and_unique() -> None:
    # Listing the owner again must not duplicate them in the filter.
    cfg = Config(**_BASE, additional_telegram_user_ids="1,222")  # type: ignore[arg-type]
    assert cfg.allowed_user_ids == (1, 222)


def test_additional_user_ids_reject_non_numeric() -> None:
    with pytest.raises(ValidationError):
        Config(**_BASE, additional_telegram_user_ids="222,@bob")  # type: ignore[arg-type]


def test_additional_user_ids_reject_non_positive() -> None:
    # A negative id is a chat id pasted into the wrong variable.
    with pytest.raises(ValidationError):
        Config(**_BASE, additional_telegram_user_ids="-1001234567890")  # type: ignore[arg-type]


# --- ALLOWED_TELEGRAM_CHAT_ID: the forum supergroup (ADR-0010) -----------------


def test_chat_id_accepts_a_supergroup_id() -> None:
    cfg = Config(**_BASE, allowed_telegram_chat_id=-1004345919833)  # type: ignore[arg-type]
    assert cfg.allowed_telegram_chat_id == -1004345919833


def test_chat_id_blank_means_unset() -> None:
    assert Config(**_BASE, allowed_telegram_chat_id=" ").allowed_telegram_chat_id is None  # type: ignore[arg-type]


def test_chat_id_rejects_a_basic_group_id() -> None:
    # The pre-Topics id of a group that was later upgraded: it looks valid and
    # silently matches nothing. It must fail at boot, and say why.
    with pytest.raises(ValidationError, match="-100"):
        Config(**_BASE, allowed_telegram_chat_id=-5041599920)  # type: ignore[arg-type]


def test_chat_id_rejects_a_user_id() -> None:
    with pytest.raises(ValidationError):
        Config(**_BASE, allowed_telegram_chat_id=123456)  # type: ignore[arg-type]


def test_scrub_removes_only_balam_settings() -> None:
    from balam.config import scrub_own_settings_from_env

    env = {
        "TELEGRAM_BOT_TOKEN": "123:secret",
        "ANTHROPIC_API_KEY": "sk-x",
        "allowed_telegram_user_id": "1",  # pydantic-settings matches case-insensitively
        "PATH": "/usr/bin",
        "HOME": "/home/x",
        "CLAUDE_CONFIG_DIR": "/home/x/.claude-b",
        "GH_CONFIG_DIR": "/home/x/.config/gh-b",
        "NOTION_TOKEN": "kept-for-mcp",
    }

    removed = scrub_own_settings_from_env(env)

    assert sorted(removed) == [
        "ANTHROPIC_API_KEY",
        "TELEGRAM_BOT_TOKEN",
        "allowed_telegram_user_id",
    ]
    assert env == {
        "PATH": "/usr/bin",
        "HOME": "/home/x",
        "CLAUDE_CONFIG_DIR": "/home/x/.claude-b",
        "GH_CONFIG_DIR": "/home/x/.config/gh-b",
        "NOTION_TOKEN": "kept-for-mcp",
    }


def test_scrub_defaults_to_process_env(monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    from balam.config import scrub_own_settings_from_env

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:secret")
    monkeypatch.setenv("BALAM_UNRELATED_MARKER", "stay")

    scrub_own_settings_from_env()

    assert "TELEGRAM_BOT_TOKEN" not in os.environ
    assert os.environ["BALAM_UNRELATED_MARKER"] == "stay"
