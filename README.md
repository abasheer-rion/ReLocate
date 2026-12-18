<div align="center">

# 📍 ReLocate

**Change your iPhone's GPS location by asking ChatGPT or Claude.**

Self-hosted. No jailbreak. Turns itself back off.

<img src="assets/demo.svg" alt="Asking an assistant to drive from home to school, while a dot drives along streets and waits at a red light" width="900">

</div>

## Why this one

- **Free and open source.** No subscription, no trial, no account.
- **Runs on your own machine.** Your location never passes through a service anyone else runs.
- **A whole day from one sentence.** Stay here, drive there at realistic speeds, drive home.
- **It checks itself.** Push alerts that say why, a history, and an optional check that your phone really reports the pin.
- **It reconnects by itself.** If the phone drops off Wi-Fi or Tailscale, the pin is put back when the phone answers. Updates re-apply it too.

## What you can say

| You say | What happens |
|---|---|
| "Put me in Beijing for 3 hours" | Your iPhone reports Beijing, then switches back by itself |
| "Drive me from home to school" | The dot follows real roads: about 20 mph in neighborhoods, 45 on main roads, 75 on highways, with red lights |
| "Keep me here tonight, drive me to the convention center tomorrow, then drive home" | One schedule, run by your server |
| "Stay here until I say so" | No timer |
| "Save this as gym" | A place you can reuse |
| "Is it working?" | Says what's on, and whether the phone agrees |
| "Turn it off" | Back to your real location |

You get a push notification when it turns on, leaves, arrives, turns off or drops.

## The app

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

## Install

You need an iPhone on iOS 17 or later and a computer that stays on. **A small Linux server is best**, because it keeps your location running while your laptop is closed. A Mac works too.

About 10 minutes on a Mac, 30 with a server and Tailscale.

```sh
git clone https://github.com/abasheer-rion/ReLocate
cd ReLocate
```

**1. Pair your iPhone, once.** Turn on Developer Mode, plug the phone in, then:

```sh
./pair.sh user@your-server     # or just ./pair.sh if this computer is the one running it
```

**2. Set it up.** On the machine that will run it:

```sh
./setup.sh --phone 100.x.x.x --tz America/New_York
```

That installs what it needs, creates your private link, starts the server and checks it can reach your phone. Add `--tailscale-serve` to reach the app only from your own devices, and `--ntfy <url>` for notifications.

**3. Use it.** Open the link it prints, add it to your home screen, or connect ChatGPT or Claude. The [setup guide](docs/SETUP.md) covers Tailscale and the connection steps.

Apple requires the iPhone steps (Developer Mode, Trust, pairing) to be done by hand. Everything else is automated.

## Guides

- **[Setup](docs/SETUP.md)**: server, Tailscale, ChatGPT, the app, notifications
- **[Security](docs/SECURITY.md)**: how to lock it down, and who can see what
- **[Checking that it's working](docs/VERIFY.md)**: let your server check the pin with Life360, use ChatGPT's precise location, or neither
- **[Troubleshooting](docs/TROUBLESHOOTING.md)**: what each alert means, the tools your assistant can use, updating
- **[Tests](docs/TESTING.md)**: ten checks to run on your phone, including Wi-Fi to cellular

## Being honest about it

- It's early. I built it for my own phone and tested it there. Long sessions are not proven.
- Starting a session needs the phone on Wi-Fi.
- If the phone dies or restarts, your real location comes back.
- **It affects the whole phone, which may include emergency calls.** In an emergency, say your address out loud.
- It's for a phone you own. Follow the law and the terms of the apps you use.

---

Website: [relocate.endyland.com](https://relocate.endyland.com) (its source is in [site/](site/)). Licensed under [MIT](LICENSE).

If it's useful to you, a ⭐ helps other people find it. Issues and pull requests are welcome.
