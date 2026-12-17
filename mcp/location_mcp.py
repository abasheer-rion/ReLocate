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
import uuid
from contextlib import contextmanager
from pathlib import Path

STATE_DIR = Path(os.environ.get("LOCATION_BENCH_STATE", Path.home() / ".local/state/location-bench-mcp"))
HELPER = os.environ.get("LOCATION_BENCH_HELPER", "pymobiledevice3")
READY = "Press Ctrl+C to send a SIGINT"
# `play` prints this only after its first point has been accepted by the phone.
READY_PLAY = "waiting for"
MAX_WANDER_M = 2000
MAX_OFFSET_M = 5000
TIMEOUT = float(os.environ.get("LOCATION_BENCH_TIMEOUT", "25"))
RETRY = float(os.environ.get("LOCATION_BENCH_RETRY", "20"))
MAX_HOURS = 72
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


def write_gpx(path, latitude, longitude, radius, seconds):
    start = time.time()
    with open(path, "w") as f:
        f.write('<?xml version="1.0"?><gpx version="1.1" creator="location-bench"><trk><trkseg>\n')
        for t, east, north in wander_path(radius, seconds, random.Random()):
            lat, lon = shift(latitude, longitude, east, north)
            stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(start + t))
            f.write(f'<trkpt lat="{lat:.6f}" lon="{lon:.6f}"><time>{stamp}</time></trkpt>\n')
        f.write("</trkseg></trk></gpx>\n")


def worker(session_id):
    lock = open(STATE_DIR / "worker.lock", "a")
    fcntl.flock(lock, fcntl.LOCK_EX)
    state = read_state()
    if state.get("session_id") != session_id:
        return
    conn = state["conn"]
    stop = STATE_DIR / f"stop-{session_id}"
    awake = None
    if shutil.which("caffeinate"):
        awake = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])

    def update(**kw):
        state.update(kw)
        write_state(state)

    log_path = STATE_DIR / "helper.log"
    proc = None
    try:
        ready = READY
        action = ["set", *conn, "--", str(state["latitude"]), str(state["longitude"])]
        if state.get("wander_meters"):
            gpx = STATE_DIR / "route.gpx"
            write_gpx(gpx, state["latitude"], state["longitude"], state["wander_meters"],
                      state["until"] - time.time() + 600)
            ready, action = READY_PLAY, ["play", *conn, str(gpx)]
        with open(log_path, "w") as log:
            proc = subprocess.Popen(
                [HELPER, "developer", "dvt", "simulate-location", *action],
                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                env=device_env(state.get("udid")))
        update(helper_pid=proc.pid)
        deadline = time.time() + TIMEOUT
        while time.time() < deadline and proc.poll() is None and not stop.exists():
            if ready in log_path.read_text(errors="replace"):
                update(phase="on")
                break
            time.sleep(0.2)
        if state["phase"] == "on":
            # Wall clock, so time spent asleep still counts toward the timer.
            next_check, bad = time.time() + 30, 0
            while time.time() < state["until"] and not stop.exists():
                if proc.poll() is not None and state["phase"] != "dropped":
                    update(phase="dropped")
                if state["phase"] == "on" and time.time() >= next_check:
                    next_check = time.time() + 30
                    bad = bad + 1 if session_healthy(proc.pid) is False else 0
                    if bad >= 2:
                        update(phase="dropped")
                time.sleep(0.5)
        else:
            update(phase="failed_to_start")
    finally:
        if proc:
            end_process(proc)
        why = state["phase"]
        update(phase="turning_off", helper_pid=None)
        while not clear(state):
            update(phase="cannot_reach_phone_to_turn_off")
            if why == "failed_to_start":
                break
            time.sleep(RETRY)
        else:
            update(phase="failed_to_start" if why == "failed_to_start" else "off", needs_restore=False)
        stop.unlink(missing_ok=True)
        if awake:
            awake.terminate()


def describe(state):
    out = {k: state[k] for k in ("phase", "latitude", "longitude", "wander_meters", "needs_restore") if k in state}
    alive = worker_alive()
    if state.get("needs_restore") and not alive:
        out["warning"] = "No session is holding this. A fake location may still be set: call turn_off."
    if state.get("phase") == "on" and alive:
        out["minutes_left"] = max(0, round((state["until"] - time.time()) / 60))
        out["note"] = ("The phone accepted the location. A dropped connection is not always detected; "
                       "only Find My on another account shows what people see.")
    if state.get("phase") == "cannot_reach_phone_to_turn_off":
        out["warning"] = ("The session is closed, so the phone should go back to its real location within about a minute, "
                          "but that isn't confirmed. " + ("A confirming turn-off is sent automatically once the phone is on Wi-Fi."
                          if alive else "Nothing is retrying: call turn_off again once the phone is on Wi-Fi."))
    if state.get("phase") == "dropped":
        out["warning"] = "The connection ended early. The phone may be showing its real location."
    return out


def set_location(latitude, longitude, hours, route="wifi", address=None, wander_meters=0, offset_meters=0):
    for value, limit in ((latitude, 90), (longitude, 180)):
        if not math.isfinite(value) or abs(value) > limit:
            raise ValueError("coordinates out of range")
    if not 0 < hours <= MAX_HOURS:
        raise ValueError(f"hours must be above 0 and at most {MAX_HOURS}")
    if not 0 <= wander_meters <= MAX_WANDER_M:
        raise ValueError(f"wander_meters must be between 0 and {MAX_WANDER_M}")
    if not 0 <= offset_meters <= MAX_OFFSET_M:
        raise ValueError(f"offset_meters must be between 0 and {MAX_OFFSET_M}")
    if offset_meters:
        distance, angle = offset_meters * random.uniform(0.6, 1), random.uniform(0, 2 * math.pi)
        latitude, longitude = shift(latitude, longitude, distance * math.cos(angle), distance * math.sin(angle))
        latitude, longitude = round(latitude, 6), round(longitude, 6)
    if FIXED_ADDRESS:
        route, address = "remote", FIXED_ADDRESS
    conn = route_args(route, address)
    with locked("control.lock"):
        if worker_alive() or read_state().get("needs_restore"):
            raise ValueError("a location is already set or needs clearing; call turn_off first")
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
        write_state({"phase": "starting", "needs_restore": True, "session_id": sid, "conn": conn, "udid": udid,
                     "latitude": latitude, "longitude": longitude, "wander_meters": wander_meters, "until": time.time() + hours * 3600})
        subprocess.Popen([sys.executable, __file__, "--worker", sid], start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=open(STATE_DIR / "worker.log", "a"))
        deadline = time.time() + TIMEOUT + 10
        while time.time() < deadline:
            state = read_state()
            if state["phase"] not in ("starting", "turning_off"):
                break
            time.sleep(0.3)
    return describe(read_state())


def turn_off():
    with locked("control.lock"):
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
            return {"can_start_now": False, "reason": "A session already exists. Call turn_off before starting another.",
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
- "Can I connect?" or anything failing: call check_connection and relay how_to_fix.
- "Put me in <place> for <time>": look up the place's latitude and longitude yourself, convert the time to hours, call set_location. Ask how long only if they didn't say.
- "Precise" requests (an address, building, corner): use coordinates for that exact spot, 5 decimal places.
- "Am I still there?" / "how long left?": call status.
- "Turn it off" / "put me back" / "set me home": call turn_off. Home means the real location; never set home coordinates for this.
- "Move me to another place" or "extend it": call turn_off, confirm it says off, then set_location again. This needs the phone on Wi-Fi.

Options for set_location:
- "add uncertainty", "a radius of X m", "make it move", "not dead still": wander_meters=X (use 40 if no number given).
- "not right on the icon", "a bit off", "nudge it": offset_meters (use 50 if no number given).
- They combine. The point is offset first, then wanders around the shifted point.
- The size of the blue accuracy circle in Maps cannot be changed; the iPhone only accepts coordinates. wander_meters is the closest thing.
- To change these on a running session: turn_off, then set_location again (needs Wi-Fi).

What it can do: any point on earth, one at a time, still or wandering nearby (no point-to-point routes), from about 1 minute to 72 hours, with automatic turn-off.

Limits:
- Starting needs the phone unlocked, on Wi-Fi, with Tailscale on.
- Once on, it has been tested to survive Wi-Fi to cellular and switching Wi-Fi networks (about 15 minutes of testing; multi-hour is unproven).
- If the phone dies, restarts or Tailscale turns off, the real location shows.
- Success means the phone accepted the command. It does not verify what Find My shows other people; don't claim that.
"""


def tool(name, description, props=None, required=()):
    return {"name": name, "description": description,
            "inputSchema": {"type": "object", "properties": props or {}, "required": list(required)}}


TOOLS = [
    tool("set_location",
         "Set the owner's iPhone to a fixed location for a number of hours, then turn it off automatically. "
         "Look up coordinates yourself when given a place name. Starting needs the phone on Wi-Fi; "
         "if the connection to the phone is lost later, the real location shows.",
         {"latitude": {"type": "number", "description": "-90 to 90. Use 5 decimals for a precise spot, e.g. 39.90420"},
          "longitude": {"type": "number", "description": "-180 to 180, e.g. 116.40740"},
          "hours": {"type": "number", "description": "How long to keep it on, up to 72"},
          "wander_meters": {"type": "number", "default": 0,
                            "description": "Makes the dot move: it strolls slowly, with pauses, anywhere within this many meters of the point. 0 = dead still. 20-50 = inside a building, 100-300 = around a block. Max 2000."},
          "offset_meters": {"type": "number", "default": 0,
                            "description": "Shifts the point by about this many meters in a random direction, so it isn't exactly on a map icon. 30-80 is typical. Max 5000."},
          "route": {"type": "string", "enum": ["wifi", "usb", "remote"], "default": "wifi"},
          "address": {"type": "string", "description": "Only for route=remote: phone IP or host"}},
         ("latitude", "longitude", "hours")),
    tool("turn_off", "Stop the fake location now and tell the iPhone to use its real location."),
    tool("status", "Show whether a fake location is on, where, how long is left, and any warning (such as a dropped connection)."),
    tool("check_connection", "Check, without changing anything, whether a location can be set on the iPhone right now. "
         "If not, returns the steps the owner should take to connect."),
]


def call(name, args):
    if name == "set_location":
        return set_location(float(args["latitude"]), float(args["longitude"]), float(args["hours"]),
                            args.get("route", "wifi"), args.get("address"),
                            float(args.get("wander_meters") or 0), float(args.get("offset_meters") or 0))
    if name == "turn_off":
        return turn_off()
    if name == "status":
        return describe(read_state())
    if name == "check_connection":
        return check_connection()
    raise ValueError(f"unknown tool {name}")


def handle(msg, remote_client=False):
        if not isinstance(msg, dict) or "id" not in msg or "method" not in msg:
            return None
        method, params = msg["method"], msg.get("params") or {}
        reply = {"jsonrpc": "2.0", "id": msg["id"]}
        if method == "initialize":
            reply["result"] = {"protocolVersion": params.get("protocolVersion", "2025-06-18"),
                               "capabilities": {"tools": {}}, "instructions": INSTRUCTIONS,
                               "serverInfo": {"name": "location-bench", "version": "1.0.0"}}
        elif method == "ping":
            reply["result"] = {}
        elif method == "tools/list":
            reply["result"] = {"tools": TOOLS}
        elif method == "tools/call":
            try:
                args = params.get("arguments") or {}
                if remote_client and (args.get("route", "wifi") != "wifi" or args.get("address")):
                    raise ValueError("only the wifi route is allowed over the web")
                result = call(params.get("name"), args)
                reply["result"] = {"content": [{"type": "text", "text": json.dumps(result)}]}
            except Exception as exc:
                reply["result"] = {"isError": True, "content": [{"type": "text", "text": str(exc)}]}
        else:
            reply["error"] = {"code": -32601, "message": "method not found"}
        return reply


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
            self.send(405 if self.allowed() else 404)

        def do_POST(self):
            if not self.allowed():
                return self.send(404)
            try:
                size = int(self.headers.get("Content-Length", ""))
                if not 0 < size <= 16384:
                    raise ValueError
                msg = json.loads(self.rfile.read(size))
            except ValueError:
                return self.send(400)
            if isinstance(msg, dict) and msg.get("method") == "tools/call":
                name = str((msg.get("params") or {}).get("name"))[:40]
                with open(STATE_DIR / "web.log", "a") as log:
                    log.write(f"{time.strftime('%F %T')} {name!r}\n")
            reply = handle(msg, remote_client=True)
            if reply is None:
                return self.send(202)
            self.send(200, json.dumps(reply).encode())

    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()


if __name__ == "__main__":
    os.umask(0o077)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if sys.argv[1:2] == ["--worker"]:
        worker(sys.argv[2])
    elif sys.argv[1:2] == ["--http"]:
        serve_http(int(sys.argv[2]), sys.argv[3])
    else:
        serve()
