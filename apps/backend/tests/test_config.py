"""Backend-selection + SDK auth settings (ADR-0013)."""

from pathlib import Path
from typing import Any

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


def _scrub_config(make: Any, tmp_path: Path, *files: str, **overrides: object) -> Config:
    paths = []
    for index, body in enumerate(files):
        path = tmp_path / f"env{index}"
        path.write_text(body)
        paths.append(str(path))
    return make(balam_env_files=":".join(paths) or str(tmp_path / "absent"), **overrides)


def test_scrub_removes_balam_settings(make_config: Any, tmp_path: Path) -> None:
    from balam.config import scrub_agent_env

    env = {
        "TELEGRAM_BOT_TOKEN": "123:secret",
        "ANTHROPIC_API_KEY": "sk-x",
        "allowed_telegram_user_id": "1",  # pydantic-settings matches case-insensitively
        "PATH": "/usr/bin",
        "HOME": "/home/x",
        "CLAUDE_CONFIG_DIR": "/home/x/.claude-b",
        "GH_CONFIG_DIR": "/home/x/.config/gh-b",
        "NOTION_TOKEN": "not-in-any-file",
    }

    removed = scrub_agent_env(_scrub_config(make_config, tmp_path), environ=env)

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
        "NOTION_TOKEN": "not-in-any-file",
    }


def test_scrub_removes_every_key_of_every_env_file(make_config: Any, tmp_path: Path) -> None:
    from balam.config import scrub_agent_env

    config = _scrub_config(
        make_config,
        tmp_path,
        "INBOX_INTEGRATION_SECRET=s3cret\n# COMMENTED=1\nexport INBOX_TOKEN_CHASKA='t'\n",
        "BALAM_PUBLIC_URL=https://x\nSOME_OTHER=1\n",
    )
    env = {
        "INBOX_INTEGRATION_SECRET": "s3cret",
        "INBOX_TOKEN_CHASKA": "t",
        "SOME_OTHER": "1",
        "COMMENTED": "stays",
        "UNLISTED": "stays",
    }

    removed = scrub_agent_env(config, environ=env)

    assert sorted(removed) == ["INBOX_INTEGRATION_SECRET", "INBOX_TOKEN_CHASKA", "SOME_OTHER"]
    assert env == {"COMMENTED": "stays", "UNLISTED": "stays"}


def test_scrub_reads_an_etc_style_override(make_config: Any, tmp_path: Path) -> None:
    from balam.config import scrub_agent_env

    etc = tmp_path / "etc" / "balam" / "francis"
    etc.mkdir(parents=True)
    (etc / "balam.env").write_text("INBOX_TOKEN_CHASKA=t\n")
    (etc / "public.env").write_text("PUBLIC_ONLY=1\n")
    config = make_config(balam_env_files=f"{etc}/balam.env:{etc}/public.env")
    env = {"INBOX_TOKEN_CHASKA": "t", "PUBLIC_ONLY": "1", "PATH": "/bin"}

    scrub_agent_env(config, environ=env)

    assert env == {"PATH": "/bin"}


def test_scrub_default_files_are_the_repo_env_files(make_config: Any) -> None:
    from balam.config import DEFAULT_ENV_FILES

    config = make_config()
    assert config.env_files == DEFAULT_ENV_FILES
    assert DEFAULT_ENV_FILES[0].endswith("/.env")
    assert DEFAULT_ENV_FILES[1].endswith("/deploy/balam.env")


def test_scrub_removes_config_yaml_references(make_config: Any, tmp_path: Path) -> None:
    from balam.config import scrub_agent_env

    env = {"NOTION_TOKEN": "n", "PATH": "/bin"}

    scrub_agent_env(_scrub_config(make_config, tmp_path), ["NOTION_TOKEN"], environ=env)

    assert env == {"PATH": "/bin"}


def test_scrub_keeps_the_keep_list_even_when_listed(make_config: Any, tmp_path: Path) -> None:
    from balam.config import scrub_agent_env

    keep = {
        "PATH": "/bin",
        "HOME": "/h",
        "GOPATH": "/h/go",
        "CLAUDE_CONFIG_DIR": "/h/.claude",
        "GH_CONFIG_DIR": "/h/.config/gh",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TZ": "UTC",
        "HTTPS_PROXY": "http://p",
        "no_proxy": "localhost",
    }
    config = _scrub_config(make_config, tmp_path, "".join(f"{k}=x\n" for k in keep))
    env = dict(keep)

    removed = scrub_agent_env(config, ["PATH", "LC_ALL"], environ=env)

    assert removed == []
    assert env == keep


def test_scrub_keeps_passthrough_names(make_config: Any, tmp_path: Path) -> None:
    from balam.config import scrub_agent_env

    config = _scrub_config(
        make_config,
        tmp_path,
        "GITLAB_TOKEN=g\nINBOX_TOKEN_CHASKA=t\n",
        balam_agent_env_passthrough="GITLAB_TOKEN, NOTION_TOKEN",
    )
    env = {"GITLAB_TOKEN": "g", "INBOX_TOKEN_CHASKA": "t", "NOTION_TOKEN": "n"}

    scrub_agent_env(config, ["NOTION_TOKEN"], environ=env)

    assert env == {"GITLAB_TOKEN": "g", "NOTION_TOKEN": "n"}


def test_scrub_defaults_to_process_env(
    monkeypatch: pytest.MonkeyPatch, make_config: Any, tmp_path: Path
) -> None:
    import os

    from balam.config import scrub_agent_env

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:secret")
    monkeypatch.setenv("BALAM_UNRELATED_MARKER", "stay")
    config = _scrub_config(make_config, tmp_path)

    scrub_agent_env(config)

    assert "TELEGRAM_BOT_TOKEN" not in os.environ
    assert os.environ["BALAM_UNRELATED_MARKER"] == "stay"


@pytest.mark.parametrize("value", ["1BAD", "A-B", "TELEGRAM_BOT_TOKEN"])
def test_passthrough_rejects_bad_names(make_config: Any, value: str) -> None:
    with pytest.raises(ValidationError):
        make_config(balam_agent_env_passthrough=value)


def test_passthrough_rejects_an_integration_secret(make_config: Any) -> None:
    from balam.config import passthrough_problems

    config = make_config(balam_agent_env_passthrough="GITLAB_TOKEN,INBOX_SECRET")

    assert passthrough_problems(config, {"INBOX_SECRET"}) == [
        "BALAM_AGENT_ENV_PASSTHROUGH: INBOX_SECRET is an integration secret and never "
        "reaches the agent"
    ]
    assert passthrough_problems(config, set()) == []


def test_env_files_must_be_absolute(make_config: Any) -> None:
    with pytest.raises(ValidationError):
        make_config(balam_env_files="/etc/balam/main/balam.env:relative.env")


# --- privilege separation (ADR-0019) ------------------------------------------------


def test_agent_user_unset_by_default(make_config: Any) -> None:
    config = make_config()
    assert config.balam_agent_user is None and config.split_mode is False
    assert config.balam_agent_helper == "/usr/local/libexec/balam-agent"
    assert config.balam_agent_launcher == "/usr/local/libexec/balam-agent-claude"


@pytest.mark.parametrize("name", ["Foursy", "1abc", "a b", "x" * 33, "../x"])
def test_agent_user_must_be_a_user_name(make_config: Any, name: str) -> None:
    with pytest.raises(ValidationError):
        make_config(balam_agent_user=name)


def test_agent_user_blank_is_unset(make_config: Any) -> None:
    assert make_config(balam_agent_user=" ").balam_agent_user is None


@pytest.mark.parametrize("field", ["balam_agent_helper", "balam_agent_launcher"])
def test_helper_paths_must_be_absolute(make_config: Any, field: str) -> None:
    with pytest.raises(ValidationError):
        make_config(**{field: "balam-agent"})


def _split(make_config: Any, **overrides: object) -> Config:
    base: dict[str, object] = {
        "balam_agent_user": "nosuchuser-x",
        "balam_env_files": "/etc/balam/main/balam.env",
    }
    base.update(overrides)
    return make_config(**base)


def test_split_mode_accepts_a_clean_config(make_config: Any) -> None:
    assert _split(make_config).split_mode is True


def test_split_mode_refuses_cli_path(make_config: Any) -> None:
    with pytest.raises(ValidationError, match="BALAM_AGENT_CLI"):
        _split(make_config, claude_sdk_cli_path="/home/x/.local/bin/claude")


def test_split_mode_refuses_api_key(make_config: Any) -> None:
    with pytest.raises(ValidationError, match="ANTHROPIC_API_KEY"):
        _split(make_config, anthropic_api_key="sk-x")


def test_split_mode_refuses_passthrough(make_config: Any) -> None:
    with pytest.raises(ValidationError, match="BALAM_AGENT_ENV_PASSTHROUGH"):
        _split(make_config, balam_agent_env_passthrough="GITLAB_TOKEN")


def test_split_mode_refuses_env_files_in_the_agent_home(make_config: Any) -> None:
    import getpass
    import pwd

    me = getpass.getuser()
    home = pwd.getpwnam(me).pw_dir
    with pytest.raises(ValidationError, match="agent user's home"):
        _split(make_config, balam_agent_user=me, balam_env_files=f"{home}/balam/.env")
