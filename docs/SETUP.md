# Setup

About 30 minutes. A small always-on Linux server is recommended: a $5 VPS, a free-tier cloud VM or a Raspberry Pi. A Mac that stays awake also works.

## 1. Prepare the iPhone

1. Connect it to a Mac with Xcode once and tap **Trust**.
2. On the iPhone: Settings → Privacy & Security → Developer Mode → On.

## 2. Check it works from your Mac

```sh
git clone https://github.com/abasheer-rion/ReLocate
cd ReLocate
python3 -m venv .venv
.venv/bin/pip install pymobiledevice3
```

With the phone unlocked and plugged in to the Mac by cable, create a pairing that later works without the cable:

```sh
.venv/bin/pymobiledevice3 lockdown remotepairing --pair
```

Don't continue until that succeeds. If you only want to use it from this Mac at home, stop here and follow the quick start in the README.

## 3. Set up Tailscale

Tailscale is a private network between your own devices. It's how your server reaches your phone when you're out.

1. Make a free account at [tailscale.com](https://tailscale.com).
2. Install Tailscale on the **iPhone** from the App Store, sign in and turn it on.
3. Install it on the **server**, signed in to the same account:

   ```sh
   curl -fsSL https://tailscale.com/install.sh | sh
   sudo tailscale up
   ```
4. Find the phone's Tailscale address (it starts with `100.`):

   ```sh
   tailscale status
   ```
5. In the Tailscale admin console → **Access controls**, make sure only your server can reach the phone's developer ports. A grant looks like this, with your own two addresses:

   ```json
   {"src": ["100.x.x.SERVER"], "dst": ["100.x.x.PHONE"], "ip": ["tcp:49152-65535"]}
   ```

## 4. Pair, and set up the server

On the computer the iPhone is plugged into (unlocked, Developer Mode on), from the ReLocate folder:

```sh
./pair.sh user@your-server
```

It pairs once and copies the pairing to your server over SSH. **That file can control your phone's developer services. Treat it like a password.**

## 5. Run ReLocate

On the server, in the same folder:

```sh
./setup.sh --phone 100.x.x.PHONE --tz America/New_York --tailscale-serve
```

It installs everything inside the folder, writes your settings (readable only by you), starts a service that comes back after a reboot, and tests the connection to your phone. It listens on `127.0.0.1` only, and restarting it never ends a fake location that's already running.

Running it again keeps your token and settings. If the phone isn't reachable, unlock it, join Wi-Fi, turn Tailscale on and run it again.

Without a server, run `./setup.sh --run` on a Mac that stays awake (prefix with `caffeinate -i`).

## 6. Open the app on your iPhone

`setup.sh` printed your private link. With `--tailscale-serve` it looks like `https://<server-name>.<your-tailnet>.ts.net/<token>/` and works only on your own devices. Open it on the iPhone with Tailscale on. (Tailscale needs HTTPS turned on for your tailnet: admin console → DNS → HTTPS Certificates.) In Safari, tap **Share → Add to Home Screen**.

## 7. Connect ChatGPT (optional)

ChatGPT connects from OpenAI's servers, so it needs a public HTTPS address. A [Cloudflare Tunnel](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/) to `http://127.0.0.1:8791` works, with no open ports.

In ChatGPT on the web: Settings → turn on Developer mode → add a plugin with the URL `https://<your-host>/<token>/mcp` and no authentication.

If ReLocate gains new tools later, refresh the plugin and start a new chat. ChatGPT caches the tool list.

Read [Security](SECURITY.md) before you do this step.

## 8. Notifications (optional)

1. Install **ntfy** from the App Store.
2. Make up a long random topic and subscribe to it in the app.
3. On the server: `./setup.sh --ntfy https://ntfy.sh/your-long-random-topic`

## 9. Check that it's working (optional)

See [Checking that it's working](VERIFY.md). With Life360 on the phone, add `--verify life360` to `./setup.sh`.

## Settings

| Variable | Meaning |
|---|---|
| `LOCATION_BENCH_HELPER` | Path to `pymobiledevice3` |
| `LOCATION_BENCH_PYTHON` | Python that has pymobiledevice3. Default: `python` next to the helper |
| `LOCATION_BENCH_ADDRESS` | The phone's Tailscale address. Callers can't change it |
| `LOCATION_BENCH_UDID` | Only act on this iPhone (for the local Wi-Fi route) |
| `LOCATION_BENCH_VERIFY` | Set to `life360` to have the server check the pin. See [Checking that it's working](VERIFY.md) |
| `LOCATION_BENCH_TZ` | Time zone for times in notifications, e.g. `America/Chicago` |
| `LOCATION_BENCH_NTFY_FILE` | File holding your ntfy topic URL |
| `LOCATION_BENCH_STATE` | Where state and saved places live. Default `~/.local/state/location-bench-mcp` |
| `LOCATION_BENCH_ROUTER` | OSRM server for driving. Default: the public demo server |
| `LOCATION_BENCH_OVERPASS` | Overpass server for traffic lights. Default: the public one |
