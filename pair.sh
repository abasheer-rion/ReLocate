#!/usr/bin/env bash
# Pairs this computer with your iPhone (once). Pass user@server to copy the
# pairing to your server too. The pairing file can control your phone's
# developer services, so treat it like a password.
set -euo pipefail
umask 077
cd "$(dirname "$0")"
SERVER=${1:-}
RE_SERVER='^[A-Za-z0-9_][A-Za-z0-9._-]*@[A-Za-z0-9][A-Za-z0-9.-]*$'
[ -z "$SERVER" ] || [[ $SERVER =~ $RE_SERVER ]] || { echo "Error: server should look like user@host" >&2; exit 1; }

./setup.sh --deps-only
cat <<'MSG'
Before this: on the iPhone turn on Developer Mode (Settings > Privacy & Security),
connect it to this computer, unlock it and tap Trust if asked.
MSG
.venv/bin/pymobiledevice3 lockdown remotepairing --pair

FILE=$(ls -t "$HOME"/.pymobiledevice3/remote_*.plist 2>/dev/null | head -1 || true)
[ -n "$FILE" ] || { echo "Pairing didn't leave a file. Run it again with the phone unlocked." >&2; exit 1; }
chmod 600 "$FILE"
echo "Paired."

if [ -n "$SERVER" ]; then
  ssh -- "$SERVER" 'umask 077; mkdir -p ~/.pymobiledevice3 && chmod 700 ~/.pymobiledevice3'
  scp -p -- "$FILE" "$SERVER:.pymobiledevice3/"
  ssh -- "$SERVER" "chmod 600 ~/.pymobiledevice3/$(basename "$FILE")"
  echo "Copied the pairing to $SERVER. Run ./setup.sh there next."
fi
