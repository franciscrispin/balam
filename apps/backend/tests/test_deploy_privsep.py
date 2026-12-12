"""deploy/install-privsep.sh and its templates (ADR-0019).

The installer itself needs root and a real host; these tests source it (which only
defines functions) and exercise the pure parts: template rendering, the unit names
per profile, and the root-owned-tree check.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[3] / "deploy"
SCRIPT = DEPLOY / "install-privsep.sh"
PRIVSEP = DEPLOY / "privsep"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def _bash(snippet: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-c", f'. "{SCRIPT}"; {snippet}', "bash", *args],
        capture_output=True,
        text=True,
        check=False,
    )


def test_script_parses() -> None:
    assert subprocess.run(["bash", "-n", str(SCRIPT)], check=False).returncode == 0


def test_sourcing_does_not_run_main() -> None:
    result = _bash("echo sourced")
    assert result.returncode == 0, result.stderr
    assert result.stdout == "sourced\n"


TEMPLATES = {
    "sudoers.in": ["AGENT_USER=owner"],
    "privsep.conf.in": ["SVC=balam-work", "P=work", "AGENT_USER=owner"],
    "opencode-privsep.conf.in": ["AGENT_USER=owner"],
    "cloudflared-privsep.conf.in": [
        "SVC=balam-work",
        "P=work",
        "CLOUDFLARED=/usr/local/bin/cloudflared",
        "TUNNEL_NAME=balam-work",
    ],
}


def test_every_template_is_covered() -> None:
    assert {p.name for p in PRIVSEP.glob("*.in")} == set(TEMPLATES)


@pytest.mark.parametrize("name", sorted(TEMPLATES))
def test_templates_render_without_leftover_tokens(name: str) -> None:
    result = _bash('privsep_render "$@"', str(PRIVSEP / name), *TEMPLATES[name])
    assert result.returncode == 0, result.stderr
    assert "@" not in result.stdout.replace("%balam-svc", "")
    assert "owner" in result.stdout or "balam-work" in result.stdout


def test_render_fails_on_a_missing_token() -> None:
    result = _bash('privsep_render "$@"', str(PRIVSEP / "privsep.conf.in"), "SVC=balam-work")
    assert result.returncode != 0
    assert "@AGENT_USER@" in result.stderr and "@P@" in result.stderr


def test_sudoers_rule_names_only_the_helper() -> None:
    out = _bash('privsep_render "$@"', str(PRIVSEP / "sudoers.in"), "AGENT_USER=owner").stdout
    rule = [line for line in out.splitlines() if line.startswith("%balam-svc")]
    assert rule == ["%balam-svc ALL=(owner) NOPASSWD: BALAM_AGENT"]
    assert "Cmnd_Alias BALAM_AGENT = /usr/local/libexec/balam-agent\n" in out
    assert "!setenv" in out and "env_reset" in out


def test_privsep_dropin_resets_the_base_unit() -> None:
    out = _bash(
        'privsep_render "$@"',
        str(PRIVSEP / "privsep.conf.in"),
        "SVC=balam-work",
        "P=work",
        "AGENT_USER=owner",
    ).stdout
    lines = out.splitlines()
    for key in ("EnvironmentFile", "Environment", "ExecStart"):
        assert f"{key}=" in lines, key
    assert "User=balam-work" in lines
    assert "Environment=BALAM_AGENT_USER=owner" in lines
    assert "ExecStart=/opt/balam/work/apps/backend/.venv/bin/balam" in lines
    # A port below 1024, which the agent user cannot squat while Balam is down.
    assert "AmbientCapabilities=CAP_NET_BIND_SERVICE" in lines
    # The agent's variables are not set for the service any more.
    assert not any(
        line.startswith(("Environment=CLAUDE_CONFIG_DIR", "Environment=GH_CONFIG_DIR"))
        for line in lines
    )
    for hardening in ("NoNewPrivileges=", "ProtectHome=", "PrivateTmp=", "ProtectSystem="):
        assert not any(line.startswith(hardening) for line in lines), hardening


@pytest.mark.parametrize(
    ("profile", "svc", "unit"),
    [("main", "balam", "balam.service"), ("work", "balam-work", "balam@work.service")],
)
def test_names_per_profile(profile: str, svc: str, unit: str) -> None:
    result = _bash('privsep_names "$1"; echo "$SVC $UNIT $DROPIN_DIR"', profile)
    assert result.stdout.split() == [svc, unit, f"/etc/systemd/system/{unit}.d"]


def test_root_owned_tree_refuses_a_user_owned_dir(tmp_path: Path) -> None:
    # The test runs unprivileged, so tmp_path is not root-owned.
    result = _bash('privsep_root_owned_tree "$1"', str(tmp_path))
    assert result.returncode != 0


def test_main_refuses_to_run_unprivileged() -> None:
    result = subprocess.run(
        ["bash", str(SCRIPT), "work"], capture_output=True, text=True, check=False
    )
    if result.returncode == 0:  # pragma: no cover - only as root
        pytest.skip("running as root")
    assert "run as root" in result.stderr


def test_main_rejects_unknown_options() -> None:
    result = subprocess.run(
        ["bash", str(SCRIPT), "--bogus"], capture_output=True, text=True, check=False
    )
    assert result.returncode == 1
    assert "unknown option" in result.stderr


def _selftest_check(tmp_path: Path, report: str) -> subprocess.CompletedProcess[str]:
    profile = tmp_path / "main.env"
    profile.write_text("HOME=/home/owner\nPATH=/usr/bin\nBALAM_AGENT_CLI=/x\n")
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    # An agent can write the directory the admin happens to run the installer from.
    (cwd / "json.py").write_text("print('PLANTED')\nraise SystemExit(0)\n")
    return subprocess.run(
        ["bash", "-c", f'. "{SCRIPT}"; privsep_check_selftest owner "$1"', "bash", str(profile)],
        capture_output=True,
        text=True,
        check=False,
        cwd=cwd,
        env={"PATH": "/usr/bin:/bin", "BALAM_SELFTEST": report},
    )


def test_selftest_check_ignores_modules_in_the_current_directory(tmp_path: Path) -> None:
    report = json.dumps({"user": "owner", "env_names": ["HOME", "USER"], "cli_executable": True})
    result = _selftest_check(tmp_path, report)
    assert "PLANTED" not in result.stdout
    assert result.returncode == 0, result.stderr


def test_selftest_check_refuses_extra_names(tmp_path: Path) -> None:
    names = ["HOME", "TELEGRAM_BOT_TOKEN"]
    report = json.dumps({"user": "owner", "env_names": names, "cli_executable": True})
    result = _selftest_check(tmp_path, report)
    assert "PLANTED" not in result.stdout
    assert result.returncode == 1 and "TELEGRAM_BOT_TOKEN" in result.stderr


def test_root_owned_tool_accepts_a_system_binary() -> None:
    # /bin/sh is a symlink on most systems (and /bin itself on merged-/usr ones).
    for tool in ("/usr/bin/env", "/bin/sh"):
        result = _bash('privsep_root_owned_tool "$1"', tool)
        assert result.returncode == 0, (tool, result.stderr)


def test_root_owned_tool_refuses_a_user_owned_file(tmp_path: Path) -> None:
    tool = tmp_path / "uv"
    tool.write_text("#!/bin/sh\n")
    tool.chmod(0o755)
    assert _bash('privsep_root_owned_tool "$1"', str(tool)).returncode != 0


def test_root_owned_tool_refuses_a_link_the_owner_can_repoint(tmp_path: Path) -> None:
    # Root-owned target, but the link lives where the owner can replace it.
    link = tmp_path / "bun"
    link.symlink_to("/usr/bin/env")
    assert _bash('privsep_root_owned_tool "$1"', str(link)).returncode != 0


def test_root_owned_tool_refuses_missing_and_relative_paths() -> None:
    assert _bash('privsep_root_owned_tool "$1"', "/nonexistent/uv").returncode != 0
    assert _bash('privsep_root_owned_tool "$1"', "usr/bin/env").returncode != 0


def test_opencode_env_carries_only_the_server_credentials(tmp_path: Path) -> None:
    env = tmp_path / "balam.env"
    env.write_text(
        "TELEGRAM_BOT_TOKEN=123:abc\n"
        "OPENCODE_SERVER_USERNAME=opencode\n"
        "OPENCODE_SERVER_PASSWORD=rotated\n"
        "INBOX_INTEGRATION_SECRET=s\n"
    )
    result = _bash('privsep_opencode_env "$1"', str(env))
    assert result.returncode == 0, result.stderr
    lines = [line for line in result.stdout.splitlines() if not line.startswith("#")]
    assert lines == ["OPENCODE_SERVER_USERNAME=opencode", "OPENCODE_SERVER_PASSWORD=rotated"]


def test_opencode_env_is_rendered_on_every_run() -> None:
    # A rotated password must reach the OpenCode server too: no "keep the
    # existing file" branch for opencode.env.
    text = SCRIPT.read_text()
    block = text[text.index("local oc=/etc/balam/main/opencode.env") :]
    block = block[: block.index("systemctl daemon-reload")]
    assert "privsep_opencode_env" in block and '[ ! -f "$oc" ] ||' in block


@pytest.mark.parametrize(
    ("balam_env", "public_env", "port"),
    [
        ("", "", "3000"),
        ("BALAM_PORT=930\n", "", "930"),
        ("", "BALAM_PORT=931\n", "931"),
        ("BALAM_PORT=932\n", "BALAM_PORT=4000\n", "4000"),  # public.env loads last
        ('BALAM_PORT="933"\n', "", "933"),
    ],
)
def test_balam_port_reads_the_env_files_in_load_order(
    tmp_path: Path, balam_env: str, public_env: str, port: str
) -> None:
    (tmp_path / "balam.env").write_text(balam_env)
    if public_env:
        (tmp_path / "public.env").write_text(public_env)
    result = _bash('privsep_balam_port "$1"', str(tmp_path))
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == port
