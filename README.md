<div align="center">

# 📍 ReLocate

**Change your iPhone's GPS location by asking ChatGPT or Claude.**

Self-hosted. No jailbreak. Turns itself back off.

<img src="assets/demo.svg" alt="Asking an assistant to drive from home to school, while a dot drives along streets and waits at a red light" width="900">

</div>

## What you can say

| You say | What happens |
|---|---|
| "Put me in Beijing for 3 hours" | Your iPhone reports Beijing, then switches back by itself |
| "Drive me from home to school" | The dot follows real roads: about 20 mph in neighborhoods, 45 on main roads, 75 on highways, with red lights |
| "Keep me here tonight, drive me to the convention center tomorrow, then drive home" | One schedule, run by your server |
| "Stay here until I say so" | No timer |
| "Save this as gym" | A place you can reuse |
| "Turn it off" | Back to your real location |

You get a push notification when it turns on, leaves, arrives, turns off or drops.

## There's an app too

A private web page served by your own machine. Add it to your iPhone's home screen. Directions, schedules, saved places, history and tests are all in there. ChatGPT and Claude can read the same history, so they know what you did from the app.

<img src="assets/app.png" alt="The ReLocate app: a switch for the fake location and a form to set a place, duration and movement" width="820">

## How it works

```mermaid
flowchart LR
    A["ChatGPT, Claude<br/>or the app"] --> B["ReLocate<br/>on your server"]
    B -->|"Tailscale"| C["Your iPhone"]
    B -.->|optional| D["Push alerts"]
```

It uses [pymobiledevice3](https://github.com/doronz88/pymobiledevice3) to talk to the same developer service Xcode uses to simulate a location. Your server holds the connection, so your laptop can be off.

## Get started

You need:

- An iPhone on iOS 17 or later, with Developer Mode on
- A computer to run it on. **A small always-on Linux server is recommended.** A Mac works if it stays awake
- [Tailscale](https://tailscale.com) (free) if you want it to keep working when you leave home

Try it on a Mac in two minutes:

```sh
git clone https://github.com/abasheer-rion/ReLocate
cd ReLocate
python3 -m venv .venv
.venv/bin/pip install pymobiledevice3
claude mcp add relocate \
  -e LOCATION_BENCH_HELPER=$PWD/.venv/bin/pymobiledevice3 \
  -- python3 $PWD/mcp/location_mcp.py
```

Then ask Claude: *"Can you connect to my iPhone?"*

## Guides

- **[Setup](docs/SETUP.md)**: server, Tailscale, ChatGPT, the app, notifications
- **[Security](docs/SECURITY.md)**: how to lock it down, and who can see what
- **[Checking that it's working](docs/VERIFY.md)**: let your server check the pin with Life360, use ChatGPT's precise location, or neither
- **[Tests](docs/TESTING.md)**: ten checks to run on your phone, including Wi-Fi to cellular

## Being honest about it

- It's early. I built it for my own phone and tested it there. Long sessions are not proven.
- Starting a session needs the phone on Wi-Fi.
- If the phone dies or restarts, your real location comes back.
- **It affects the whole phone, which may include emergency calls.** In an emergency, say your address out loud.
- It's for a phone you own. Follow the law and the terms of the apps you use.

---

If it's useful to you, a ⭐ helps other people find it. Issues and pull requests are welcome.
