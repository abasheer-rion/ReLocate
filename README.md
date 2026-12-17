# Location Bench

Set the GPS location of **your own** iPhone from a Mac app, or by asking an AI assistant ("put me in Beijing for 3 hours", "turn it off"). It uses Apple's developer location simulation through [pymobiledevice3](https://github.com/doronz88/pymobiledevice3). No jailbreak.

Experimental. Use it only on a device you own, and follow the laws and terms that apply to you.

## What's here

- `mcp/` - MCP server: set a location with a timer, make it wander a little, offset it from a map icon, check status, turn it off. Python 3.10+, stdlib only. macOS or Linux.
- `Sources/` - a small SwiftUI Mac app to set a fixed location and restore the real one by hand (no timer, wander or offset).
- `server/` - a minimal command-line session controller for a Linux box.

## Before you start

- iOS 17 or later, with Developer Mode on, paired with your computer for developer access.
- pymobiledevice3: `python3 -m venv .venv && .venv/bin/pip install pymobiledevice3`

## MCP server

Add it to any client that runs stdio servers, for example Claude Code:

```sh
claude mcp add location-bench \
  -e LOCATION_BENCH_HELPER=$PWD/.venv/bin/pymobiledevice3 \
  -e LOCATION_BENCH_UDID=<your-iphone-udid> \
  -- python3 $PWD/mcp/location_mcp.py
```

| Variable | Meaning |
|---|---|
| `LOCATION_BENCH_HELPER` | Path to `pymobiledevice3` |
| `LOCATION_BENCH_UDID` | Only act on this iPhone. Recommended. |
| `LOCATION_BENCH_ADDRESS` | Always reach the phone at this IP (for an always-on host). |
| `LOCATION_BENCH_STATE` | Where session state is kept. Default `~/.local/state/location-bench-mcp` |

For clients that need a URL (such as ChatGPT), it can serve HTTP on localhost:

```sh
python3 mcp/location_mcp.py --http 8791 /path/to/token-file
```

The endpoint is `http://127.0.0.1:8791/<token>/mcp`, where `<token>` is the contents of the file (use a long random value). Put it behind an HTTPS tunnel. **Anyone who has that URL can control the location.** Treat it like a password.

## Mac app

Apple Silicon, with Xcode or the Command Line Tools:

```sh
mkdir -p build/LocationBench.app/Contents/MacOS
cp Info.plist build/LocationBench.app/Contents/Info.plist
xcrun swiftc -O -parse-as-library -target arm64-apple-macos14.0 \
  Sources/LocationBench.swift -o build/LocationBench.app/Contents/MacOS/LocationBench
codesign --force --sign - build/LocationBench.app
```

Run `./Install_Helper.command` once, then open `build/LocationBench.app`.

## What we've seen work, and what hasn't been proven

- Starting a session needs the phone unlocked and on Wi-Fi.
- With an always-on host reaching the phone over Tailscale, an established session survived switching from Wi-Fi to cellular and between Wi-Fi networks in a roughly 15 minute test.
- A session held by a Mac on the same Wi-Fi ended about 30 seconds after the phone left that Wi-Fi.
- New connections, including turning it off, may not work while the phone is on cellular.
- If the phone restarts or the connection drops, the real location comes back.
- The iPhone accepts only coordinates. The accuracy circle can't be set.
- Multi-hour reliability is unproven. A successful command doesn't prove what Find My shows other people.

## Tests

```sh
python3 -B -m unittest discover -v -s mcp
```
