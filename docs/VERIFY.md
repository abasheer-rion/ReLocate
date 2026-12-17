# Checking that it's working

Apple's developer connection can **set** a location and **stop** simulating one. It can't read the location back. So there are three ways to know whether your pin is holding. Pick one.

| | What you need | What you get |
|---|---|---|
| **1. Server checks it** | [Life360](https://www.life360.com) installed on the iPhone, ReLocate on an always-on server | Automatic. An alert if the phone reports the wrong spot |
| **2. ChatGPT checks it** | Precise location allowed for the ChatGPT app | A spot check, only while you're chatting |
| **3. Nothing extra** | Nothing | The connection is checked, the location isn't. Fine for short use, not something to rely on for long sessions |

## 1. Server checks it

Life360 writes the location iOS gives it into the phone's system log. ReLocate can listen to that one app's log over the same developer connection and compare it with your pin, or with the route while driving.

To turn it on:

1. Install Life360 on the iPhone, sign in and allow location **Always** with **Precise** on. Leave it running in the background.
2. Set up ReLocate on a server with `LOCATION_BENCH_ADDRESS` ([Setup](SETUP.md)).
3. Add this to the service's environment and restart it:

   ```sh
   LOCATION_BENCH_VERIFY=life360
   ```

What it does while a fake location is on:

- Listens continuously, and reconnects and re-checks that it can still read every 15 minutes.
- **Your location looks WRONG**: Life360 reported a spot away from the pin or route, and no good reading followed for 90 seconds.
- **Back on track**: it reported the right spot again.
- **Can't verify your location**: it hasn't been able to read Life360 for 30 minutes.
- Ask ChatGPT or Claude *"is it working?"*, or look at the top of the app.

Know before you turn it on:

- Life360 only logs when it gets a location update. A phone sitting still can go a long time without a reading. No news is not proof.
- This relies on something Life360 happens to log. An update to their app can break it.
- Life360 keeps doing what Life360 does: your circle sees whatever location the phone reports, including your real one when the pin is off.
- ReLocate stores the verdict and the distance. It does not store the log or the coordinates it read.

## 2. ChatGPT checks it

In the iPhone's Settings, open ChatGPT → Location and allow it with **Precise Location** on. With a fake location running, ask ChatGPT *"where does my phone say I am?"*.

It only works while you're talking to it, and when the fake location is off, OpenAI receives your real location.

## 3. Nothing extra

ReLocate still confirms that the phone accepted the location, and on Linux it watches whether the phone is still answering on the connection. That catches many drops, not all of them. Glance at Maps when it matters.
