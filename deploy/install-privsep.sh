#!/usr/bin/env bash
# Install (or update) one privilege-separated Balam instance (ADR-0019).
#
#   /opt/balam/<profile>/deploy/install-privsep.sh <profile> \
#       [--start] [--update <commit>] [--accept-owner-root] [--owner <user>]
#
# Run as root, from a root-owned clone at /opt/balam/<profile> — never from an
# agent-editable checkout. <profile> is "main" for the primary instance
# (balam.service) and the instance name for an extra one (balam@<name>.service).
#
# What it does, in order, stopping at the first failure:
#   1. refuses a clone that is not root-owned, or a bad profile;
#   2. refuses an owner (the agent user) that is root-equivalent — a
#      passwordless sudo rule, or the docker/lxd group — unless
#      --accept-owner-root (only while migrating; see deploy/README.md);
#   3. creates the group balam-svc and the service user (balam / balam-<p>);
#   4. builds the backend venv and the Mini App as root, then makes the clone
#      root:root and not group/other-writable;
#   5. installs the helper, the launcher and the sudoers rule (visudo-checked);
#   6. renders /etc/balam/agent/<p>.env, the agent's environment (an existing
#      file is kept; the difference is shown);
#   7. creates /etc/balam/<p>/ and stops if the instance's secrets are not in
#      place yet — it never copies secrets itself;
#   8. renders the systemd drop-ins (and, for main in OpenCode mode,
#      /etc/balam/main/opencode.env from balam.env, on every run), reloads
#      systemd, and runs the helper's selftest as the service user;
#   9. restarts the instance (and OpenCode, if its credentials changed), with
#      --start or --update only.
#
# --update <commit> first fetches and checks out <commit>. Only use it for a
# commit someone has reviewed: agents can push to origin, so review is the
# security boundary.
#
# The owner defaults to the BALAM_AGENT_USER of an existing drop-in, else the
# User= of the installed base unit; --owner sets it explicitly.
#
# Sourcing this file only defines its functions (the render test uses them).
set -euo pipefail

PRIVSEP_HELPER=/usr/local/libexec/balam-agent
PRIVSEP_LAUNCHER=/usr/local/libexec/balam-agent-claude
PRIVSEP_SUDOERS=/etc/sudoers.d/balam-agent
PRIVSEP_SVC_GROUP=balam-svc
#: Keys balam.env must not set: EnvironmentFile= beats the drop-in's Environment=.
PRIVSEP_REFUSED_KEYS=(BALAM_AGENT_USER BALAM_AGENT_HELPER BALAM_AGENT_LAUNCHER
  BALAM_AGENT_ENV_PASSTHROUGH BALAM_CONFIG_PATH BALAM_DB_PATH BALAM_ENV_FILES
  CLAUDE_SDK_CLI_PATH ANTHROPIC_API_KEY CLAUDE_CONFIG_DIR GH_CONFIG_DIR)

privsep_die() {
  echo "install-privsep: $*" >&2
  exit 1
}

privsep_step() { printf '\n==> %s\n' "$*"; }

# privsep_render <template> [TOKEN=value ...]  -> stdout
# Fails if any @TOKEN@ is left, like lib.sh's balam_render.
privsep_render() {
  local template=$1 kv out leftover
  shift
  local -a script=()
  for kv in "$@"; do
    script+=(-e "s|@${kv%%=*}@|${kv#*=}|g")
  done
  if [ ${#script[@]} -eq 0 ]; then
    out=$(cat "$template")
  else
    out=$(sed "${script[@]}" "$template")
  fi
  leftover=$(printf '%s\n' "$out" | grep -o '@[A-Z_]\+@' | sort -u | tr '\n' ' ' || true)
  if [ -n "$leftover" ]; then
    echo "unsubstituted token(s) in $(basename "$template"): $leftover" >&2
    return 1
  fi
  printf '%s\n' "$out"
}

# privsep_install_text <dest> <owner:group> <mode>  (content on stdin)
privsep_install_text() {
  local tmp
  tmp=$(mktemp)
  cat >"$tmp"
  install -o "${2%%:*}" -g "${2#*:}" -m "$3" "$tmp" "$1"
  rm -f "$tmp"
}

# The service user and the unit names for a profile.
privsep_names() {
  local p=$1
  if [ "$p" = main ]; then
    SVC=balam
    UNIT=balam.service
    BASE_UNIT=/etc/systemd/system/balam.service
    TUNNEL_UNIT='cloudflared-balam.service'
    TUNNEL_BASE=/etc/systemd/system/cloudflared-balam.service
  else
    SVC=balam-$p
    UNIT=balam@$p.service
    BASE_UNIT=/etc/systemd/system/balam@.service
    TUNNEL_UNIT=cloudflared-balam@$p.service
    TUNNEL_BASE=/etc/systemd/system/cloudflared-balam@.service
  fi
  DROPIN_DIR=/etc/systemd/system/$UNIT.d
}

# privsep_root_owned_tree <dir>: dir and every parent root-owned, not g/o-writable.
privsep_root_owned_tree() {
  local d
  d=$(readlink -f -- "$1")
  while :; do
    [ "$(stat -c %u "$d")" = 0 ] || return 1
    case "$(stat -c %A "$d")" in
      ?????w???? | ????????w?) return 1 ;;
    esac
    [ "$d" = / ] && return 0
    d=$(dirname -- "$d")
  done
}

# privsep_root_owned_path <path>: path and each literal parent root-owned and,
# symlinks aside, not group/other-writable. Unlike privsep_root_owned_tree it
# does not resolve symlinks first, so the links themselves are checked.
privsep_root_owned_path() {
  local d=$1
  while :; do
    [ "$(stat -c %u -- "$d")" = 0 ] || return 1
    case "$(stat -c %A -- "$d")" in
      l*) ;;
      ?????w???? | ????????w?) return 1 ;;
    esac
    [ "$d" = / ] && return 0
    d=$(dirname -- "$d")
  done
}

# privsep_root_owned_tool <absolute path>: an executable that only root can
# change: every symlink on the way to it, the directories each one sits in, and
# the file itself. The installer runs uv and bun as root, so a tool the owner
# can swap (a link into ~/.bun or ~/.local/bin) would hand an agent root.
privsep_root_owned_tool() {
  local p=$1 target hops=0
  case "$p" in /*) ;; *) return 1 ;; esac
  [ -x "$p" ] || return 1
  while :; do
    privsep_root_owned_path "$p" || return 1
    privsep_root_owned_tree "$(dirname -- "$p")" || return 1
    [ -L "$p" ] || break
    target=$(readlink -- "$p")
    case "$target" in /*) p=$target ;; *) p=$(dirname -- "$p")/$target ;; esac
    hops=$((hops + 1))
    [ "$hops" -lt 40 ] || return 1
  done
  privsep_root_owned_tree "$p"
}

privsep_main() {
  local profile="" start=0 update="" accept_owner_root=0 owner=""
  while [ $# -gt 0 ]; do
    case "$1" in
      --start) start=1 ;;
      --update)
        [ $# -ge 2 ] || privsep_die "--update needs a commit"
        update=$2
        shift
        ;;
      --accept-owner-root) accept_owner_root=1 ;;
      --owner)
        [ $# -ge 2 ] || privsep_die "--owner needs a user"
        owner=$2
        shift
        ;;
      -h | --help)
        sed -n '2,/^set -euo/p' "${BASH_SOURCE[0]}" | sed -e '$d' -e 's/^# \{0,1\}//'
        return 0
        ;;
      -*) privsep_die "unknown option: $1" ;;
      *)
        [ -z "$profile" ] || privsep_die "give exactly one profile"
        profile=$1
        ;;
    esac
    shift
  done
  [ -n "$profile" ] || privsep_die "usage: install-privsep.sh <profile> [--start] [--update <commit>] [--accept-owner-root] [--owner <user>]"

  # --- 1. where we run from -------------------------------------------------
  privsep_step "checking the clone and the profile"
  [ "$(id -u)" = 0 ] || privsep_die "run as root (from the admin account: sudo $0 $profile ...)"
  printf '%s' "$profile" | grep -qE '^[a-z][a-z0-9-]{0,20}$' ||
    privsep_die "profile must be lowercase letters, digits and dashes, starting with a letter: '$profile'"
  local root script_dir
  root=/opt/balam/$profile
  script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
  [ "$script_dir" = "$(readlink -f -- "$root")/deploy" ] ||
    privsep_die "run the copy in $root/deploy, not $script_dir (a root-owned clone; see deploy/README.md)"
  privsep_root_owned_tree "$root" ||
    privsep_die "$root (or a parent) is not root-owned and closed to group/other writes"
  if [ "$profile" != main ] && [ -e /etc/systemd/system/balam@main.service.d ]; then
    privsep_die "an extra instance named 'main' exists; 'main' is the primary's profile"
  fi
  privsep_names "$profile"

  # The owner: --owner, else the drop-in's, else the base unit's User=.
  if [ -z "$owner" ] && [ -f "$DROPIN_DIR/privsep.conf" ]; then
    owner=$(sed -n 's/^Environment=BALAM_AGENT_USER=//p' "$DROPIN_DIR/privsep.conf" | tail -1)
  fi
  if [ -z "$owner" ] && [ -f "$BASE_UNIT" ]; then
    owner=$(sed -n 's/^User=//p' "$BASE_UNIT" | tail -1)
  fi
  [ -n "$owner" ] || privsep_die "cannot tell who the agents run as; pass --owner <user>"
  printf '%s' "$owner" | grep -qE '^[a-z_][a-z0-9_-]{0,31}$' || privsep_die "bad owner '$owner'"
  getent passwd "$owner" >/dev/null || privsep_die "no such user '$owner'"
  [ "$owner" != root ] || privsep_die "the owner must not be root"
  [ "$owner" != "$SVC" ] || privsep_die "the owner must not be the service user"
  echo "    profile $profile, service user $SVC, agents run as $owner, unit $UNIT"

  # --- 2. is the owner root-equivalent? -----------------------------------------
  privsep_step "checking whether $owner can become root"
  local groups reasons=()
  groups=" $(id -nG "$owner") "
  case "$groups" in *" docker "*) reasons+=("is in the docker group") ;; esac
  case "$groups" in *" lxd "*) reasons+=("is in the lxd group") ;; esac
  if sudo -l -U "$owner" 2>/dev/null | grep -q 'NOPASSWD'; then
    reasons+=("has a passwordless sudo rule (e.g. /etc/sudoers.d/010_pi-nopasswd)")
  fi
  if [ ${#reasons[@]} -gt 0 ]; then
    printf '    %s %s\n' "$owner" "${reasons[@]}" >&2
    echo "    An agent runs as $owner, so it can become root and read everything this split" >&2
    echo "    moves out of its reach. The split is then bookkeeping, not protection." >&2
    if [ "$accept_owner_root" = 1 ]; then
      echo "    --accept-owner-root: continuing (runbook step 11 must remove the reason)." >&2
    else
      privsep_die "refusing; fix the above, or pass --accept-owner-root while migrating"
    fi
  elif [ "${groups#* sudo }" != "$groups" ]; then
    echo "    WARNING: $owner is in the sudo group (with a password). An agent can capture" >&2
    echo "             that password from the owner's shell; remove it if you can." >&2
  fi

  # --- 3. users -------------------------------------------------------------
  privsep_step "service user $SVC"
  getent group "$PRIVSEP_SVC_GROUP" >/dev/null || addgroup --system "$PRIVSEP_SVC_GROUP"
  if ! id "$SVC" >/dev/null 2>&1; then
    adduser --system --group --home "/var/lib/balam/$profile" --no-create-home \
      --shell /usr/sbin/nologin "$SVC"
  fi
  id -nG "$SVC" | tr ' ' '\n' | grep -qx "$PRIVSEP_SVC_GROUP" || adduser "$SVC" "$PRIVSEP_SVC_GROUP"

  # --- 4. build as root -----------------------------------------------------
  if [ -n "$update" ]; then
    privsep_step "checking out $update"
    git -C "$root" fetch --quiet origin
    git -C "$root" -c advice.detachedHead=false checkout --quiet --detach "$update"
  fi
  privsep_step "building $root as root"
  local tool
  for tool in /usr/local/bin/uv /usr/local/bin/bun; do
    privsep_root_owned_tool "$tool" ||
      privsep_die "$tool is missing, or it (or a link or directory on the way to it) is not root-owned and closed to group/other writes: install a root-owned copy (runbook step 2), never a link to the owner's"
  done
  install -d -o root -g root -m 0755 /opt/uv /opt/uv/python
  (
    cd "$root/apps/backend"
    UV_PYTHON_INSTALL_DIR=/opt/uv/python UV_PYTHON_DOWNLOADS=automatic \
      UV_CACHE_DIR=/root/.cache/uv /usr/local/bin/uv sync --frozen --no-dev --quiet
  )
  (
    cd "$root"
    # shellcheck disable=SC2030 # meant to be local to this build
    PATH=/usr/local/bin:/usr/bin:/bin
    export PATH
    bun install --frozen-lockfile >/dev/null
    bun run build >/dev/null
  )
  chown -R root:root "$root" /opt/uv/python
  chmod -R go-w "$root" /opt/uv/python

  # --- 5. helper, launcher, sudoers -------------------------------------------
  privsep_step "helper, launcher and sudoers rule"
  install -o root -g root -m 0755 "$root/apps/backend/src/balam/agent_helper.py" "$PRIVSEP_HELPER"
  install -o root -g root -m 0755 "$root/deploy/privsep/balam-agent-claude" "$PRIVSEP_LAUNCHER"
  local sudoers_tmp
  sudoers_tmp=$(mktemp)
  privsep_render "$root/deploy/privsep/sudoers.in" "AGENT_USER=$owner" >"$sudoers_tmp"
  if [ -f "$PRIVSEP_SUDOERS" ] && ! cmp -s "$sudoers_tmp" "$PRIVSEP_SUDOERS"; then
    local other
    other=$(sed -n 's/^%balam-svc ALL=(\([^)]*\)).*/\1/p' "$PRIVSEP_SUDOERS")
    [ "$other" = "$owner" ] || {
      rm -f "$sudoers_tmp"
      privsep_die "$PRIVSEP_SUDOERS already lets balam-svc run as '$other'; one owner per host"
    }
  fi
  visudo -cf "$sudoers_tmp" >/dev/null || {
    rm -f "$sudoers_tmp"
    privsep_die "visudo rejected the rendered sudoers rule (sudo older than 1.8.29?)"
  }
  install -o root -g root -m 0440 "$sudoers_tmp" "$PRIVSEP_SUDOERS"
  rm -f "$sudoers_tmp"
  visudo -c >/dev/null || privsep_die "visudo -c fails after installing $PRIVSEP_SUDOERS — fix sudoers now"

  # --- 6. the agent profile --------------------------------------------------
  privsep_step "agent profile /etc/balam/agent/$profile.env"
  install -d -o root -g root -m 0755 /etc/balam /etc/balam/agent
  local profile_tmp
  profile_tmp=$(mktemp)
  privsep_agent_profile "$profile" "$owner" "$root" >"$profile_tmp"
  local agent_profile=/etc/balam/agent/$profile.env
  if [ -f "$agent_profile" ]; then
    if ! cmp -s "$profile_tmp" "$agent_profile"; then
      echo "    keeping the existing file; what this run would render differs:"
      diff -u "$agent_profile" "$profile_tmp" | sed 's/^/    /' || true
    fi
  else
    install -o root -g "$owner" -m 0640 "$profile_tmp" "$agent_profile"
    sed 's/^/    /' "$agent_profile"
  fi
  rm -f "$profile_tmp"
  chown "root:$owner" "$agent_profile"
  chmod 0640 "$agent_profile"

  # --- 7. the instance's secrets and state -----------------------------------
  privsep_step "/etc/balam/$profile and /var/lib/balam/$profile"
  install -d -o root -g "$SVC" -m 0750 "/etc/balam/$profile"
  install -d -o root -g root -m 0755 /var/lib/balam
  install -d -o "$SVC" -g "$SVC" -m 0700 "/var/lib/balam/$profile"
  local env_file=/etc/balam/$profile/balam.env
  if [ ! -f "$env_file" ] || [ ! -f "/etc/balam/$profile/config.yaml" ]; then
    echo
    echo "Stopping here: $env_file or /etc/balam/$profile/config.yaml is missing."
    echo "Copy the instance's secrets and state (deploy/README.md, runbook step 5), then re-run."
    echo "Nothing so far has touched the running $UNIT."
    return 0
  fi
  local key bad=()
  for key in "${PRIVSEP_REFUSED_KEYS[@]}"; do
    grep -qE "^[[:space:]]*(export[[:space:]]+)?${key}[[:space:]]*=" "$env_file" && bad+=("$key")
  done
  if [ ${#bad[@]} -gt 0 ]; then
    case " ${bad[*]} " in
      *" ANTHROPIC_API_KEY "*)
        echo "    ANTHROPIC_API_KEY: move it to $agent_profile (the agent's CLI needs it), then remove it here" >&2
        ;;
    esac
    privsep_die "$env_file sets ${bad[*]}: remove them (EnvironmentFile= would override the drop-in)"
  fi
  local port floor
  port=$(privsep_balam_port "/etc/balam/$profile")
  floor=$(cat /proc/sys/net/ipv4/ip_unprivileged_port_start 2>/dev/null || echo 1024)
  if ! [ "$port" -lt "$floor" ] 2>/dev/null; then
    echo "    BALAM_PORT is $port: $owner (and so an agent) can bind it while Balam is down," >&2
    echo "    and receive onehub's INBOX_INTEGRATION_SECRET and the Mini App traffic." >&2
    privsep_die "set BALAM_PORT in $env_file to a free port below $floor, and point onehub and the tunnel at it (runbook step 5)"
  fi
  local f
  for f in balam.env public.env config.yaml; do
    [ -f "/etc/balam/$profile/$f" ] || continue
    chown "root:$SVC" "/etc/balam/$profile/$f"
    chmod 0640 "/etc/balam/$profile/$f"
  done

  # --- 8. drop-ins, selftest -------------------------------------------------
  privsep_step "systemd drop-ins"
  [ -f "$BASE_UNIT" ] || privsep_die "$BASE_UNIT is not installed; run install.sh / install-instance.sh once first"
  install -d -o root -g root -m 0755 "$DROPIN_DIR"
  privsep_render "$root/deploy/privsep/privsep.conf.in" "SVC=$SVC" "P=$profile" "AGENT_USER=$owner" |
    privsep_install_text "$DROPIN_DIR/privsep.conf" root:root 0644
  echo "    $DROPIN_DIR/privsep.conf"

  if [ -f "$TUNNEL_BASE" ]; then
    local cloudflared tunnel_name
    cloudflared=$(sed -n 's/^ExecStart=\([^ ]*\).*/\1/p' "$TUNNEL_BASE" | tail -1)
    if [ "$profile" = main ]; then
      tunnel_name=$(sed -n 's/^ExecStart=.* tunnel run \([^ ]*\)$/\1/p' "$TUNNEL_BASE" | tail -1)
    else
      tunnel_name=balam-$profile
    fi
    [ -f "/etc/cloudflared/$profile.json" ] ||
      echo "    WARNING: /etc/cloudflared/$profile.json is missing (runbook step 5)" >&2
    [ -f "/etc/cloudflared/$profile.yml" ] ||
      echo "    WARNING: /etc/cloudflared/$profile.yml is missing: move the ingress file there" >&2
    install -d -o root -g root -m 0755 "/etc/systemd/system/$TUNNEL_UNIT.d"
    privsep_render "$root/deploy/privsep/cloudflared-privsep.conf.in" "SVC=$SVC" "P=$profile" \
      "CLOUDFLARED=$cloudflared" "TUNNEL_NAME=$tunnel_name" |
      privsep_install_text "/etc/systemd/system/$TUNNEL_UNIT.d/privsep.conf" root:root 0644
    echo "    /etc/systemd/system/$TUNNEL_UNIT.d/privsep.conf"
  fi

  local backend opencode_changed=0
  backend=$(sed -n 's/^[[:space:]]*AGENT_BACKEND[[:space:]]*=[[:space:]]*//p' "$env_file" | tail -1 | tr -d "\"' ")
  if [ "$profile" = main ] && [ "${backend:-opencode}" = opencode ] &&
    [ -f /etc/systemd/system/balam-opencode.service ]; then
    # Derived from balam.env on every run, so a rotated password reaches both
    # ends: Balam reads balam.env, the OpenCode server this file.
    local oc=/etc/balam/main/opencode.env oc_tmp
    oc_tmp=$(mktemp)
    privsep_opencode_env "$env_file" >"$oc_tmp"
    if [ ! -f "$oc" ] || ! cmp -s "$oc_tmp" "$oc"; then
      install -o root -g "$owner" -m 0640 "$oc_tmp" "$oc"
      opencode_changed=1
      echo "    $oc (from $env_file)"
    fi
    rm -f "$oc_tmp"
    chown "root:$owner" "$oc"
    chmod 0640 "$oc"
    install -d -o root -g root -m 0755 /etc/systemd/system/balam-opencode.service.d
    privsep_render "$root/deploy/privsep/opencode-privsep.conf.in" "AGENT_USER=$owner" |
      privsep_install_text /etc/systemd/system/balam-opencode.service.d/privsep.conf root:root 0644
    echo "    /etc/systemd/system/balam-opencode.service.d/privsep.conf"
  fi
  systemctl daemon-reload

  privsep_step "selftest as $SVC"
  local report
  report=$(sudo -u "$SVC" sudo -n -u "$owner" "$PRIVSEP_HELPER" selftest) ||
    privsep_die "the helper's selftest failed as $SVC"
  BALAM_SELFTEST="$report" privsep_check_selftest "$owner" "$agent_profile" ||
    privsep_die "selftest is not clean"

  # --- 9. restart ------------------------------------------------------------
  if [ "$start" = 1 ] || [ -n "$update" ]; then
    privsep_step "restarting $UNIT"
    systemctl restart "$UNIT"
    [ -f "$TUNNEL_BASE" ] && systemctl restart "$TUNNEL_UNIT"
    [ "$opencode_changed" = 0 ] || systemctl restart balam-opencode.service
    systemctl --no-pager --lines=0 status "$UNIT" || true
  else
    echo
    echo "Installed. Start it with: systemctl restart $UNIT"
    [ ! -f "$TUNNEL_BASE" ] || echo "                      and: systemctl restart $TUNNEL_UNIT"
    [ "$opencode_changed" = 0 ] || echo "                      and: systemctl restart balam-opencode"
  fi
}

# privsep_balam_port <dir>  -> stdout
# BALAM_PORT as the unit sees it: public.env loads after balam.env. Default 3000.
privsep_balam_port() {
  local f port=3000 v
  for f in "$1/balam.env" "$1/public.env"; do
    [ -f "$f" ] || continue
    v=$(sed -n 's/^[[:space:]]*BALAM_PORT[[:space:]]*=[[:space:]]*//p' "$f" | tail -1 | tr -d "\"' ")
    [ -z "$v" ] || port=$v
  done
  printf '%s\n' "$port"
}

# privsep_opencode_env <balam.env>  -> stdout
# The OpenCode server's credentials, and nothing else, from Balam's env file.
privsep_opencode_env() {
  echo "# The OpenCode server's credentials, rendered from $1 by install-privsep.sh"
  echo "# on every run: change them there, then re-run it."
  grep -E '^[[:space:]]*OPENCODE_SERVER_(USERNAME|PASSWORD)[[:space:]]*=' "$1" || true
}

# privsep_check_selftest <owner> <agent profile>  (the report in $BALAM_SELFTEST)
# -I: root must not import a json.py from the current directory, which may be
# one the owner (and so an agent) can write.
privsep_check_selftest() {
  python3 -I - "$1" "$2" <<'PY'
import json
import os
import sys

owner, profile_path = sys.argv[1], sys.argv[2]
report = json.loads(os.environ["BALAM_SELFTEST"])
keys = set()
with open(profile_path, encoding="utf-8") as fh:
    for line in fh:
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            keys.add(line.split("=", 1)[0].strip())
allowed = (keys - {"BALAM_AGENT_CLI", "UMASK"}) | {
    "USER", "LOGNAME", "SHELL", "BALAM_INSTANCE", "BALAM_TOPIC", "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_AGENT_SDK_VERSION", "CLAUDE_CODE_ARTIFACT", "BALAM_AGENT_TURN",
}
extra = sorted(set(report.get("env_names", [])) - allowed)
print(f"    user {report.get('user')}, profile {report.get('profile')}, cli {report.get('cli')}")
print(f"    env: {' '.join(report.get('env_names', []))}")
ok = report.get("user") == owner and not extra and report.get("cli_executable") is True
if extra:
    print(f"    unexpected names: {' '.join(extra)}", file=sys.stderr)
if report.get("cli_executable") is not True:
    print("    BALAM_AGENT_CLI is not executable", file=sys.stderr)
sys.exit(0 if ok else 1)
PY
}

# privsep_agent_profile <profile> <owner> <root>  -> stdout
# The agent's environment, from the same facts deploy/lib.sh derives today.
privsep_agent_profile() {
  local profile=$1 owner=$2 root=$3
  # balam_default_path (lib.sh) reads these two.
  local BALAM_HOME BALAM_GOPATH
  BALAM_HOME=$(getent passwd "$owner" | cut -d: -f6)
  BALAM_GOPATH=$BALAM_HOME/go
  # deploy.env pins (main only), from the clone if present.
  local pin_claude="" pin_gh=""
  if [ -f "$root/deploy/deploy.env" ]; then
    pin_claude=$(sed -n 's/^BALAM_PRIMARY_CLAUDE_CONFIG_DIR=//p' "$root/deploy/deploy.env" | tail -1)
    pin_gh=$(sed -n 's/^BALAM_PRIMARY_GH_CONFIG_DIR=//p' "$root/deploy/deploy.env" | tail -1)
  fi
  # shellcheck source=deploy/lib.sh
  . "$root/deploy/lib.sh"
  local path
  path=$(balam_default_path)

  local cli=""
  # The old unit's CLAUDE_SDK_CLI_PATH, from its first EnvironmentFile=.
  local base old_env
  if [ "$profile" = main ]; then base=/etc/systemd/system/balam.service; else base=/etc/systemd/system/balam@.service; fi
  if [ -f "$base" ]; then
    old_env=$(sed -n 's/^EnvironmentFile=-\{0,1\}//p' "$base" | head -1 | sed "s/%i/$profile/g")
    [ -n "$old_env" ] && cli=$(balam_env_get "$old_env" CLAUDE_SDK_CLI_PATH)
  fi
  if [ -z "$cli" ]; then
    cli=$(runuser -u "$owner" -- env -i HOME="$BALAM_HOME" PATH="$path" sh -c 'command -v claude' || true)
  fi
  [ -n "$cli" ] || privsep_die "cannot find $owner's claude; set BALAM_AGENT_CLI in /etc/balam/agent/$profile.env by hand"

  echo "# The agent profile for Balam instance $profile (ADR-0019): the environment"
  echo "# its agents run with, as $owner. Read by $PRIVSEP_HELPER."
  echo "# KEY=VALUE only: no quotes, no expansion. Rendered once by install-privsep.sh,"
  echo "# then kept: edit it here (root:$owner 0640)."
  echo "HOME=$BALAM_HOME"
  echo "PATH=$path"
  echo "GOPATH=$BALAM_GOPATH"
  if [ "$profile" = main ]; then
    # Unset means ~/.claude and ~/.config/gh, exactly as today.
    [ -n "$pin_claude" ] && echo "CLAUDE_CONFIG_DIR=$pin_claude"
    [ -n "$pin_gh" ] && echo "GH_CONFIG_DIR=$pin_gh"
  else
    echo "CLAUDE_CONFIG_DIR=$BALAM_HOME/.claude-$profile"
    echo "GH_CONFIG_DIR=$BALAM_HOME/.config/gh-$profile"
  fi
  # What system units, and so today's agents, inherit.
  systemctl show-environment 2>/dev/null | grep -E '^(LANG|LC_[A-Z_]+|TZ)=' || true
  # Proxies from the current unit's environment.
  local unit
  if [ "$profile" = main ]; then unit=balam.service; else unit=balam@$profile.service; fi
  systemctl show -p Environment --value "$unit" 2>/dev/null | tr ' ' '\n' |
    grep -E '^(HTTPS?_PROXY|NO_PROXY|https?_proxy|no_proxy)=' || true
  echo "BALAM_AGENT_CLI=$cli"
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  privsep_main "$@"
fi
