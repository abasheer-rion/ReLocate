#!/bin/zsh
set -euo pipefail
umask 077
helper_root="$HOME/Library/Application Support/Location Bench"
if ! command -v python3 >/dev/null 2>&1; then
  print -u2 "Install Python 3.10 or later first."
  exit 1
fi
mkdir -p "$helper_root"
python3 -m venv "$helper_root/venv"
"$helper_root/venv/bin/python" -m pip install --disable-pip-version-check pymobiledevice3
"$helper_root/venv/bin/pymobiledevice3" developer dvt simulate-location set --help
print "Helper installed. Open LocationBench.app."
