#!/usr/bin/env python3
"""Location Bench MCP server (stdio, stdlib only): set, time-limit and clear a test location.

A detached worker holds each session, so the timer survives the chat or MCP client closing.
"""
import fcntl
import json
import math
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import time
import select
import threading
import urllib.parse
import urllib.request
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

STATE_DIR = Path(os.environ.get("LOCATION_BENCH_STATE", Path.home() / ".local/state/location-bench-mcp"))
HELPER = os.environ.get("LOCATION_BENCH_HELPER", "pymobiledevice3")
# The runner prints this only after the phone has accepted the first point.
READY = "waiting for"
RUNNER = Path(__file__).resolve().with_name("location_runner.py")
PYTHON = os.environ.get("LOCATION_BENCH_PYTHON") or str(Path(shutil.which(HELPER) or HELPER).parent / "python")
ROUTER = os.environ.get("LOCATION_BENCH_ROUTER", "https://router.project-osrm.org")
OVERPASS = os.environ.get("LOCATION_BENCH_OVERPASS", "https://overpass-api.de/api/interpreter")
MAX_WANDER_M = 2000
MAX_OFFSET_M = 5000
TIMEOUT = float(os.environ.get("LOCATION_BENCH_TIMEOUT", "25"))
RETRY = float(os.environ.get("LOCATION_BENCH_RETRY", "20"))
MAX_HOURS = 72
# "Until I say so": far enough away that only turn_off ends it.
FOREVER = 10 * 365 * 86400
MAX_STOPS = 12
# Set on an always-on host: every session goes to this address, whatever the client asks for.
FIXED_ADDRESS = os.environ.get("LOCATION_BENCH_ADDRESS")
STALE_MS = 90_000


def route_args(route, address):
    if route == "wifi":
        return ["--native"]
    if route == "usb":
        return ["--userspace"]
    if route == "remote" and address and not address.startswith("-"):
        return ["--remotepairing-host", address]
    raise ValueError("route must be wifi, usb, or remote (remote needs address)")


def read_state():
    try:
        return json.loads((STATE_DIR / "state.json").read_text())
    except FileNotFoundError:
        return {"phase": "off", "needs_restore": False}


def write_state(state):
    tmp = STATE_DIR / f"state.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(state))
    os.replace(tmp, STATE_DIR / "state.json")


@contextmanager
def locked(name):
    with open(STATE_DIR / name, "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def worker_alive():
    with open(STATE_DIR / "worker.lock", "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return False
        except BlockingIOError:
            return True


def device_env(udid):
    # Pin every command to the phone that was probed; otherwise the helper takes the first device it sees.
    return {**os.environ, "PYTHONUNBUFFERED": "1", **({"PYMOBILEDEVICE3_UDID": udid} if udid else {})}


def helper(args, udid=None):
    try:
        r = subprocess.run([HELPER, *args], capture_output=True, text=True, timeout=TIMEOUT,
                           stdin=subprocess.DEVNULL, env=device_env(udid))
        return r.returncode == 0, r.stdout
    except (subprocess.TimeoutExpired, OSError):
        return False, ""


def clear(state):
    return helper(["developer", "dvt", "simulate-location", "clear", *state["conn"]], state.get("udid"))[0]


def session_healthy(pid):
    """Linux with a fixed address: is the phone still acknowledging the helper's tunnel? (The idle tunnel receives no data, only keepalive ACKs.) None = unknown."""
    if not FIXED_ADDRESS or not shutil.which("ss"):
        return None
    try:
        out = subprocess.run(["ss", "-tnpiH", "state", "established", "dst", FIXED_ADDRESS],
                             capture_output=True, text=True, timeout=10, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    lines = out.splitlines()
    for i, line in enumerate(lines):
        if f"pid={pid}," in line:
            found = re.search(r"lastack:(\d+)", " ".join(lines[i:i + 2]))
            if not found or int(found.group(1)) < STALE_MS:
                return True
    return False


def trace(message):
    """Dated line in helper.log. Kept across sessions (it used to be wiped each start), trimmed when it grows."""
    path = STATE_DIR / "helper.log"
    try:
        if path.exists() and path.stat().st_size > 200_000:
            path.write_text("".join(path.read_text(errors="replace").splitlines(True)[-500:]))
        with open(path, "a") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + message + "\n")
    except OSError:
        pass


def tailscale_peer():
    """What Tailscale says about the phone: {"online": bool}, or None if it can't be asked."""
    if not FIXED_ADDRESS or not shutil.which("tailscale"):
        return None
    try:
        out = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=10, check=True).stdout
        for peer in (json.loads(out).get("Peer") or {}).values():
            if FIXED_ADDRESS in (peer.get("TailscaleIPs") or []):
                return {"online": bool(peer.get("Online"))}
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None


def why_unreachable():
    """Plain words for why the phone isn't answering, so the alert says what to do."""
    peer = tailscale_peer()
    if peer is None:
        return "I can't tell why. Unlock the phone, join Wi-Fi and check Tailscale is on."
    if not peer["online"]:
        return ("Tailscale on your iPhone is offline. Open the Tailscale app (don't force-quit it) "
                "and check the phone has signal or Wi-Fi.")
    return ("Your iPhone is online but refusing the connection. That usually means it is on cellular: "
            "iPhones only allow this on Wi-Fi. Join Wi-Fi and I reconnect by myself.")


def end_process(proc):
    if proc.poll() is None:
        proc.send_signal(signal.SIGINT)
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def kill_orphan(state):
    pid = state.get("helper_pid")
    if pid:
        cmd = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True).stdout
        if "simulate-location set" in cmd or "simulate-location play" in cmd:
            os.kill(pid, signal.SIGKILL)


def shift(latitude, longitude, east_m, north_m):
    lat = latitude + north_m / 111_320
    lon = longitude + east_m / (111_320 * max(math.cos(math.radians(latitude)), 0.01))
    return max(-90.0, min(90.0, lat)), (lon + 180) % 360 - 180


def wander_path(radius, seconds, rng):
    """Yield (seconds_from_start, east_m, north_m): slow strolls between random spots, with pauses."""
    def spot():
        r, angle = radius * math.sqrt(rng.random()), rng.uniform(0, 2 * math.pi)
        return r * math.cos(angle), r * math.sin(angle)
    t, (x, y), target, pause = 0, spot(), spot(), 0
    yield 0, x, y
    t = 2
    while t <= seconds:
        if pause:
            pause -= 1
        else:
            dx, dy = target[0] - x, target[1] - y
            distance, step = math.hypot(dx, dy), rng.uniform(3, 12)
            if distance <= step:
                (x, y), target, pause = target, spot(), rng.randint(2, 12)
            else:
                x, y = x + dx / distance * step, y + dy / distance * step
        yield t, x, y
        t += rng.randint(8, 20)


def write_track(points):
    """Atomically replace the track the runner follows. points: (seconds_from_now, lat, lon)."""
    start = time.time()
    tmp = STATE_DIR / f"route.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        f.write('<?xml version="1.0"?><gpx version="1.1" creator="location-bench"><trk><trkseg>\n')
        for t, lat, lon in points:
            at = start + t
            stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(at)) + f".{int(at % 1 * 1000):03d}Z"
            f.write(f'<trkpt lat="{lat:.6f}" lon="{lon:.6f}"><time>{stamp}</time></trkpt>\n')
        f.write("</trkseg></trk></gpx>\n")
    os.replace(tmp, STATE_DIR / "route.gpx")


def hold_points(latitude, longitude, radius, seconds, start=0):
    if not radius:
        return [(start, latitude, longitude)]
    return [(start + t, *shift(latitude, longitude, east, north))
            for t, east, north in wander_path(radius, seconds, random.Random())]


def read_plan():
    try:
        return json.loads((STATE_DIR / "plan.json").read_text())
    except FileNotFoundError:
        return {}


def write_plan(plan):
    tmp = STATE_DIR / f"plan.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(plan))
    os.replace(tmp, STATE_DIR / "plan.json")


def remember(source, what, **details):
    """Append to the owner's history, which assistants read before acting. Never raises."""
    try:
        path = STATE_DIR / "history.jsonl"
        if path.exists() and path.stat().st_size > 1_000_000:
            os.replace(path, STATE_DIR / "history.1.jsonl")
        with open(path, "a") as f:
            f.write(json.dumps({"at": datetime.now().astimezone().isoformat(timespec="seconds"),
                                "from": source, "what": what, **details}) + "\n")
    except Exception:
        pass


def history(limit=30):
    entries = []
    for name in ("history.1.jsonl", "history.jsonl"):
        try:
            for line in (STATE_DIR / name).read_text().splitlines():
                try:
                    entries.append(json.loads(line))
                except ValueError:
                    pass
        except FileNotFoundError:
            pass
    return {"now": describe(read_state()), "time_now": clock(time.time()), "recent": entries[-limit:]}


def alerts(args):
    """Every push alert the server has sent, also kept here so an assistant sees them even if the owner never opened the push."""
    hours = args.get("since_hours")
    cutoff = time.time() - float(hours) * 3600 if hours else 0
    rows = []
    for e in history(1000)["recent"]:
        if not e.get("alert"):
            continue
        try:
            when = datetime.fromisoformat(e["at"]).timestamp()
        except (KeyError, ValueError):
            continue
        if when >= cutoff:
            rows.append({"at": e["at"], "title": e["what"], "message": e.get("details", "")})
    limit = max(1, min(int(args.get("limit") or 20), 100))
    return {"now": describe(read_state()), "alerts": rows[-limit:],
            "note": "These are the same messages the owner got as push notifications. If the latest one is a problem, call troubleshoot."}


# --- Verifying the pin -------------------------------------------------------
# The developer connection can set a location but not read it. Some apps write
# the location iOS gave them to the system log; Life360 does. With
# LOCATION_BENCH_VERIFY=life360 we listen to that one app's log while a session
# is on and compare what it saw with where the phone should be.

VERIFY = os.environ.get("LOCATION_BENCH_VERIFY", "").strip().lower() == "life360" and bool(FIXED_ADDRESS)
VERIFY_APP = "Life360"
VERIFY_CYCLE = 900
VERIFY_SAMPLE = re.compile(
    r"(?:Sending sample:|location sample received -)\s*([^,\s]+),\s*[-+]?\d+(?:\.\d+)?,\s*"
    r"([-+]?\d{1,2}\.\d{3,}),\s*([-+]?\d{1,3}\.\d{3,})")


def parse_sample(line):
    found = VERIFY_SAMPLE.search(line)
    if not found:
        return None
    lat, lon = float(found.group(2)), float(found.group(3))
    return (lat, lon) if abs(lat) <= 90 and abs(lon) <= 180 else None


def sample_age(line, now):
    """Seconds since the reading's own time of day, or None if it can't be read. The log doesn't say which
    time zone it uses, so try the owner's and UTC and take the likelier one."""
    found = VERIFY_SAMPLE.search(line)
    clockish = re.fullmatch(r"(\d{1,2}):(\d{2}):(\d{2})(?:\.\d+)?", found.group(1)) if found else None
    if not clockish:
        return None
    zones = [timezone.utc]
    if os.environ.get("LOCATION_BENCH_TZ"):
        try:
            from zoneinfo import ZoneInfo
            zones.append(ZoneInfo(os.environ["LOCATION_BENCH_TZ"]))
        except Exception:
            pass
    h, m, sec = (int(x) for x in clockish.groups())
    ages = []
    for zone in zones:
        local = datetime.fromtimestamp(now, zone)
        age = ((local.hour * 3600 + local.minute * 60 + local.second) - (h * 3600 + m * 60 + sec)) % 86400
        ages.append(age - 86400 if age >= 43200 else age)
    return min(ages, key=abs)


def fresh_sample(line, now):
    """The reading's position, unless it is clearly an old one the app is only now writing out."""
    point = parse_sample(line)
    if not point:
        return None
    age = sample_age(line, now)
    if age is not None and (age > 180 or age < -120):
        return None
    return point


def meters_between(a, b):
    p1, p2 = math.radians(a[0]), math.radians(b[0])
    h = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(b[1] - a[1]) / 2) ** 2
    return 12742000 * math.asin(min(1, math.sqrt(h)))


def track_points():
    try:
        text = (STATE_DIR / "route.gpx").read_text()
    except OSError:
        return []
    return [(float(a), float(b)) for a, b in re.findall(r'lat="([-+.\d]+)"\s+lon="([-+.\d]+)"', text)]


def expected_points(plan, now):
    """Where the phone may legitimately say it is right now."""
    stops = plan.get("stops") or []
    for i, stop in enumerate(stops):
        if stop.get("miles") is not None and stop["leave_at"] - 120 <= now <= stop["arrive_at"] + 300:
            return track_points()
    if not stops:
        here = [(plan["latitude"], plan["longitude"])] if "latitude" in plan else []
        return here + track_points() if plan.get("arrive_at", 0) + 300 > now else here
    current = [s for s in stops if s["arrive_at"] <= now] or stops[:1]
    # Just after a stop change the phone may still be a little behind, so the previous stop counts too.
    near = current[-2:] if len(current) > 1 and now - current[-1]["arrive_at"] < 120 else current[-1:]
    return [(s.get("latitude", plan["latitude"]), s.get("longitude", plan["longitude"])) for s in near]


def expected_wander(plan, now):
    stops = plan.get("stops") or []
    near = [s for s in stops if s["arrive_at"] <= now][-2:] or stops[:1]
    driving = any(s.get("miles") is not None and s["leave_at"] - 120 <= now <= s["arrive_at"] + 300 for s in stops)
    if not driving:
        near = near[-1:] if not near or now - near[-1]["arrive_at"] >= 120 else near
    fallback = plan.get("wander_meters") or 0
    return max([float(s.get("wander_meters", fallback)) for s in near] or [float(fallback)])


def log_reading(now, point, distance, good):
    """Private record of each Life360 reading, so a 'wrong' alert can be checked later. Stays on the server."""
    try:
        path = STATE_DIR / "readings.jsonl"
        if path.exists() and path.stat().st_size > 200_000:
            path.write_text("".join(path.read_text().splitlines(True)[-600:]))
        with open(path, "a") as f:
            f.write(json.dumps({"at": now, "lat": round(point[0], 5), "lon": round(point[1], 5),
                                "off_m": round(distance), "ok": good}) + "\n")
    except OSError:
        pass


class Verifier:
    """Turns location samples into at most one 'off' alert and one 'back' alert per incident."""

    def __init__(self):
        self.key = None
        self.reset(None, 0)

    def reset(self, key, now):
        self.key = key
        self.changed_at = now
        self.off_since = None
        self.off_count = 0
        self.off_last = None
        self.off_m = 0
        self.alerted = False
        self.seen_at = None
        self.blind_since = None
        self.blind_alerted = False

    def save(self, now):
        if self.alerted:
            verdict = "off"
        elif self.blind_alerted:
            verdict = "cannot_check"
        elif self.seen_at and not self.off_since:
            verdict = "ok"
        else:
            verdict = "waiting"
        data = {"verdict": verdict, "last_reading_at": self.seen_at, "meters_off": round(self.off_m), "checked_at": now}
        tmp = STATE_DIR / "verify.tmp"
        tmp.write_text(json.dumps(data))
        os.replace(tmp, STATE_DIR / "verify.json")

    def sample(self, plan, point, now):
        allowed = expected_points(plan, now)
        if not allowed or now - self.changed_at < 120:
            return
        distance = min(meters_between(point, p) for p in allowed)
        tolerance = max(400, expected_wander(plan, now) + 300)
        self.seen_at = now
        self.off_m = distance
        log_reading(now, point, distance, distance <= tolerance)
        if distance <= tolerance:
            if self.alerted:
                notify("Back on track", f"At {clock(now)} your iPhone reported the right location again.")
            self.off_since, self.alerted, self.off_count, self.off_last = None, False, 0, None
        else:
            if self.off_since is None:
                self.off_since = now
            if self.off_last is None or now - self.off_last >= 30:  # the app logs one reading twice; count it once
                self.off_count += 1
                self.off_last = now
        self.tick(now)

    def tick(self, now):
        # One odd reading is not enough: two wrong readings at least 90 seconds apart, with no good reading in between.
        if self.off_since is not None and not self.alerted and self.off_count >= 2 and now - self.off_since >= 90:
            self.alerted = True
            far = f"{self.off_m / 1609.34:.1f} mi" if self.off_m > 800 else f"{round(self.off_m)} m"
            notify("Your location looks WRONG", f"At {clock(now)} {VERIFY_APP} on your iPhone reported a spot {far} from where "
                   f"you should be ({self.off_count} readings in a row). It may be showing your REAL location.\n"
                   "Check Maps. Say 'troubleshoot' to your assistant to see what the server knows.")
        if self.blind_since is not None and not self.blind_alerted and now - self.blind_since >= 2 * VERIFY_CYCLE:
            self.blind_alerted = True
            notify("Can't verify your location", f"For 30 minutes I haven't been able to read {VERIFY_APP} on your iPhone. "
                   "The fake location may still be fine, I just can't confirm it. Check that Tailscale is on and "
                   f"{VERIFY_APP} is open in the background.")
        self.save(now)

    def reachable(self, ok, now):
        if ok:
            self.blind_since, self.blind_alerted = None, False
        elif self.blind_since is None:
            self.blind_since = now


def verify_pid():
    try:
        done = subprocess.run([HELPER, "processes", "pgrep", VERIFY_APP, *route_args("remote", FIXED_ADDRESS)],
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=25, preexec_fn=die_with_parent)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode:
        return None
    out = done.stdout
    for name, pid in re.findall(r'"name":\s*"([^"]+)",\s*"pid":\s*"?(\d+)', out):
        if name == VERIFY_APP:
            return pid
    return None


def die_with_parent():
    if sys.platform.startswith("linux"):
        import ctypes
        ctypes.CDLL(None).prctl(1, signal.SIGKILL)


def verify_listen(v, pid, plan):
    """Listen to the app's log for one cycle, or until the session changes. Returns False if the stream broke."""
    proc = subprocess.Popen([HELPER, "syslog", "live", "--pid", pid, *route_args("remote", FIXED_ADDRESS)],
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            env={**os.environ, "PYTHONUNBUFFERED": "1"}, preexec_fn=die_with_parent)
    started = last = pid_checked = time.time()
    tail = b""
    try:
        while True:
            now = time.time()
            ready, _, _ = select.select([proc.stdout], [], [], 2)
            if ready:
                chunk = os.read(proc.stdout.fileno(), 65536)
                if not chunk:
                    return False
                *lines, tail = (tail + chunk).split(b"\n")
                tail = tail[-8192:]
                for raw in lines:
                    point = fresh_sample(raw.decode("utf-8", "replace"), now)
                    if point:
                        v.sample(plan, point, now)
            if now - last >= 10:
                last = now
                v.tick(now)
                fresh = read_plan()
                if read_state().get("phase") != "on" or not worker_alive() or plan_key(fresh) != v.key:
                    return True
                if now - started >= VERIFY_CYCLE:
                    return True
                if now - pid_checked >= 60:
                    pid_checked = now
                    if verify_pid() not in (None, pid):  # the app was relaunched: reattach
                        return True
    finally:
        proc.kill()
        proc.wait()
        proc.stdout.close()


def plan_key(plan):
    return json.dumps([plan.get("id"), plan.get("latitude"), plan.get("longitude")])


def watch_location():
    v = Verifier()
    while True:
        try:
            plan = read_plan()
            if read_state().get("phase") != "on" or not worker_alive() or not plan:
                if v.key is not None:
                    v.reset(None, time.time())
                    (STATE_DIR / "verify.json").unlink(missing_ok=True)
                time.sleep(15)
                continue
            if plan_key(plan) != v.key:
                v.reset(plan_key(plan), time.time())
            pid = verify_pid()
            ok = bool(pid) and verify_listen(v, pid, plan)
            v.reachable(ok, time.time())
            v.tick(time.time())
            if not ok:
                time.sleep(60)
        except Exception as exc:
            print(f"verify failed: {type(exc).__name__}", file=sys.stderr, flush=True)
            time.sleep(60)


def verification():
    if not VERIFY:
        return {"verdict": "not_set_up",
                "how": "The server can't read the phone's location by itself. Options: set up Life360 verification (see docs/VERIFY.md), "
                       "use ChatGPT's precise location as a spot check, or look at Maps."}
    try:
        data = json.loads((STATE_DIR / "verify.json").read_text())
    except (OSError, ValueError):
        return {"verdict": "waiting", "note": "No reading yet."}
    seen = data.pop("last_reading_at", None)
    data.pop("checked_at", None)
    if seen:
        data["last_reading"] = f"{clock(seen)} ({how_long(time.time() - seen)} ago)"
        if time.time() - seen > 1800 and data["verdict"] in ("ok", "off"):
            data["verdict"] = "stale"
    data["note"] = {"ok": f"{VERIFY_APP} on the phone last reported the right location.",
                    "off": f"{VERIFY_APP} on the phone is reporting the wrong location. It may be the real one.",
                    "cannot_check": f"Can't read {VERIFY_APP} on the phone right now.",
                    "stale": f"The last {VERIFY_APP} reading is more than 30 minutes old, so this says nothing about now. {VERIFY_APP} only writes when it gets a location update.",
                    "waiting": f"Listening. {VERIFY_APP} only writes when it gets a location update, so a still phone can be quiet for a while."}[data["verdict"]]
    return data


def notify(title, message):
    """Push to the owner's phone, if LOCATION_BENCH_NTFY_FILE holds an ntfy topic URL. Never raises."""
    remember("server", title, details=message, alert=True)
    path = os.environ.get("LOCATION_BENCH_NTFY_FILE")
    if not path:
        return
    try:
        req = urllib.request.Request(Path(path).read_text().strip(), data=message.encode(),
                                     headers={"Title": title, "Priority": "4"})
        urllib.request.urlopen(req, timeout=10).close()
    except Exception as exc:
        print(f"notify failed: {type(exc).__name__}", file=sys.stderr, flush=True)


def how_long(seconds):
    minutes = max(1, round(seconds / 60))
    hours, minutes = divmod(minutes, 60)
    return " ".join(x for x in (f"{hours} hr" if hours else "", f"{minutes} min" if minutes else "") if x)


def clock(t):
    """A time of day the owner can read, in LOCATION_BENCH_TZ if set."""
    zone = None
    name = os.environ.get("LOCATION_BENCH_TZ")
    if name:
        try:
            from zoneinfo import ZoneInfo
            zone = ZoneInfo(name)
        except Exception:
            pass
    when, now = datetime.fromtimestamp(t, zone), datetime.now(zone)
    text = when.strftime("%I:%M %p").lstrip("0")
    return text if when.date() == now.date() else text + when.strftime(" %a %b ") + str(when.day)


def describe_stops(plan):
    lines = []
    for stop in plan.get("stops", []):
        line = stop["label"]
        if stop.get("miles") is not None:
            line = f"Drive {clock(stop['leave_at'])} to {clock(stop['arrive_at'])} ({stop['miles']} mi) to {line}"
        else:
            line = f"At {line} from {clock(stop['arrive_at'])}"
        line += ", stay until you turn it off" if stop["until"] - time.time() > FOREVER / 2 else f", stay until {clock(stop['until'])}"
        lines.append(line)
    return lines


def announce(plan, changed):
    """No coordinates: the push goes through a third-party service. Labels are whatever the assistant called the stop."""
    lines = describe_stops(plan)
    if plan["until"] - time.time() > FOREVER / 2:
        lines.append("Ends: only when you say turn it off.")
    else:
        lines.append(f"Ends: {clock(plan['until'])} ({how_long(plan['until'] - time.time())} from now), then back to your real location.")
    stops = plan.get("stops", [])
    if len(stops) > 1:
        title = f"Fake day scheduled: {len(stops)} stops"
    elif stops and stops[0].get("miles") is not None:
        title = f"Fake drive started to {stops[0]['label']}"
    else:
        title = "Location changed" if changed else "Fake location on"
        if stops:
            title += f": {stops[0]['label']}"
    notify(title, "\n".join(lines))


def due_events(plan):
    """(time, title, message) for everything that happens later in a plan without anyone asking."""
    events = []
    for i, stop in enumerate(plan.get("stops", [])):
        stay = "until you turn it off" if stop["until"] - stop["arrive_at"] > FOREVER / 2 else f"until {clock(stop['until'])}"
        if stop.get("miles") is not None:
            if i:
                events.append((stop["leave_at"], f"Driving to {stop['label']}",
                               f"Left at {clock(stop['leave_at'])}. {stop['miles']} mi, arriving about {clock(stop['arrive_at'])}."))
            events.append((stop["arrive_at"], f"Arrived at {stop['label']}", f"Arrived {clock(stop['arrive_at'])}. Staying {stay}."))
        elif i:
            events.append((stop["arrive_at"], f"Moved to {stop['label']}", f"Since {clock(stop['arrive_at'])}. Staying {stay}."))
    return events


def send_due_events():
    """Push anything in the current plan that has come due. Each event is sent once."""
    plan = read_plan()
    if not plan.get("id") or read_state().get("phase") != "on" or not worker_alive():
        return
    path = STATE_DIR / "events-sent.json"
    try:
        done = json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        done = {}
    sent = done["sent"] if done.get("id") == plan["id"] else []
    now = time.time()
    for n, (at, title, message) in enumerate(due_events(plan)):
        if n not in sent and at <= now:
            sent.append(n)
            tmp = STATE_DIR / "events-sent.tmp"
            tmp.write_text(json.dumps({"id": plan["id"], "sent": sent}))
            os.replace(tmp, path)
            if now - at <= 600:  # one that came due during an outage is old news by now
                notify(title, message)


def watch_events():
    while True:
        try:
            send_due_events()
        except Exception as exc:
            print(f"event check failed: {type(exc).__name__}", file=sys.stderr, flush=True)
        time.sleep(10)


RECONNECT_ALERT_AFTER = float(os.environ.get("LOCATION_BENCH_ALERT_AFTER", "45"))
PROBE_FIRST = float(os.environ.get("LOCATION_BENCH_PROBE_FIRST", "5"))
REPEAT_ALERT = float(os.environ.get("LOCATION_BENCH_REPEAT_ALERT", "1800"))


def worker(session_id, adopt=False):
    lock = open(STATE_DIR / "worker.lock", "a")
    fcntl.flock(lock, fcntl.LOCK_EX)
    state = read_state()
    if state.get("session_id") != session_id:
        return
    conn = state["conn"]
    stop = STATE_DIR / f"stop-{session_id}"
    run_log = STATE_DIR / "helper-run.log"
    awake = None
    if shutil.which("caffeinate"):
        awake = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
    proc = None

    def update(**kw):
        state.update(kw)
        write_state(state)

    def connect(resume):
        """Start the runner and wait until it is following the track. After a drop it resumes where the plan is now."""
        nonlocal proc
        env = device_env(state.get("udid"))
        if resume:
            env["LOCATION_BENCH_RESUME"] = "1"
        with open(run_log, "w") as log:
            proc = subprocess.Popen(
                [PYTHON, str(RUNNER), "developer", "dvt", "simulate-location", "play", *conn, str(STATE_DIR / "route.gpx")],
                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, env=env)
        update(helper_pid=proc.pid)
        trace(f"helper {proc.pid} started{' (resuming)' if resume else ''}")
        deadline = time.time() + TIMEOUT
        while time.time() < deadline and proc.poll() is None and not stop.exists():
            if READY in run_log.read_text(errors="replace"):
                trace(f"helper {proc.pid} ready")
                return True
            time.sleep(0.2)
        trace(f"helper {proc.pid} did not become ready: " + " | ".join(run_log.read_text(errors="replace").splitlines()[-4:]))
        end_process(proc)
        return False

    def lost_helper(reason):
        """The link is gone: close the dead helper and note why."""
        trace(f"link lost ({reason}); helper output: " + " | ".join(run_log.read_text(errors="replace").splitlines()[-4:]))
        end_process(proc)

    try:
        # After an update the new worker takes over a session the old one was holding: it starts by reconnecting.
        started = False if adopt else connect(False)
        if adopt:
            update(phase="reconnecting", down_since=time.time(), worker_version=VERSION, worker_pid=os.getpid())
            log_event("down", reason="update")
        if started or adopt:
            if started:
                update(phase="on", confirmed_at=time.time(), worker_version=VERSION, worker_pid=os.getpid())
                log_event("up", why="started")
            # Wall clock, so time spent asleep still counts toward the timer.
            next_check, bad = time.time() + 30, 0
            down_since = time.time() if adopt else None
            alerted_at, updating = None, adopt
            next_probe, backoff = 0, 5
            while not stop.exists():
                now = time.time()
                if now >= read_plan()["until"]:
                    # Re-check under the lock: a new destination may be extending the timer right now.
                    with open(STATE_DIR / "plan.lock", "a") as guard:
                        fcntl.flock(guard, fcntl.LOCK_EX)
                        if time.time() >= read_plan()["until"]:
                            update(phase="turning_off")
                            break
                if down_since is None:
                    lost = None
                    if proc.poll() is not None:
                        lost = f"helper exited with {proc.returncode}"
                    elif now >= next_check:
                        next_check = now + 30
                        healthy = session_healthy(proc.pid)
                        bad = bad + 1 if healthy is False else 0
                        if healthy:
                            update(confirmed_at=now)
                        if bad >= 2:
                            lost = "no acknowledgement from the phone for 90 s"
                    if lost:
                        lost_helper(lost)
                        down_since, alerted_at, next_probe, backoff, bad = now, None, now + PROBE_FIRST, 5, 0
                        update(phase="reconnecting", down_since=now)
                        log_event("down", reason=lost)
                else:
                    if alerted_at is None and now - down_since >= RECONNECT_ALERT_AFTER:
                        reason = why_unreachable()
                        update(down_reason=reason)
                        alerted_at = now
                        notify("Fake location DROPPED", f"Noticed at {clock(now)}. The connection to your iPhone ended, so it may be "
                               f"showing your REAL location right now.\n{reason}\nI keep trying and will put the fake location back by myself.")
                    elif alerted_at is not None and now - alerted_at >= REPEAT_ALERT:
                        alerted_at = now
                        notify("Still not connected", f"Your iPhone has been unreachable for {how_long(now - down_since)} "
                               f"(since {clock(down_since)}), so it may be showing your REAL location.\n{why_unreachable()}")
                    if now >= next_probe:
                        ok, out = helper(["remote", "rsd-info", *conn], state.get("udid"))
                        if ok and '"Services"' in out and connect(True):
                            took = time.time() - down_since
                            update(phase="on", confirmed_at=time.time(), down_since=None, down_reason=None)
                            trace(f"reconnected after {round(took)} s")
                            log_event("up", why="reconnected", down_seconds=round(took))
                            if updating:
                                notify("Location re-sent after the update", f"ReLocate {VERSION} is running. I sent your location to the phone again at "
                                       f"{clock(time.time())}, {max(1, round(took))} seconds after the update, and the phone accepted it. "
                                       "I can't see what the phone shows. If Maps still shows your real spot, tell me.")
                            elif alerted_at is not None:
                                notify("Fake location is back", f"Reconnected at {clock(time.time())} after {how_long(took)} and sent your location "
                                       "to the phone again. It accepted it, but I can't see what the phone shows. If Maps still shows your real spot, tell me.")
                            updating = False
                            down_since = alerted_at = None
                            next_check, bad = time.time() + 30, 0
                            backoff = 5
                        else:
                            backoff = min(backoff * 2, 60)
                            next_probe = time.time() + backoff
                time.sleep(0.5)
        else:
            update(phase="failed_to_start")
    finally:
        if proc:
            end_process(proc)
        why = state["phase"]
        update(phase="turning_off", helper_pid=None, down_since=None)
        if why != "failed_to_start":
            log_event("off", was=why)
        warned = False
        while not clear(state):
            update(phase="cannot_reach_phone_to_turn_off")
            if why == "failed_to_start":
                break
            if not warned:
                warned = True
                notify("Couldn't confirm turn-off", f"At {clock(time.time())} I tried to turn the fake location off but can't reach your iPhone.\n"
                       f"{why_unreachable()}\nThe session is closed, so the phone should go back to its real location by itself. "
                       "I retry and will message you when it is confirmed.")
            time.sleep(RETRY)
        else:
            update(phase="failed_to_start" if why == "failed_to_start" else "off", needs_restore=False)
            if warned or why != "failed_to_start":
                notify("Back to your real location", f"The fake location was turned off at {clock(time.time())}. Your iPhone accepted it. "
                       "If Maps still shows the old spot, close and reopen Maps.")
        stop.unlink(missing_ok=True)
        if awake:
            awake.terminate()


VERSION = "2026.12.18.2"
RELEASES = [
    ("2026.12.18.2", [
        "The server now re-sends your spot every 45 seconds, so a spot the phone drops comes back by itself.",
        "Alerts no longer say the phone 'is holding' the location. They say the phone accepted the command, and that the server cannot see what the phone shows."]),
    ("2026.12.18", [
        "Reconnects by itself: if the phone drops off (cellular, Tailscale off, locked), the server keeps trying and puts the pin back as soon as the phone answers, without moving the day's schedule.",
        "Alerts now say why (phone on cellular vs Tailscale offline), repeat every 30 minutes while it is down, and say when it is back.",
        "Every push alert is also kept in the alerts tool, so an assistant can read what the owner was told.",
        "An update re-sends a running pin by itself and sends an alert saying so. The server now re-sends the spot every 45 seconds, so a spot the phone drops comes back.",
        "Alerts no longer claim the phone 'is holding' the location: the server can only say the phone accepted the command.",
        "New tools: whats_new (this), troubleshoot (checks every part and says what to do), uptime (when the pin was up or down).",
        "Status now says when the connection was last confirmed instead of always saying the phone accepted it.",
        "The Life360 check ignores old readings and needs two bad readings before it raises an alarm; its verdict goes stale after 30 minutes.",
        "helper.log is dated and kept between sessions, with the reason a connection ended."]),
    ("2026.12.17", [
        "Whole-day schedules (plan_day), realistic drive speeds (20/45/75 mph), history, Life360 verification, the ReLocate app page."]),
]


def log_event(kind, **details):
    """One line per up/down change, for the uptime tool. Kept private to the server."""
    try:
        path = STATE_DIR / "uptime.jsonl"
        if path.exists() and path.stat().st_size > 400_000:
            path.write_text("".join(path.read_text().splitlines(True)[-1500:]))
        with open(path, "a") as f:
            f.write(json.dumps({"at": time.time(), "kind": kind, **details}) + "\n")
    except OSError:
        pass


def read_events():
    try:
        lines = (STATE_DIR / "uptime.jsonl").read_text().splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def uptime(days=7):
    """When the pin was held, and every outage, from the log the worker keeps."""
    now = time.time()
    since = now - days * 86400
    every = read_events()
    before = [e for e in every if e["at"] < since][-1:]  # what was true when the window began
    events = before + [e for e in every if e["at"] >= since][-400:]
    up_s = down_s = 0.0
    outages, state, at, why = [], None, None, ""
    for e in events:
        if state in ("up", "down") and at is not None:
            span = e["at"] - max(at, since)
            if span > 0:
                if state == "up":
                    up_s += span
                else:
                    down_s += span
        if e["kind"] == "down":
            outages.append({"from": clock(e["at"]), "reason": e.get("reason", ""), "minutes": None, "_at": e["at"]})
        elif e["kind"] == "up" and outages and outages[-1]["minutes"] is None:
            outages[-1]["minutes"] = round((e["at"] - outages[-1]["_at"]) / 60, 1)
        elif e["kind"] == "off" and outages and outages[-1]["minutes"] is None:
            outages[-1]["minutes"] = round((e["at"] - outages[-1]["_at"]) / 60, 1)
            outages[-1]["ended"] = "turned off while down"
        state, at = e["kind"], e["at"]
    if state in ("up", "down") and at is not None:
        span = now - max(at, since)
        if state == "up":
            up_s += span
        else:
            down_s += span
    for o in outages:
        if o["minutes"] is None:
            o["minutes"] = round((now - o["_at"]) / 60, 1)
            o["ended"] = "still down"
        del o["_at"]
    total = up_s + down_s
    return {"window_days": days, "now": {"up": "holding the pin", "down": "DOWN: not holding the pin", "off": "no fake location on"}.get(state, "no data yet"),
            "held_for": how_long(up_s) if up_s else "none", "down_for": how_long(down_s) if down_s else "none",
            "availability_percent": round(100 * up_s / total, 1) if total else None,
            "outages": outages[-15:],
            "note": "Counted from when the server started logging (2026-12-18). 'Down' means the server lost the phone while a fake location was meant to be on."}


def whats_new(args):
    seen = str(args.get("seen_version") or "")
    newer = []
    for version, lines in RELEASES:
        if version == seen:
            break
        newer.append({"version": version, "changes": lines})
    return {"version": VERSION, "you_have_seen": seen or None, "new_since_then": newer if seen else RELEASES[:1],
            "tools": [t["name"] for t in TOOLS],
            "about_updates": "The server updates itself whenever the owner redeploys it, so the tools always work as described here. "
                             "ChatGPT keeps the tool list it saw when the connector was added. If a tool named above is missing from your own list, "
                             "tell the owner to delete and re-add the connector, then start a new chat."}


def redact(text):
    text = re.sub(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", "<ip>", text)
    text = re.sub(r"\b(?:[0-9a-fA-F]{0,4}:){2,7}[0-9a-fA-F]{0,4}\b", "<ip>", text)
    text = re.sub(r"\b[0-9A-Fa-f]{8}-[0-9A-Fa-f]{16}\b|\b[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}\b", "<id>", text)
    return re.sub(r"/(?:Users|home)/[^/\s]+", "/<home>", text)


def troubleshoot():
    """Check every part, say in plain words what is wrong and what to do. Changes nothing."""
    now = time.time()
    state = read_state()
    plan = read_plan() if state.get("session_id") else {}
    alive = worker_alive()
    checks, todo = [], []

    def add(name, ok, detail):
        checks.append({"part": name, "ok": ok, "detail": detail})

    add("Server", True, f"Running, version {VERSION}.")
    add("Push alerts", bool(os.environ.get("LOCATION_BENCH_NTFY_FILE") and Path(os.environ["LOCATION_BENCH_NTFY_FILE"]).exists()),
        "Set up." if os.environ.get("LOCATION_BENCH_NTFY_FILE") else "Not set up: the owner will not be told when something drops.")
    peer = tailscale_peer()
    if FIXED_ADDRESS:
        add("Phone on Tailscale", None if peer is None else peer["online"],
            "Can't ask Tailscale from here." if peer is None else ("Online." if peer["online"] else "Offline: Tailscale on the phone is off, the app was closed, or it has no signal."))
    phase = state.get("phase", "off")
    add("Fake location session", phase in ("on", "off"), f"State: {phase.replace('_', ' ')}" + (f", worker {'running' if alive else 'NOT running'}." if state.get("needs_restore") or alive else "."))
    pid = state.get("helper_pid")
    if phase == "on":
        healthy = session_healthy(pid) if pid else False
        confirmed = state.get("confirmed_at")
        add("Connection to the phone", healthy if healthy is not None else None,
            "The phone is acknowledging the connection." if healthy else
            ("Can't check from this server." if healthy is None else "The phone has stopped acknowledging. It may have dropped."))
        if confirmed:
            add("Last confirmed", now - confirmed < 120, f"{how_long(now - confirmed)} ago.")
    if VERIFY:
        v = verification()
        seen = v.get("last_reading")
        add("Life360 check", v.get("verdict") in ("ok", "waiting"), f"{v.get('verdict')}. " + (f"Last reading {seen}." if seen else "No reading yet (it only writes when it gets a location update)."))
    recent = [h for h in history(60)["recent"] if h.get("from") == "server" and re.search(r"DROPPED|WRONG|Couldn't|Still not|is back|Back on track|Can't verify", h.get("what", ""))][-6:]
    log = []
    try:
        log = (STATE_DIR / "helper.log").read_text(errors="replace").splitlines()[-10:]
    except OSError:
        pass
    if phase == "reconnecting" and not alive:
        diagnosis = "The state says reconnecting, but nothing is running to reconnect. Call turn_off, then set the location again."
    elif phase == "reconnecting":
        diagnosis = f"The connection to the phone has been down since {clock(state.get('down_since') or now)}. The server is retrying by itself."
        todo += [state.get("down_reason") or why_unreachable(), "Nothing else to do: it reconnects as soon as the phone answers."]
    elif phase == "cannot_reach_phone_to_turn_off":
        diagnosis = "A turn-off was sent but the phone can't be reached to confirm it."
        todo += [why_unreachable(), "The server retries by itself."]
    elif phase == "dropped":
        diagnosis = "The session ended early (old version). Call turn_off, then set the location again."
    elif phase == "on" and not alive:
        diagnosis = "The state says on, but nothing is holding the pin. Call turn_off, then set it again."
    elif phase == "on" and any(c["part"] == "Connection to the phone" and c["ok"] is False for c in checks):
        diagnosis = "The pin is on, but the phone has stopped acknowledging the connection. It is probably about to be marked dropped."
        todo += [why_unreachable()]
    elif phase == "on" and any(c["part"] == "Connection to the phone" and c["ok"] is None for c in checks):
        diagnosis = "The server is holding the pin. It can't check the phone's side of the connection from here."
    elif phase == "on":
        diagnosis = ("The server is holding the connection and the phone is acknowledging it. That does not prove the phone shows "
                     "the fake spot: check Maps.")
        if VERIFY and verification().get("verdict") == "off":
            diagnosis += " But Life360 last reported a wrong spot; check Maps."
    elif state.get("needs_restore"):
        diagnosis = "No session is holding a pin, but one may still be set. Call turn_off."
    else:
        diagnosis = "Nothing is on. The real location is showing."
    if FIXED_ADDRESS and peer is not None and not peer["online"] and phase == "off":
        todo.append("The phone is offline on Tailscale, so a new location can't be started right now.")
    return {"diagnosis": diagnosis, "what_to_do": todo, "checks": checks, "recent_trouble": recent,
            "helper_log_tail": [redact(l) for l in log], "uptime": uptime(7)["availability_percent"],
            "note": "The server can't see what Find My or Life360 show to other people."}


def describe(state):
    out = {k: state[k] for k in ("phase", "needs_restore") if k in state}
    plan = read_plan() if state.get("session_id") else {}
    out.update({k: plan[k] for k in ("latitude", "longitude", "wander_meters") if k in plan})
    alive = worker_alive()
    if state.get("needs_restore") and not alive:
        out["warning"] = "No session is holding this. A fake location may still be set: call turn_off."
    if state.get("phase") == "on" and alive and "until" in plan:
        now = time.time()
        if plan["until"] - now > FOREVER / 2:
            out["until_turned_off"] = True
        else:
            out["minutes_left"] = max(0, round((plan["until"] - now) / 60))
        for stop in plan.get("stops", []):
            if stop.get("miles") is not None and stop["leave_at"] <= now < stop["arrive_at"]:
                out["driving"] = {"to": stop["label"], "arrives_in_minutes": max(1, round((stop["arrive_at"] - now) / 60))}
        if plan.get("stops"):
            out["schedule"] = describe_stops(plan)
        elif plan.get("arrive_at", 0) > now:
            out["driving"] = {"to": "the destination", "arrives_in_minutes": max(1, round((plan["arrive_at"] - now) / 60))}
        confirmed = state.get("confirmed_at")
        if confirmed and time.time() - confirmed < 120:
            out["note"] = (f"The phone acknowledged the connection {how_long(time.time() - confirmed)} ago. "
                           "Only Find My on another account shows what people see.")
        else:
            out["note"] = ("UNCONFIRMED: the server has not been able to confirm the connection recently"
                           + (f" (last confirmed {how_long(time.time() - confirmed)} ago)." if confirmed else ".")
                           + " Call troubleshoot.")
    if state.get("phase") == "cannot_reach_phone_to_turn_off":
        out["warning"] = ("The session is closed, so the phone should go back to its real location within about a minute, "
                          "but that isn't confirmed. " + ("A confirming turn-off is sent automatically once the phone is on Wi-Fi."
                          if alive else "Nothing is retrying: call turn_off again once the phone is on Wi-Fi."))
    if state.get("phase") == "dropped":
        out["warning"] = "The connection ended early. The phone may be showing its real location."
    if state.get("phase") == "reconnecting" and not alive:
        out["warning"] = "No session is holding this and nothing is retrying. A fake location may still be set: call turn_off, then set it again."
    elif state.get("phase") == "reconnecting":
        out["warning"] = (f"The connection to the phone is down since {clock(state.get('down_since') or time.time())}, so it may be showing its real location. "
                          + (state.get("down_reason") or "") + " The server keeps retrying and puts the pin back by itself.")
    out["server_version"] = VERSION
    return out


def read_places():
    try:
        return json.loads((STATE_DIR / "places.json").read_text())
    except FileNotFoundError:
        return {}


def check_point(latitude, longitude):
    for value, limit in ((latitude, 90), (longitude, 180)):
        if not math.isfinite(value) or abs(value) > limit:
            raise ValueError("coordinates out of range")


def resolve(args, prefix=""):
    """(lat, lon) from a saved place name or explicit coordinates; None if neither was given."""
    name = args.get(prefix + "place")
    if name:
        places = read_places()
        key = str(name).strip().lower()
        if key not in places:
            raise ValueError(f"no saved place called {key!r}. Saved: {', '.join(sorted(places)) or 'none'}")
        return places[key]["latitude"], places[key]["longitude"]
    lat, lon = args.get(prefix + "latitude"), args.get(prefix + "longitude")
    if lat is None and lon is None:
        return None
    if lat is None or lon is None:
        raise ValueError(f"give both {prefix}latitude and {prefix}longitude")
    check_point(float(lat), float(lon))
    return float(lat), float(lon)


def save_place(name, latitude, longitude):
    key = str(name).strip().lower()
    if not 0 < len(key) <= 60:
        raise ValueError("name must be 1 to 60 characters")
    check_point(latitude, longitude)
    with locked("places.lock"):
        places = read_places()
        places[key] = {"latitude": latitude, "longitude": longitude}
        tmp = STATE_DIR / "places.tmp"
        tmp.write_text(json.dumps(places))
        os.replace(tmp, STATE_DIR / "places.json")
    return {"saved": key, "places": places}


def delete_place(name):
    key = str(name).strip().lower()
    with locked("places.lock"):
        places = read_places()
        if places.pop(key, None) is None:
            raise ValueError(f"no saved place called {key!r}")
        tmp = STATE_DIR / "places.tmp"
        tmp.write_text(json.dumps(places))
        os.replace(tmp, STATE_DIR / "places.json")
    return {"deleted": key, "places": places}


def check_wander(wander_meters):
    if not 0 <= wander_meters <= MAX_WANDER_M:
        raise ValueError(f"wander_meters must be between 0 and {MAX_WANDER_M}")


def stay_seconds(args, last=True):
    if args.get("until_turned_off"):
        if not last:
            raise ValueError("only the last stop can be until_turned_off")
        return FOREVER
    hours = args.get("hours")
    if hours is None:
        raise ValueError("say how long: hours, or until_turned_off=true")
    hours = float(hours)
    if not 0 < hours <= MAX_HOURS:
        raise ValueError(f"hours must be above 0 and at most {MAX_HOURS}; for longer use until_turned_off=true")
    return hours * 3600


def label_for(args, prefix, fallback):
    return str(args.get(prefix + "label") or args.get(prefix + "place") or fallback).strip()[:80]


def track_version():
    st = os.stat(STATE_DIR / "route.gpx")
    return f"{st.st_ino}:{st.st_mtime_ns}"


def switch_confirmed(wanted):
    deadline = time.time() + 8
    while time.time() < deadline:
        try:
            if (STATE_DIR / "ack").read_text() == wanted:
                return True
        except FileNotFoundError:
            pass
        time.sleep(0.2)
    return False


def off_since(t):
    try:
        return float((STATE_DIR / "off_at").read_text()) >= t
    except FileNotFoundError:
        return False


def begin(points, plan, route, address, asked_at=None, from_session=None):
    """Play `points` on the phone: over the open session if one is on, otherwise by starting one."""
    with locked("control.lock"):
        state = read_state()
        if asked_at is not None and (off_since(asked_at) or (from_session and (
                state.get("session_id") != from_session or state.get("phase") not in ("on", "reconnecting") or not worker_alive()))):
            raise ValueError("the location was turned off while the route was loading, so the drive was not started.")
        if worker_alive():
            if state.get("v") != 2:
                raise ValueError("this session was started by an older version; call turn_off first")
            with locked("plan.lock"):
                state = read_state()
                if state.get("phase") not in ("on", "reconnecting"):
                    raise ValueError(f"a session exists but is {state.get('phase')}; call turn_off first")
                write_plan(plan)
                write_track(points)
                wanted = track_version()
                if state.get("phase") == "reconnecting":
                    return {**describe(state), "warning": "The phone is not connected right now. This change is saved and starts by itself as soon as it reconnects."}
            if switch_confirmed(wanted):
                announce(plan, changed=True)
                return {**describe(state), "note": "Switched over the existing connection; no reconnect was needed."}
            return {**describe(state), "warning": "The change was sent but the phone hasn't confirmed it. The connection may have dropped. Check status in a minute."}
        if state.get("needs_restore"):
            raise ValueError("an earlier location needs clearing; call turn_off first")
        if FIXED_ADDRESS:
            route, address = "remote", FIXED_ADDRESS
        conn = route_args(route, address)
        allowed = os.environ.get("LOCATION_BENCH_UDID")
        ok, out = helper(["remote", "rsd-info", *conn], allowed if route != "remote" else None)
        if not ok or '"Services"' not in out:
            raise ValueError("can't reach the phone. " + (
                "Starting needs the phone on Wi-Fi with Tailscale on (once started it survives cellular)." if FIXED_ADDRESS
                else "Unlock it and check it's on the same Wi-Fi as this Mac.") + " Nothing was changed.")
        udid = None
        if route != "remote" or allowed:
            found = re.search(r'"UniqueDeviceID":\s*"([^"]+)"', out)
            if not found:
                raise ValueError("reached a device but couldn't tell which one. Nothing was changed.")
            if allowed and found.group(1) != allowed:
                raise ValueError("the device that answered isn't the owner's iPhone. Nothing was changed.")
            udid = found.group(1) if route != "remote" else None
        sid = uuid.uuid4().hex
        write_plan(plan)
        write_track(points)
        write_state({"v": 2, "phase": "starting", "needs_restore": True, "session_id": sid, "conn": conn, "udid": udid})
        subprocess.Popen([sys.executable, __file__, "--worker", sid], start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=open(STATE_DIR / "worker.log", "a"))
        deadline = time.time() + TIMEOUT + 10
        while time.time() < deadline:
            state = read_state()
            if state["phase"] not in ("starting", "turning_off"):
                break
            time.sleep(0.3)
    state = read_state()
    if state["phase"] == "on":
        announce(plan, changed=False)
    return describe(state)


def set_location(args):
    point = resolve(args)
    if point is None:
        raise ValueError("give a saved place, or latitude and longitude")
    latitude, longitude = point
    stay = stay_seconds(args)
    wander, offset = float(args.get("wander_meters") or 0), float(args.get("offset_meters") or 0)
    check_wander(wander)
    if not 0 <= offset <= MAX_OFFSET_M:
        raise ValueError(f"offset_meters must be between 0 and {MAX_OFFSET_M}")
    if offset:
        distance, angle = offset * random.uniform(0.6, 1), random.uniform(0, 2 * math.pi)
        latitude, longitude = shift(latitude, longitude, distance * math.cos(angle), distance * math.sin(angle))
        latitude, longitude = round(latitude, 6), round(longitude, 6)
    now = time.time()
    plan = {"id": uuid.uuid4().hex, "latitude": latitude, "longitude": longitude, "wander_meters": wander, "until": now + stay,
            "stops": [{"label": label_for(args, "", "a pinned spot"), "arrive_at": now, "until": now + stay}]}
    return begin(hold_points(latitude, longitude, wander, min(stay, 7 * 86400) + 600), plan,
                 args.get("route", "wifi"), args.get("address"))


def fetch_json(url, data=None, timeout=20):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": "location-bench"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def distance_m(a, b):
    return math.hypot((b[0] - a[0]) * 111_320, (b[1] - a[1]) * 111_320 * math.cos(math.radians(a[0])))


def traffic_lights(path):
    lats, lons = [p[0] for p in path], [p[1] for p in path]
    query = (f"[out:json][timeout:15];node[highway=traffic_signals]"
             f"({min(lats) - .002},{min(lons) - .002},{max(lats) + .002},{max(lons) + .002});out;")
    try:
        found = fetch_json(OVERPASS, urllib.parse.urlencode({"data": query}).encode())
        return [(e["lat"], e["lon"]) for e in found["elements"]]
    except Exception:
        return None


def drive_points(coords, speeds, lights, rng):
    """Turn a road polyline into (seconds, lat, lon) once a second, with braking, turns and red lights.

    coords: [(lat, lon)], speeds: m/s for each segment between them. Returns (points, stops)."""
    # Resample to about 5 m so braking and light positions have somewhere to land.
    path, cap = [coords[0]], []
    for (a, b), speed in zip(zip(coords, coords[1:]), speeds):
        n = max(1, math.ceil(distance_m(a, b) / 5))
        for i in range(1, n + 1):
            path.append((a[0] + (b[0] - a[0]) * i / n, a[1] + (b[1] - a[1]) * i / n))
            cap.append(min(max(speed, 3), 38))
    seg = [distance_m(a, b) for a, b in zip(path, path[1:])]
    # Traffic varies every few hundred meters.
    factor, since = rng.uniform(.88, 1.05), 0
    limit = []
    for length, c in zip(seg, cap):
        since += length
        if since > 400:
            factor, since = rng.uniform(.82, 1.07), 0
        limit.append(c * factor)
    v = [limit[0]] + [min(x, y) for x, y in zip(limit, limit[1:])] + [limit[-1]]
    # Slow for real turns, measured over about 15 m either side.
    for i in range(3, len(path) - 3):
        k = math.cos(math.radians(path[i][0]))
        a1 = math.atan2(path[i][0] - path[i - 3][0], (path[i][1] - path[i - 3][1]) * k)
        a2 = math.atan2(path[i + 3][0] - path[i][0], (path[i + 3][1] - path[i][1]) * k)
        turn = abs((math.degrees(a2 - a1) + 180) % 360 - 180)
        if turn > 40:
            v[i] = min(v[i], 5.5 if turn > 65 else 9)
    waits = {}
    if lights is None:  # no map data: assume a possible light every 700 m or so
        candidates, run = [], 0
        for i, length in enumerate(seg):
            run += length
            if run > 700:
                candidates.append(i)
                run = 0
    else:
        candidates = []
        for light in lights:
            near = min(range(len(path)), key=lambda i: distance_m(path[i], light))
            if distance_m(path[near], light) < 18:
                candidates.append(near)
    last = -10_000
    for i in sorted(candidates):
        if i - last < 16 or not 3 < i < len(path) - 3:  # one decision per intersection
            continue
        last = i
        if rng.random() < .45:
            waits[i] = rng.uniform(8, 48)
            v[i] = 0.7
    v[0] = v[-1] = 0.7
    for i in range(1, len(v)):
        v[i] = min(v[i], math.sqrt(v[i - 1] ** 2 + 2 * 2.3 * seg[i - 1]))
    for i in range(len(v) - 2, -1, -1):
        v[i] = min(v[i], math.sqrt(v[i + 1] ** 2 + 2 * 2.8 * seg[i]))
    points, t, due = [(0.0, *path[0])], 0.0, 1.0
    for i, length in enumerate(seg):
        dt = length / max((v[i] + v[i + 1]) / 2, .5)
        while due <= t + dt:
            f = (due - t) / dt
            points.append((due, path[i][0] + (path[i + 1][0] - path[i][0]) * f, path[i][1] + (path[i + 1][1] - path[i][1]) * f))
            due += 1
        t += dt
        wait = waits.get(i + 1)
        if wait:
            t += wait
            points.append((t, *path[i + 1]))
            due = math.floor(t) + 1
    points.append((t + .5, *path[-1]))
    return points, len(waits)


# The router's car profile is conservative (15 mph residential, 56 mph motorway). Map its speed for
# each road (m/s) to how people actually drive it (mph): neighborhoods 20, normal roads 45, highways 75.
SPEED_MAP = [(3, 10), (6.9, 20), (11.1, 35), (15.3, 45), (18, 50), (23.6, 70), (25, 75), (30, 78)]


def road_speed(router_speed):
    x = min(max(router_speed, SPEED_MAP[0][0]), SPEED_MAP[-1][0])
    for (x0, y0), (x1, y1) in zip(SPEED_MAP, SPEED_MAP[1:]):
        if x <= x1:
            return (y0 + (y1 - y0) * (x - x0) / (x1 - x0)) * 0.44704


def road_route(start, end):
    url = (f"{ROUTER}/route/v1/driving/{start[1]:.6f},{start[0]:.6f};{end[1]:.6f},{end[0]:.6f}"
           "?overview=full&geometries=geojson&annotations=speed")
    try:
        found = fetch_json(url)["routes"][0]
        coords = [(lat, lon) for lon, lat in found["geometry"]["coordinates"]]
        speeds = [road_speed(x) for leg in found["legs"] for x in leg["annotation"]["speed"]]
    except Exception:
        raise ValueError("couldn't get a driving route between those points. Nothing was changed.") from None
    if found["distance"] > 500_000:
        raise ValueError("that drive is over 500 km; pick something shorter. Nothing was changed.")
    if len(coords) < 2 or len(speeds) != len(coords) - 1:
        raise ValueError("the route came back empty (are the two points the same?). Nothing was changed.")
    points, stops = drive_points(coords, speeds, traffic_lights(coords), random.Random())
    return points, found["distance"], stops


def current_pin():
    plan = read_plan()
    if read_state().get("phase") not in ("on", "reconnecting") or not worker_alive() or "latitude" not in plan:
        raise ValueError("no location is on to start from: give a starting place or coordinates")
    now = time.time()
    if (not plan.get("stops") and plan.get("arrive_at", 0) > now) or \
            any(s.get("miles") is not None and s["leave_at"] <= now < s["arrive_at"] for s in plan.get("stops", [])):
        raise ValueError("a drive is under way right now; give an explicit starting point, or wait until it arrives")
    point = plan["latitude"], plan["longitude"]
    for s in plan.get("stops", []):
        if s["arrive_at"] <= now and "latitude" in s:
            point = s["latitude"], s["longitude"]
    return point


def build_trip(start, legs, route, address, asked_at, from_session):
    """legs: [(point, label, stay_seconds, wander, drive?)]. Builds one track covering all of them."""
    points, stops, t, here, lights, meters = [], [], 0.0, start, 0, 0
    now = time.time()
    for point, label, stay, wander, driving in legs:
        stop = {"label": label}
        if driving:
            road, distance, reds = road_route(here, point)
            stop.update(leave_at=now + t, miles=round(distance / 1609.34, 1))
            points += [(t + p[0], p[1], p[2]) for p in road]
            t += road[-1][0]
            point = road[-1][1], road[-1][2]
            lights += reds
            meters += distance
        stop.update(arrive_at=now + t, until=now + t + stay, latitude=point[0], longitude=point[1], wander_meters=wander)
        stops.append(stop)
        delay = 20 if driving and wander else 0
        hold = hold_points(*point, wander, max(0, min(stay, 7 * 86400) - delay), start=t + delay)
        points += hold
        t += stay
        here = point
    first = stops[0]
    plan = {"id": uuid.uuid4().hex, "latitude": first["latitude"], "longitude": first["longitude"],
            "wander_meters": legs[-1][3], "until": now + t, "stops": stops}
    result = begin(points, plan, route, address, asked_at, from_session)
    if meters:
        result["trip"] = {"miles": round(meters / 1609.34, 1), "red_light_stops": lights}
    return result


def drive(args):
    stay = stay_seconds(args)
    wander = float(args.get("wander_meters") or 0)
    check_wander(wander)
    end = resolve(args, "to_")
    if end is None:
        raise ValueError("say where to drive to: to_place, or to_latitude and to_longitude")
    asked_at, from_session = time.time(), None
    start = resolve(args, "from_")
    if start is None:
        from_session = read_state().get("session_id")
        start = current_pin()
    return build_trip(start, [(end, label_for(args, "to_", "the destination"), stay, wander, True)],
                      args.get("route", "wifi"), args.get("address"), asked_at, from_session)


def plan_day(args):
    given = args.get("stops")
    if not isinstance(given, list) or not 1 <= len(given) <= MAX_STOPS:
        raise ValueError(f"stops must be a list of 1 to {MAX_STOPS} stops")
    legs = []
    for n, stop in enumerate(given):
        if not isinstance(stop, dict):
            raise ValueError("each stop must be an object")
        point = resolve(stop)
        if point is None:
            raise ValueError(f"stop {n + 1} needs a saved place, or latitude and longitude")
        wander = float(stop.get("wander_meters") or 0)
        check_wander(wander)
        legs.append((point, label_for(stop, "", f"stop {n + 1}"), stay_seconds(stop, last=n == len(given) - 1),
                     wander, bool(stop.get("drive_there"))))
    asked_at, from_session = time.time(), None
    start = legs[0][0]
    if legs[0][4]:
        start = resolve(args, "from_")
        if start is None:
            from_session = read_state().get("session_id")
            start = current_pin()
    return build_trip(start, legs, args.get("route", "wifi"), args.get("address"), asked_at, from_session)


def turn_off():
    with locked("control.lock"):
        (STATE_DIR / "off_at").write_text(str(time.time()))
        state = read_state()
        sid = state.get("session_id")
        if not sid:
            return {"phase": "off", "note": "nothing was set from here"}
        if worker_alive():
            (STATE_DIR / f"stop-{sid}").touch()
            deadline = time.time() + TIMEOUT * 2 + RETRY
            while worker_alive() and time.time() < deadline:
                time.sleep(0.3)
            if worker_alive():
                return {**describe(read_state()), "note": "Can't finish yet. It keeps retrying by itself and will turn off as soon as this Mac can reach the phone."}
            state = read_state()
        if state.get("needs_restore"):
            kill_orphan(state)
            ok = clear(state)
            state.update(phase="off" if ok else "cannot_reach_phone_to_turn_off",
                         needs_restore=not ok, helper_pid=None)
            write_state(state)
            if ok:
                notify("Back to your real location", f"The fake location was turned off at {clock(time.time())}. Your iPhone accepted it. "
                       "If Maps still shows the old spot, close and reopen Maps.")
        (STATE_DIR / f"stop-{sid}").unlink(missing_ok=True)
        return describe(state)


FIX_STEPS = [
    "Unlock the iPhone.",
    "Connect it to Wi-Fi (any network). Starting does not work on cellular.",
    "Open the Tailscale app on the iPhone and make sure it is switched on, on the owner's personal account.",
    "Call check_connection again.",
]


def check_connection():
    with locked("control.lock"):
        state = read_state()
        if worker_alive() or state.get("needs_restore"):
            return {"can_start_now": False, "reason": "A session already exists. If it is on, set_location and drive work over it; otherwise call turn_off.",
                    "current": describe(state)}
        conn = route_args("remote", FIXED_ADDRESS) if FIXED_ADDRESS else route_args("wifi", None)
        allowed = os.environ.get("LOCATION_BENCH_UDID")
        ok, out = helper(["remote", "rsd-info", *conn], None if FIXED_ADDRESS else allowed)
        found = re.search(r'"UniqueDeviceID":\s*"([^"]+)"', out)
        if ok and '"Services"' in out and (not allowed or (found and found.group(1) == allowed)):
            return {"can_start_now": True, "reason": "The owner's iPhone is reachable. set_location will work now."}
        return {"can_start_now": False, "reason": "The owner's iPhone can't be reached right now.", "how_to_fix": FIX_STEPS}


INSTRUCTIONS = """This controls the simulated GPS location of the owner's own iPhone.

How to help:
- In a new conversation call whats_new once: it lists any tools or behaviour that changed. If a tool it names is missing from your list, tell the owner to delete and re-add the connector, then start a new chat.
- "What happened", "any alerts", "did anything go wrong while I was away": call alerts. It lists every push alert the server sent, including drops, reconnects and updates.
- Anything seems wrong, "did it drop", "what happened", "why": call troubleshoot (it changes nothing) and relay the diagnosis and what_to_do in plain words. "How reliable has it been" / "was I covered at <time>": call uptime.
- FIRST, in every new conversation and before changing anything: call history. It says what is on now and what happened recently, including things the owner did from their app or that a schedule did by itself. Don't rely on what you remember from earlier chats. If something is already running and the request would replace it, say what it will replace.
- "Can I connect?" or anything failing: call check_connection and relay how_to_fix.
- "Put me in <place> for <time>": if it's a saved place (list_places), pass place. Otherwise look up the coordinates yourself and pass latitude/longitude. Ask how long only if they didn't say.
- "Precise" requests (an address, building, corner): use coordinates for that exact spot, 5 decimal places.
- "Drive me from A to B" / "drive me to school": call drive. It follows real roads with turns, braking and red-light stops, then stays at B for `hours`. If a location is already on, leave out from_* to start from the current pin.
- Anything with more than one step over time ("stay here 13 hours, then drive to the convention center for the day, then drive home and stay until I say so"): call plan_day ONCE with all the stops in order. It runs by itself on the server; do not wait and call again later. If they ask for a random place, pick a real one near them and say which.
- "Until I say so" / "indefinitely" / no end: until_turned_off=true instead of hours (on set_location, drive, or the last stop of plan_day).
- Always pass label (to_label for drive) with a short human name such as "Home" or "Austin Convention Center". It appears in the owner's push notifications.
- "Save this as school" / "my home is <address>": call save_place. "What places do I have?": list_places.
- "Am I still there?" / "how long left?" / "have I arrived?": call status.
- "Turn it off" / "put me back" / "set me home" / "go home" with no mention of driving: call turn_off, which means the real location. Only use a saved place called home when they say drive home or pin me at home.
- "Move me to another place" or "extend it" while it's on: just call set_location or drive again. It switches over the open connection, no turn_off needed. Never turn_off first to move: that shows the real location in between.

Options:
- "add uncertainty", "a radius of X m", "make it move", "not dead still": wander_meters=X (40 if no number given).
- "not right on the icon", "a bit off": offset_meters on set_location (50 if no number given).
- The size of the blue accuracy circle in Maps cannot be changed.

Limits:
- Starting from off needs the phone unlocked, on Wi-Fi, with Tailscale on. Changing location or starting a drive while already on uses the open connection.
- Once on, it has been tested to survive Wi-Fi to cellular and switching Wi-Fi networks (about 15 minutes; multi-hour is unproven).
- If the phone dies, restarts, goes onto cellular or Tailscale turns off, the real location shows. The server detects this, alerts the owner and keeps retrying; it puts the pin back by itself once the phone answers. Detection takes about a minute and isn't guaranteed.
- The owner automatically gets a push notification on their iPhone when a fake location turns on (with how long), when it changes, when a drive starts, and when it switches back to the real location. You don't need to send these.
- "Keep me at home": if a place called home is saved, call set_location with place home; if not, ask for the address and save it with save_place first. Ask how long if they didn't say.
- Drive speeds are typical road speeds with random variation. There is no live traffic data.
- Success means the phone accepted the command. It does not verify what Find My shows other people; don't claim that.
"""


def tool(name, description, props=None, required=()):
    return {"name": name, "description": description,
            "inputSchema": {"type": "object", "properties": props or {}, "required": list(required)}}


def point_props(prefix, what):
    return {prefix + "place": {"type": "string", "description": f"Saved place name for {what}, e.g. school"},
            prefix + "latitude": {"type": "number", "description": f"Latitude of {what}, if not using a saved place"},
            prefix + "longitude": {"type": "number", "description": f"Longitude of {what}, if not using a saved place"}}


HOURS = {"type": "number", "description": "How long to stay, in hours, up to 72 (for a drive: after arriving). Leave out if until_turned_off is true"}
FOREVER_PROP = {"type": "boolean", "default": False, "description": "Stay until the owner says to turn it off, with no end time. Use instead of hours"}
WANDER = {"type": "number", "default": 0,
          "description": "Makes the dot stroll slowly, with pauses, within this many meters of the point. 0 = still. 20-50 = inside a building. Max 2000."}
ROUTE = {"route": {"type": "string", "enum": ["wifi", "usb", "remote"], "default": "wifi"},
         "address": {"type": "string", "description": "Only for route=remote: phone IP or host"}}

TOOLS = [
    tool("set_location",
         "Put the owner's iPhone at a location for a number of hours, then turn it off automatically. Give a saved "
         "place or coordinates. If a location is already on, this moves it without reconnecting.",
         {**point_props("", "the location"), "hours": HOURS, "until_turned_off": FOREVER_PROP, "wander_meters": WANDER,
          "label": {"type": "string", "description": "Short name for this spot, shown in the owner's notifications, e.g. Home"},
          "offset_meters": {"type": "number", "default": 0,
                            "description": "Shifts the point about this many meters in a random direction, so it isn't exactly on a map icon. 30-80 is typical. Max 5000."},
          **ROUTE}),
    tool("drive",
         "Simulate the owner's iPhone driving along real roads from A to B, with realistic speeds, slowing for turns and "
         "stopping at some red lights, then stay at B. Leave out from_* to start at the current pin.",
         {**point_props("from_", "the start"), **point_props("to_", "the destination"), "hours": HOURS,
          "until_turned_off": FOREVER_PROP, "wander_meters": WANDER,
          "to_label": {"type": "string", "description": "Short name of the destination, shown in notifications"}, **ROUTE}),
    tool("plan_day",
         "Schedule a sequence of locations in one call, e.g. stay at home 13 hours, drive to a convention center and stay 8 hours, "
         "then drive home and stay until turned off. It runs by itself on the server, including the drives along real roads. "
         "Replaces whatever is currently on.",
         {"stops": {"type": "array", "minItems": 1, "maxItems": MAX_STOPS, "description": "In order. The first stop starts now.",
                    "items": {"type": "object", "properties": {
                        **point_props("", "this stop"),
                        "label": {"type": "string", "description": "Short name, shown in notifications, e.g. Home"},
                        "hours": HOURS, "until_turned_off": FOREVER_PROP, "wander_meters": WANDER,
                        "drive_there": {"type": "boolean", "default": False,
                                        "description": "True to drive to this stop along real roads from the previous one. False to appear there."}}}},
          **point_props("from_", "where to start from, only if the first stop has drive_there and nothing is on"), **ROUTE},
         ("stops",)),
    tool("turn_off", "Stop the fake location now and tell the iPhone to use its real location."),
    tool("status", "Show whether a fake location is on, where, whether it is still driving, how long is left, and any warning."),
    tool("history", "Read what is on now and what has happened recently: every change, whether it came from an assistant, "
         "the owner's app or a schedule, plus arrivals, drops and turn-offs. Call this first in a new conversation and before changing anything.",
         {"limit": {"type": "integer", "default": 30, "description": "How many recent entries"}}),
    tool("verify_location", "Check what location the iPhone itself last reported, compared with where it should be. Use for "
         "'is it working?' or 'am I still there?'. Only available if the owner set up verification; otherwise it says what the options are."),
    tool("whats_new", "What this server can do now and what changed recently. Call once at the start of a chat. "
         "Pass seen_version if you remember one.", {"seen_version": {"type": "string"}}),
    tool("alerts", "The push alerts the server has sent the owner (dropped, back, wrong location, update installed, turned on or off), "
         "newest last, with their full text. Use to know what happened while the owner was away.",
         {"limit": {"type": "integer", "default": 20}, "since_hours": {"type": "number", "description": "Only alerts from the last N hours"}}),
    tool("troubleshoot", "Check every part (server, phone on Tailscale, connection, Life360 check, alerts) and say in plain words what is wrong "
         "and what the owner should do. Use whenever something seems wrong, the pin may have dropped, or the owner asks what happened. Changes nothing."),
    tool("uptime", "When the fake location was held and when it was down, with every outage, its length and its cause. "
         "Use for 'how reliable has it been' or 'was I covered at 3 pm'.", {"days": {"type": "integer", "default": 7}}),
    tool("check_connection", "Check, without changing anything, whether a location can be started on the iPhone right now. "
         "If not, returns the steps the owner should take to connect."),
    tool("save_place", "Save a named location such as home, school or gym for later use. Overwrites a place with the same name.",
         {"name": {"type": "string"}, "latitude": {"type": "number"}, "longitude": {"type": "number"}},
         ("name", "latitude", "longitude")),
    tool("list_places", "List the owner's saved places."),
    tool("delete_place", "Delete a saved place.", {"name": {"type": "string"}}, ("name",)),
]


def call(name, args):
    if name == "set_location":
        return set_location(args)
    if name == "drive":
        return drive(args)
    if name == "plan_day":
        return plan_day(args)
    if name == "turn_off":
        return turn_off()
    if name == "status":
        return describe(read_state())
    if name == "history":
        return history(max(1, min(int(args.get("limit") or 30), 200)))
    if name == "verify_location":
        return verification()
    if name == "whats_new":
        return whats_new(args)
    if name == "alerts":
        return alerts(args)
    if name == "troubleshoot":
        return troubleshoot()
    if name == "uptime":
        return uptime(max(1, min(int(args.get("days") or 7), 90)))
    if name == "check_connection":
        return check_connection()
    if name == "save_place":
        return save_place(args["name"], float(args["latitude"]), float(args["longitude"]))
    if name == "list_places":
        return {"places": read_places()}
    if name == "delete_place":
        return delete_place(args["name"])
    raise ValueError(f"unknown tool {name}")


CHANGES = {"set_location", "drive", "plan_day", "turn_off", "save_place", "delete_place"}


def handle(msg, remote_client=False, source="claude code"):
        if not isinstance(msg, dict) or "id" not in msg or "method" not in msg:
            return None
        method, params = msg["method"], msg.get("params") or {}
        reply = {"jsonrpc": "2.0", "id": msg["id"]}
        if method == "initialize":
            reply["result"] = {"protocolVersion": params.get("protocolVersion", "2025-06-18"),
                               "capabilities": {"tools": {}}, "instructions": INSTRUCTIONS,
                               "serverInfo": {"name": "location-bench", "version": VERSION}}
        elif method == "ping":
            reply["result"] = {}
        elif method == "tools/list":
            reply["result"] = {"tools": TOOLS}
        elif method == "tools/call":
            args = {}
            try:
                args = params.get("arguments") or {}
                if remote_client and (args.get("route", "wifi") != "wifi" or args.get("address")):
                    raise ValueError("only the wifi route is allowed over the web")
                result = call(params.get("name"), args)
                if params.get("name") in CHANGES:
                    remember(source, params["name"], asked=args)
                reply["result"] = {"content": [{"type": "text", "text": json.dumps(result)}]}
            except Exception as exc:
                if params.get("name") in CHANGES:
                    remember(source, params["name"], asked=args, failed=str(exc)[:300])
                reply["result"] = {"isError": True, "content": [{"type": "text", "text": str(exc)}]}
        else:
            reply["error"] = {"code": -32601, "message": "method not found"}
        return reply


def adopt_running_session():
    """After an update: if an older version's worker is holding the pin, replace it. The new worker reconnects at once
    and picks the plan up where it is now. Returns True if it did."""
    with locked("control.lock"):
        state = read_state()
        sid = state.get("session_id")
        if (not sid or state.get("v") != 2 or state.get("phase") not in ("on", "reconnecting", "dropped")
                or state.get("worker_version") == VERSION or not worker_alive()):
            return False
        # The worker first: if the helper died first, the old worker would report a drop.
        found = subprocess.run(["pgrep", "-f", f"location_mcp.py --worker {sid}"], capture_output=True, text=True).stdout.split()
        for pid in found:
            if int(pid) != os.getpid():
                try:
                    os.kill(int(pid), signal.SIGKILL)
                except OSError:
                    pass
        for _ in range(50):
            if not worker_alive():
                break
            time.sleep(0.2)
        if worker_alive():
            trace("update: could not stop the old worker; leaving the session as it is")
            return False
        kill_orphan(state)
        time.sleep(4)  # let the phone finish closing the old connection, or it can clear the spot we are about to send
        state.update(phase="reconnecting", helper_pid=None, down_since=time.time())
        write_state(state)
        trace(f"update to {VERSION}: replacing the old worker; it reconnects and resumes the plan")
        subprocess.Popen([sys.executable, __file__, "--worker", sid, "--adopt"], start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=open(STATE_DIR / "worker.log", "a"))
        return True


def announce_update():
    """Once per new version: tell the owner, and put a running pin back under the new code."""
    path = STATE_DIR / "version"
    try:
        previous = path.read_text().strip()
    except OSError:
        previous = ""
    if previous == VERSION:
        return
    state = read_state()
    holding = state.get("phase") in ("on", "reconnecting", "dropped") and worker_alive()
    news = RELEASES[0][1][0] if RELEASES and RELEASES[0][0] == VERSION else ""
    notify(f"ReLocate updated to {VERSION}", (f"{news}\n" if news else "")
           + ("Your fake location will be re-applied now. Expect a gap of a few seconds."
              if holding else "No fake location was on, so nothing to re-apply."))
    path.write_text(VERSION)
    if holding and os.environ.get("LOCATION_BENCH_AUTO_ADOPT", "1") != "0":
        adopt_running_session()


def serve():
    for line in sys.stdin:
        try:
            reply = handle(json.loads(line))
        except ValueError:
            continue
        if reply:
            print(json.dumps(reply), flush=True)


def serve_http(port, token_file):
    """Streamable HTTP on loopback only, at /<secret>/mcp. Meant to sit behind a tunnel."""
    import hmac
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    token = Path(token_file).read_text().strip()
    if len(token) < 32:
        sys.exit("token must be at least 32 characters")
    path = f"/{token}/mcp".encode()
    app_path = f"/{token}/".encode()
    app_file = Path(__file__).resolve().with_name("dashboard.html")

    class Handler(BaseHTTPRequestHandler):
        timeout = 15

        def log_message(self, *args):
            pass  # the default log line contains the secret path

        def send(self, code, body=b""):
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def allowed(self):
            return hmac.compare_digest(self.path.encode("utf-8", "replace"), path)

        def do_GET(self):
            if hmac.compare_digest(self.path.encode("utf-8", "replace"), app_path) and app_file.exists():
                body = app_file.read_bytes()
                self.send_response(200)
                for k, v in (("Content-Type", "text/html; charset=utf-8"), ("Content-Length", str(len(body))),
                             ("Cache-Control", "no-store"), ("Referrer-Policy", "no-referrer"), ("X-Frame-Options", "DENY"),
                             ("X-Robots-Tag", "noindex"),
                             ("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'")):
                    self.send_header(k, v)
                self.end_headers()
                return self.wfile.write(body)
            self.send(405 if self.allowed() else 404)

        def do_POST(self):
            if not self.allowed():
                return self.send(404)
            try:
                size = int(self.headers.get("Content-Length", ""))
                if not 0 < size <= 65536:
                    raise ValueError
                msg = json.loads(self.rfile.read(size))
            except ValueError:
                return self.send(400)
            if isinstance(msg, dict) and msg.get("method") == "tools/call":
                name = str((msg.get("params") or {}).get("name"))[:40]
                with open(STATE_DIR / "web.log", "a") as log:
                    log.write(f"{time.strftime('%F %T')} {name!r}\n")
            reply = handle(msg, remote_client=True,
                           source="app" if self.headers.get("X-ReLocate-Client") == "app" else "assistant")
            if reply is None:
                return self.send(202)
            self.send(200, json.dumps(reply).encode())

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=watch_events, daemon=True).start()
    threading.Thread(target=lambda: (time.sleep(2), announce_update()), daemon=True).start()
    if VERIFY:
        threading.Thread(target=watch_location, daemon=True).start()
    server.serve_forever()


if __name__ == "__main__":
    os.umask(0o077)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if sys.argv[1:2] == ["--worker"]:
        worker(sys.argv[2], adopt="--adopt" in sys.argv[3:])
    elif sys.argv[1:2] == ["--adopt-now"]:
        print(adopt_running_session())
    elif sys.argv[1:2] == ["--http"]:
        serve_http(int(sys.argv[2]), sys.argv[3])
    else:
        serve()
