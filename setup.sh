#!/usr/bin/env bash
# ReLocate setup. Installs what it needs inside this folder, writes the settings
# and starts the server. Safe to run again: it keeps your token and settings.
set -euo pipefail
umask 077
cd "$(dirname "$0")"
HERE=$(pwd)
USER=${USER:-$(id -un)}

PORT=8791 PHONE="" TZNAME="" VERIFY="" NTFY="" NAME=relocate
SERVICE=auto SERVE=0 RUN=0 DEPS_ONLY=0 NO_START=0 PORT_GIVEN=0 NAME_GIVEN=0
PYMD3=${RELOCATE_PYMOBILEDEVICE3:-pymobiledevice3==11.77.5}

usage() {
  cat <<'USAGE'
Usage: ./setup.sh [options]

  --phone ADDRESS     your iPhone's Tailscale address (starts with 100.). Recommended on a server
  --tz ZONE           time zone for notification times, e.g. America/Chicago
  --verify life360    let the server check the pin through the Life360 app (docs/VERIFY.md)
  --ntfy URL          your private ntfy topic URL, for push notifications
  --tailscale-serve   make the app reachable on your tailnet only (tailscale serve)
  --port N            local port (default 8791)
  --run               run in the foreground instead of as a service
  --no-service        set up but don't start anything
  --name NAME         service name (default relocate)
USAGE
}

die() { echo "Error: $*" >&2; exit 1; }
need_value() { [ $# -ge 2 ] && [ -n "$2" ] || die "$1 needs a value"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --phone) need_value "$@"; PHONE=$2; shift 2 ;;
    --tz) need_value "$@"; TZNAME=$2; shift 2 ;;
    --verify) need_value "$@"; VERIFY=$2; shift 2 ;;
    --ntfy) need_value "$@"; NTFY=$2; shift 2 ;;
    --port) need_value "$@"; PORT=$2; PORT_GIVEN=1; shift 2 ;;
    --name) need_value "$@"; NAME=$2; NAME_GIVEN=1; shift 2 ;;
    --tailscale-serve) SERVE=1; shift ;;
    --run) RUN=1; shift ;;
    --no-service) SERVICE=no; shift ;;
    --no-start) NO_START=1; shift ;;
    --deps-only) DEPS_ONLY=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; die "unknown option: $1" ;;
  esac
done

# On a rerun, keep the port and service name from last time unless told otherwise.
saved() { grep -m1 "^$1=" relocate.env 2>/dev/null | cut -d= -f2- | tr -d '"' || true; }
if [ "$PORT_GIVEN" = 0 ] && [ -n "$(saved RELOCATE_PORT)" ]; then PORT=$(saved RELOCATE_PORT); fi
if [ "$NAME_GIVEN" = 0 ] && [ -n "$(saved RELOCATE_NAME)" ]; then NAME=$(saved RELOCATE_NAME); fi

# Everything that ends up in a settings file or a service file is checked first.
# (Whole-value matches, so a hidden line break can't sneak through.)
RE_PORT='^[0-9]{2,5}$'
RE_PHONE='^[A-Za-z0-9.:_-]{1,253}$'
RE_TZ='^[A-Za-z0-9_+/-]{1,64}$'
RE_NTFY='^https://[A-Za-z0-9._~:/?#@!$&()*+,;=%-]+$'
RE_NAME='^[A-Za-z0-9_-]{1,40}$'
[[ $PORT =~ $RE_PORT ]] && [ "$PORT" -ge 1024 ] && [ "$PORT" -le 65535 ] || die "--port must be 1024-65535"
[ -z "$PHONE" ] || [[ $PHONE =~ $RE_PHONE ]] || die "--phone must be an address like 100.64.0.5"
[ -z "$TZNAME" ] || [[ $TZNAME =~ $RE_TZ ]] || die "--tz must look like America/Chicago"
[ -z "$VERIFY" ] || [ "$VERIFY" = life360 ] || die "--verify only supports life360"
[ -z "$VERIFY" ] || [ -n "$PHONE" ] || die "--verify needs --phone"
[ -z "$NTFY" ] || [[ $NTFY =~ $RE_NTFY ]] || die "--ntfy must be an https:// URL"
[[ $NAME =~ $RE_NAME ]] || die "--name may only use letters, numbers, - and _"
case "$HERE" in *[\"%\\\$\`]*|*$'\n'*) die "this folder's path has a character setup can't handle safely; move it" ;; esac

# 1. Python and the phone library, inside this folder only.
command -v python3 >/dev/null || die "python3 is required"
python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' || die "Python 3.10 or newer is required"
if [ ! -x .venv/bin/pymobiledevice3 ]; then
  echo "Installing pymobiledevice3 (a minute or two)..."
  python3 -m venv .venv
  .venv/bin/python -m pip install --quiet --disable-pip-version-check "$PYMD3"
fi
[ "$DEPS_ONLY" = 1 ] && exit 0

# 2. The secret in your private link.
if [ ! -s token ]; then
  python3 -c 'import secrets; print(secrets.token_urlsafe(32))' > token
fi
chmod 600 token
TOKEN=$(tr -d '[:space:]' < token)
[ "${#TOKEN}" -ge 32 ] || die "token is too short; delete the token file and run setup again"

# 3. Settings, in a file only you can read.
set_var() {
  touch relocate.env
  { grep -v "^$1=" relocate.env || true; printf '%s="%s"\n' "$1" "$2"; } > relocate.env.tmp
  mv relocate.env.tmp relocate.env
  chmod 600 relocate.env
}
set_var RELOCATE_PORT "$PORT"
set_var RELOCATE_NAME "$NAME"
set_var LOCATION_BENCH_HELPER "$HERE/.venv/bin/pymobiledevice3"
[ -z "$PHONE" ] || set_var LOCATION_BENCH_ADDRESS "$PHONE"
[ -z "$TZNAME" ] || set_var LOCATION_BENCH_TZ "$TZNAME"
[ -z "$VERIFY" ] || set_var LOCATION_BENCH_VERIFY "$VERIFY"
if [ -n "$NTFY" ]; then
  printf '%s\n' "$NTFY" > ntfy-url
  chmod 600 ntfy-url
  set_var LOCATION_BENCH_NTFY_FILE "$HERE/ntfy-url"
fi

run_foreground() {
  set -a; . ./relocate.env; set +a
  echo "Running on 127.0.0.1:$PORT. Press Ctrl+C to stop."
  exec .venv/bin/python mcp/location_mcp.py --http "$PORT" token
}
[ "$RUN" = 1 ] && run_foreground

# 4. Start it, as a service that comes back after a reboot where we can.
STARTED=0
if [ "$SERVICE" != no ] && [ "$NO_START" = 0 ] && [ "$(uname)" = Linux ] && command -v systemctl >/dev/null \
   && systemctl --user show-environment >/dev/null 2>&1; then
  UNIT_DIR=${RELOCATE_UNIT_DIR:-$HOME/.config/systemd/user}
  mkdir -p "$UNIT_DIR"
  cat > "$UNIT_DIR/$NAME.service" <<UNIT
[Unit]
Description=ReLocate

[Service]
EnvironmentFile=$HERE/relocate.env
ExecStart="$HERE/.venv/bin/python" "$HERE/mcp/location_mcp.py" --http $PORT "$HERE/token"
# Restarting the service must not end a fake location that is already running.
KillMode=process
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
UNIT
  chmod 644 "$UNIT_DIR/$NAME.service"
  systemctl --user daemon-reload
  systemctl --user enable "$NAME.service" >/dev/null 2>&1
  systemctl --user restart "$NAME.service"
  STARTED=1
  if ! loginctl show-user "$USER" 2>/dev/null | grep -q '^Linger=yes'; then
    loginctl enable-linger "$USER" 2>/dev/null \
      || echo "To keep it running after you log out or reboot, run: sudo loginctl enable-linger $USER"
  fi
elif [ "$SERVICE" != no ] && [ "$NO_START" = 0 ] && [ "$(uname)" = Linux ] && command -v systemctl >/dev/null; then
  echo "No systemd user session here (common over plain ssh). To fix: run  sudo loginctl enable-linger $USER,"
  echo "log in again (or export XDG_RUNTIME_DIR=/run/user/$(id -u)), then run ./setup.sh again."
fi

if [ "$STARTED" = 1 ]; then
  ok=0
  for _ in $(seq 1 20); do
    if RELOCATE_TOKEN="$TOKEN" .venv/bin/python -I - "$PORT" <<'PY' 2>/dev/null
import os, sys, urllib.request
sys.exit(0 if urllib.request.urlopen(f"http://127.0.0.1:{sys.argv[1]}/{os.environ['RELOCATE_TOKEN']}/", timeout=3).status == 200 else 1)
PY
    then ok=1; break; fi
    sleep 1
  done
  [ "$ok" = 1 ] || die "the service didn't come up. See: journalctl --user -u $NAME.service -n 30"
fi

# 5. Optional: reachable from your own devices only.
LINK="http://127.0.0.1:$PORT/$TOKEN/"
if [ "$SERVE" = 1 ]; then
  command -v tailscale >/dev/null || die "--tailscale-serve needs Tailscale installed and signed in"
  if tailscale serve --bg "$PORT" >/dev/null 2>&1; then
    DNS=$(tailscale status --json 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))' 2>/dev/null || true)
    [ -z "$DNS" ] || LINK="https://$DNS/$TOKEN/"
  else
    echo "tailscale serve didn't start. Try: sudo tailscale serve --bg $PORT  (HTTPS must be enabled for your tailnet)"
  fi
fi

echo
if [ "$STARTED" = 1 ]; then echo "ReLocate is running."; else echo "ReLocate is set up but not started."; fi
echo
echo "Your private app link (it works like a password, don't share it):"
echo "  $LINK"
echo
if [ "$STARTED" = 0 ]; then
  echo "Start it with:  ./setup.sh --run     (on a Mac, prefix with: caffeinate -i)"
  echo
fi

# 6. Can it reach the phone?
if ls "$HOME"/.pymobiledevice3/remote_*.plist >/dev/null 2>&1; then
  chmod 700 "$HOME/.pymobiledevice3" 2>/dev/null || true
  chmod 600 "$HOME"/.pymobiledevice3/remote_*.plist 2>/dev/null || true
  if [ -n "$PHONE" ]; then
    echo "Checking the connection to your iPhone..."
    if .venv/bin/python -I - "$HERE/.venv/bin/pymobiledevice3" "$PHONE" <<'PY'
import subprocess, sys
try:
    r = subprocess.run([sys.argv[1], "remote", "rsd-info", "--remotepairing-host", sys.argv[2]],
                       capture_output=True, timeout=45)
    sys.exit(r.returncode)
except Exception:
    sys.exit(1)
PY
    then echo "  Connected. You're ready."
    else echo "  Couldn't reach it. Unlock the phone, join Wi-Fi, turn Tailscale on and run ./setup.sh again."; fi
  fi
else
  echo "Next: pair your iPhone once. On a computer the phone is plugged into:"
  echo "  ./pair.sh${PHONE:+ user@this-server}"
fi
