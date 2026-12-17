"""End to end over stdio against a fake helper. Never touches a phone."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

FAKE = '''#!/usr/bin/env python3
import os, signal, sys
root = os.environ["FAKE_ROOT"]
if os.path.exists(root + "/unreachable"):
    sys.exit(1)
a = sys.argv
open(root + "/calls", "a").write(" ".join(a[1:]) + chr(10))
if a[1:3] == ["remote", "rsd-info"]:
    print('{"Properties":{"UniqueDeviceID": "FAKE-PHONE"},"Services":{}}')
elif "--remotepairing-host" not in a and os.environ.get("PYMOBILEDEVICE3_UDID") != "FAKE-PHONE":
    sys.exit(3)  # set and clear must be pinned to the probed phone
elif "clear" in a:
    if os.path.exists(root + "/pin"):
        os.unlink(root + "/pin")
'''

# Stand-in for the pymobiledevice3 package, so the real runner is what gets tested.
FAKE_BASE = '''
import re
from datetime import datetime
from typing import NamedTuple
class P(NamedTuple):
    latitude: float
    longitude: float
    time: datetime
def iter_gpx_track_points(filename):
    for a, b, t in re.findall(r'lat="([^"]+)" lon="([^"]+)"><time>([^<]+)Z', open(filename).read()):
        yield P(float(a), float(b), datetime.fromisoformat(t + "+00:00"))
class LocationSimulationBase:
    async def play_gpx_file(self, filename): raise AssertionError("runner did not patch play")
'''
FAKE_MAIN = '''
import asyncio, os, sys
from pymobiledevice3.services.dvt.instruments.location_simulation_base import LocationSimulationBase
class Sim(LocationSimulationBase):
    async def set(self, lat, lon):
        open(os.environ["FAKE_ROOT"] + "/pin", "w").write(f"{lat} {lon}")
def main():
    try:
        asyncio.run(Sim().play_gpx_file(sys.argv[-1]))
    except KeyboardInterrupt:
        pass
'''


def install_fake_package(root):
    pkg = root / "fakepkg" / "pymobiledevice3"
    deep = pkg / "services" / "dvt" / "instruments"
    deep.mkdir(parents=True)
    (pkg / "__main__.py").write_text(FAKE_MAIN)
    (deep / "location_simulation_base.py").write_text(FAKE_BASE)
    for d in (pkg, pkg / "services", pkg / "services" / "dvt", deep):
        (d / "__init__.py").write_text("")
    return str(root / "fakepkg")


class MCPTests(unittest.TestCase):
    extra_env = {}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        helper = self.root / "helper"
        helper.write_text(FAKE.replace("/usr/bin/env python3", sys.executable))
        helper.chmod(0o700)
        env = {**os.environ, "FAKE_ROOT": tmp.name, "LOCATION_BENCH_HELPER": str(helper),
               "LOCATION_BENCH_STATE": str(self.root / "state"),
               "LOCATION_BENCH_PYTHON": sys.executable, "PYTHONPATH": install_fake_package(self.root),
               "LOCATION_BENCH_ROUTER": "http://127.0.0.1:9", "LOCATION_BENCH_OVERPASS": "http://127.0.0.1:9",
               "LOCATION_BENCH_TIMEOUT": "4", "LOCATION_BENCH_RETRY": "0.5", **self.extra_env}
        env.pop("PYTHONUNBUFFERED", None)
        self.server = subprocess.Popen([sys.executable, str(Path(__file__).with_name("location_mcp.py"))],
                                       env=env, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.addCleanup(self.stop_server)

    def stop_server(self):
        (self.root / "unreachable").unlink(missing_ok=True)
        self.call("turn_off")
        self.server.stdin.close()
        self.server.wait(5)
        self.server.stdout.close()

    def call(self, name, /, **args):
        msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}
        self.server.stdin.write(json.dumps(msg) + "\n")
        self.server.stdin.flush()
        result = json.loads(self.server.stdout.readline())["result"]
        text = result["content"][0]["text"]
        return text if result.get("isError") else json.loads(text)

    def set(self, hours=1):
        return self.call("set_location", latitude=39.9042, longitude=116.4074, hours=hours)

    def wait_for(self, phase):
        for _ in range(100):
            state = self.call("status")
            if state["phase"] == phase:
                return state
            time.sleep(0.2)
        self.fail(f"never reached {phase}: {state}")

    def test_set_then_turn_off(self):
        self.assertEqual(self.set()["phase"], "on")
        self.assertEqual((self.root / "pin").read_text(), "39.9042 116.4074")
        self.assertEqual(self.call("turn_off")["phase"], "off")
        self.assertFalse((self.root / "pin").exists())

    def test_timer_turns_it_off(self):
        self.assertEqual(self.set(hours=3 / 3600)["phase"], "on")
        self.assertFalse(self.wait_for("off")["needs_restore"])
        self.assertFalse((self.root / "pin").exists())

    def test_unreachable_phone_changes_nothing(self):
        (self.root / "unreachable").touch()
        self.assertIn("Nothing was changed", self.set())
        self.assertEqual(self.call("status")["phase"], "off")

    def test_timer_retries_until_phone_is_back(self):
        self.assertEqual(self.set(hours=3 / 3600)["phase"], "on")
        (self.root / "unreachable").touch()
        self.wait_for("cannot_reach_phone_to_turn_off")
        (self.root / "unreachable").unlink()
        self.wait_for("off")

    def test_turn_off_reports_unreachable(self):
        self.assertEqual(self.set()["phase"], "on")
        (self.root / "unreachable").touch()
        self.assertTrue(self.call("turn_off")["needs_restore"])
        (self.root / "unreachable").unlink()
        self.assertFalse(self.call("turn_off")["needs_restore"])

    def test_check_connection(self):
        self.assertTrue(self.call("check_connection")["can_start_now"])
        (self.root / "unreachable").touch()
        result = self.call("check_connection")
        self.assertFalse(result["can_start_now"])
        self.assertTrue(result["how_to_fix"])

    def test_wander_and_offset(self):
        import math
        import re
        result = self.call("set_location", latitude=39.9042, longitude=116.4074, hours=1,
                           wander_meters=100, offset_meters=500)
        self.assertEqual((result["phase"], result["wander_meters"]), ("on", 100))
        lat0, lon0 = result["latitude"], result["longitude"]

        def meters(lat, lon, a, b):
            return math.hypot((lat - a) * 111320, (lon - b) * 111320 * math.cos(math.radians(a)))

        self.assertTrue(290 < meters(lat0, lon0, 39.9042, 116.4074) < 510)
        points = [(float(a), float(b)) for a, b in
                  re.findall(r'lat="([^"]+)" lon="([^"]+)"', (self.root / "state" / "route.gpx").read_text())]
        self.assertGreater(len(set(points)), 20)
        self.assertLess(max(meters(a, b, lat0, lon0) for a, b in points), 102)
        self.assertLess(max(meters(*p, *q) for p, q in zip(points, points[1:])), 14)
        self.assertEqual(self.call("turn_off")["phase"], "off")
        self.assertFalse((self.root / "pin").exists())

    def test_move_without_reconnecting(self):
        self.assertEqual(self.set()["phase"], "on")
        pid = json.loads((self.root / "state" / "state.json").read_text())["helper_pid"]
        result = self.call("set_location", latitude=10, longitude=20, hours=2)
        self.assertEqual((result["phase"], result["latitude"]), ("on", 10))
        for _ in range(30):
            if (self.root / "pin").read_text() == "10.0 20.0":
                break
            time.sleep(0.2)
        self.assertEqual((self.root / "pin").read_text(), "10.0 20.0")
        self.assertEqual(json.loads((self.root / "state" / "state.json").read_text())["helper_pid"], pid)
        self.assertGreater(self.call("status")["minutes_left"], 100)

    def test_extending_keeps_it_on_past_the_first_timer(self):
        self.assertEqual(self.set(hours=5 / 3600)["phase"], "on")
        self.assertEqual(self.set(hours=1)["phase"], "on")
        time.sleep(7)
        self.assertEqual(self.call("status")["phase"], "on")

    def test_places(self):
        self.call("save_place", name="School", latitude=39.9042, longitude=116.4074)
        self.assertIn("school", self.call("list_places")["places"])
        self.assertEqual(self.call("set_location", place="school", hours=1)["latitude"], 39.9042)
        self.assertIn("no saved place", self.call("set_location", place="gym", hours=1))
        self.assertEqual(self.call("delete_place", name="school")["places"], {})

    def test_drive_without_a_route_changes_nothing(self):
        result = self.call("drive", from_latitude=1, from_longitude=1, to_latitude=1.01, to_longitude=1.01, hours=1)
        self.assertIn("Nothing was changed", result)
        self.assertEqual(self.call("status")["phase"], "off")

    def test_drive_needs_a_start(self):
        self.assertIn("start from", self.call("drive", to_latitude=1, to_longitude=1, hours=1))

    def test_history_shows_what_happened(self):
        self.call("set_location", latitude=1, longitude=1, hours=1, label="Library")
        self.call("turn_off")
        result = self.call("history")
        self.assertEqual(result["now"]["phase"], "off")
        said = [e["what"] for e in result["recent"]]
        self.assertIn("set_location", said)
        self.assertIn("turn_off", said)
        self.assertIn("Back to your real location", said)

    def test_until_turned_off(self):
        result = self.call("set_location", latitude=1, longitude=1, until_turned_off=True)
        self.assertTrue(result["until_turned_off"])
        self.assertNotIn("minutes_left", result)
        self.assertEqual(self.call("turn_off")["phase"], "off")

    def test_day_of_stops_runs_by_itself(self):
        result = self.call("plan_day", stops=[
            {"latitude": 1, "longitude": 1, "label": "Home", "hours": 3 / 3600},
            {"latitude": 2, "longitude": 2, "label": "Library", "until_turned_off": True}])
        self.assertEqual((result["phase"], len(result["schedule"])), ("on", 2))
        for _ in range(60):
            if (self.root / "pin").read_text() == "2.0 2.0":
                break
            time.sleep(0.2)
        self.assertEqual((self.root / "pin").read_text(), "2.0 2.0")

    def test_only_the_last_stop_can_be_open_ended(self):
        self.assertIn("only the last", self.call("plan_day", stops=[
            {"latitude": 1, "longitude": 1, "until_turned_off": True}, {"latitude": 2, "longitude": 2, "hours": 1}]))
        self.assertEqual(self.call("status")["phase"], "off")

    def test_bad_wander(self):
        self.assertIn("wander_meters", self.call("set_location", latitude=1, longitude=1, hours=1, wander_meters=-5))

    def test_bad_hours(self):
        self.assertIn("hours", self.set(hours=0))


class FixedAddressTests(unittest.TestCase):
    extra_env = {"LOCATION_BENCH_ADDRESS": "192.0.2.7", "LOCATION_BENCH_UDID": "FAKE-PHONE"}
    setUp, stop_server, call = MCPTests.setUp, MCPTests.stop_server, MCPTests.call

    def test_client_cannot_choose_the_target(self):
        result = self.call("set_location", latitude=1, longitude=1, hours=1, route="usb", address="198.51.100.9")
        self.assertEqual(result["phase"], "on")
        self.assertEqual(self.call("turn_off")["phase"], "off")
        calls = (self.root / "calls").read_text().splitlines()
        self.assertTrue(calls)
        for line in calls:
            self.assertIn("--remotepairing-host 192.0.2.7", line)


class DriveEndToEndTests(unittest.TestCase):
    """A real drive through the real runner, against a local stand-in for the routing service."""
    stop_server, call = MCPTests.stop_server, MCPTests.call

    def setUp(self):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        self.asked, self.release = threading.Event(), threading.Event()
        test = self

        class Router(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                test.asked.set()
                test.release.wait(20)
                body = json.dumps({"routes": [{"distance": 111, "geometry": {"coordinates": [[20, 10], [20, 10.001]]},
                                               "legs": [{"annotation": {"speed": [15]}}]}]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        web = ThreadingHTTPServer(("127.0.0.1", 0), Router)
        threading.Thread(target=web.serve_forever, daemon=True).start()
        self.addCleanup(web.server_close)
        self.addCleanup(web.shutdown)
        self.extra_env = {"LOCATION_BENCH_ROUTER": f"http://127.0.0.1:{web.server_port}"}
        real = dict(os.environ)
        os.environ.update(self.extra_env)
        original = subprocess.Popen

        def patched(cmd, **kw):
            if "env" in kw:
                kw["env"] = {**kw["env"], **self.extra_env}
            return original(cmd, **kw)

        subprocess.Popen = patched
        try:
            MCPTests.setUp(self)
        finally:
            subprocess.Popen = original
            os.environ.clear()
            os.environ.update(real)

    def test_drive_moves_the_pin_to_the_destination(self):
        self.release.set()
        result = self.call("drive", from_latitude=10, from_longitude=20, to_latitude=10.001, to_longitude=20, hours=1)
        self.assertEqual(result["phase"], "on")
        seen = set()
        for _ in range(300):
            pin = (self.root / "pin").read_text()
            if pin:
                seen.add(pin)
            if pin.startswith("10.001 "):
                break
            time.sleep(0.2)
        self.assertTrue(pin.startswith("10.001 "), pin)
        self.assertGreater(len(seen), 5)

    def test_turn_off_while_route_loads_cancels_the_drive(self):
        import threading
        state_dir = self.root / "state"

        def turn_off_meanwhile():
            self.asked.wait(10)
            state_dir.mkdir(exist_ok=True)
            (state_dir / "off_at").write_text(str(time.time()))
            self.release.set()

        threading.Thread(target=turn_off_meanwhile).start()
        result = self.call("drive", from_latitude=10, from_longitude=20, to_latitude=10.001, to_longitude=20, hours=1)
        self.assertIn("not started", result)
        self.assertFalse((self.root / "pin").exists())


class AlertTests(unittest.TestCase):
    stop_server, call = MCPTests.stop_server, MCPTests.call

    def setUp(self):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        self.titles = titles = []

        class Push(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                titles.append(self.headers["Title"])
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

        web = ThreadingHTTPServer(("127.0.0.1", 0), Push)
        threading.Thread(target=web.serve_forever, daemon=True).start()
        self.addCleanup(web.server_close)
        self.addCleanup(web.shutdown)
        f = tempfile.NamedTemporaryFile("w", delete=False)
        f.write(f"http://127.0.0.1:{web.server_port}/t")
        f.close()
        self.addCleanup(os.unlink, f.name)
        self.extra_env = {"LOCATION_BENCH_NTFY_FILE": f.name, "no_proxy": "*"}
        MCPTests.setUp(self)

    def test_on_change_and_back(self):
        self.call("set_location", latitude=1, longitude=1, hours=1)
        self.call("set_location", latitude=2, longitude=2, hours=2)
        self.call("turn_off")
        self.assertEqual(self.titles, ["Fake location on: a pinned spot", "Location changed: a pinned spot",
                                       "Back to your real location"])


class VerifyTests(unittest.TestCase):
    def setUp(self):
        import location_mcp as m
        from unittest import mock
        self.m = m
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = mock.patch.object(m, "STATE_DIR", Path(tmp.name)); p.start(); self.addCleanup(p.stop)
        p = mock.patch.object(m, "notify"); self.sent = p.start(); self.addCleanup(p.stop)
        self.plan = {"latitude": 10.0, "longitude": 20.0, "until": 9e12}
        self.v = m.Verifier()
        self.v.reset("k", 0)

    def titles(self):
        return [c.args[0] for c in self.sent.call_args_list]

    def test_parsing(self):
        p = self.m.parse_sample
        self.assertEqual(p("x [Transport] - Sending sample: 10:11:12.3, 5.0, 10.123456, -20.654321, movement - L"), (10.123456, -20.654321))
        self.assertEqual(p("x Significant movement location sample received - 10:11:12.3, 65.0, -33.5555, 151.2222 - L"), (-33.5555, 151.2222))
        self.assertIsNone(p("Sample Points [2]: 10:11:12.3, 5.0, 10.123456, -20.654321"))
        self.assertIsNone(p("nothing here"))

    def test_right_place_is_quiet(self):
        for t in (200, 400, 4000):
            self.v.sample(self.plan, (10.001, 20.001), t)
        self.assertEqual(self.titles(), [])

    def test_one_odd_reading_is_not_an_alert(self):
        self.v.sample(self.plan, (11, 21), 200)
        self.v.sample(self.plan, (10, 20), 230)
        self.v.tick(1000)
        self.assertEqual(self.titles(), [])

    def test_wrong_place_alerts_once_then_back(self):
        self.v.sample(self.plan, (11, 21), 200)
        for t in (260, 300, 400, 900):
            self.v.tick(t)
        self.assertEqual(self.titles(), ["Your location looks WRONG"])
        self.v.sample(self.plan, (10, 20), 1000)
        self.assertEqual(self.titles(), ["Your location looks WRONG", "Back on track"])

    def test_grace_after_a_change(self):
        self.v.sample(self.plan, (11, 21), 60)
        self.v.tick(1000)
        self.assertEqual(self.titles(), [])

    def test_on_the_route_while_driving(self):
        (self.m.STATE_DIR / "route.gpx").write_text('<trkpt lat="10.5" lon="20.5"><trkpt lat="10.6" lon="20.6">')
        plan = {**self.plan, "stops": [{"arrive_at": 0, "until": 500, "latitude": 10, "longitude": 20},
                {"miles": 5, "leave_at": 500, "arrive_at": 1500, "until": 9e12, "latitude": 10.6, "longitude": 20.6}]}
        self.v.sample(plan, (10.5, 20.5), 1000)
        self.v.tick(1200)
        self.assertEqual(self.titles(), [])
        self.v.sample(plan, (10.5, 20.5), 5000)
        self.v.tick(5200)
        self.assertEqual(self.titles(), ["Your location looks WRONG"])

    def test_each_stop_has_its_own_wander(self):
        plan = {**self.plan, "wander_meters": 0, "stops": [
            {"arrive_at": 0, "until": 5000, "latitude": 10, "longitude": 20, "wander_meters": 1500},
            {"arrive_at": 5000, "until": 9e12, "latitude": 12, "longitude": 22, "wander_meters": 0}]}
        self.v.sample(plan, (10.011, 20), 1000)
        self.v.tick(1200)
        self.assertEqual(self.titles(), [])
        self.v.sample(plan, (12.011, 22), 8000)
        self.v.tick(8200)
        self.assertEqual(self.titles(), ["Your location looks WRONG"])

    def test_previous_stop_is_fine_just_after_a_switch(self):
        plan = {**self.plan, "stops": [{"arrive_at": 0, "until": 5000, "latitude": 10, "longitude": 20},
                {"arrive_at": 5000, "until": 9e12, "latitude": 12, "longitude": 22}]}
        self.v.sample(plan, (10, 20), 5060)
        self.v.tick(5300)
        self.assertEqual(self.titles(), [])

    def test_blind_for_half_an_hour(self):
        self.v.reachable(False, 1000)
        self.v.tick(2000)
        self.assertEqual(self.titles(), [])
        self.v.reachable(False, 2500)
        self.v.tick(2900)
        self.v.tick(5000)
        self.assertEqual(self.titles(), ["Can't verify your location"])


class SpeedTests(unittest.TestCase):
    def test_road_classes(self):
        import location_mcp as m
        for router_kmh, mph in ((25, 20), (55, 45), (90, 75)):
            self.assertAlmostEqual(m.road_speed(router_kmh / 3.6) / 0.44704, mph, delta=1)


class EventTests(unittest.TestCase):
    def test_each_leg_is_announced_once_when_due(self):
        import location_mcp as m
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(m, "STATE_DIR", Path(tmp)), \
                mock.patch.object(m, "worker_alive", lambda: True), mock.patch.object(m, "notify") as sent:
            now = time.time()
            m.write_state({"phase": "on"})
            m.write_plan({"id": "a", "until": now + 99999, "stops": [
                {"label": "Home", "arrive_at": now - 500, "until": now - 400},
                {"label": "Expo", "miles": 5.0, "leave_at": now - 400, "arrive_at": now - 100, "until": now + 100},
                {"label": "Home", "miles": 5.0, "leave_at": now + 100, "arrive_at": now + 400, "until": now + 99999}]})
            m.send_due_events()
            m.send_due_events()
            self.assertEqual([c.args[0] for c in sent.call_args_list], ["Driving to Expo", "Arrived at Expo"])


class DriveMathTests(unittest.TestCase):
    def test_speeds_stops_and_arrival(self):
        import random
        import location_mcp as m
        coords = [(10.0, 20.0), (10.02, 20.0), (10.02, 20.02)]  # ~2.2 km north, right turn, ~2.2 km east
        lights = [(10.005 + i * 0.004, 20.0) for i in range(4)]
        class EveryLightRed(random.Random):
            def random(self):
                return 0.3
        points, stops = m.drive_points(coords, [15, 15], lights, EveryLightRed())
        self.assertGreater(stops, 0)
        times = [p[0] for p in points]
        self.assertEqual(times, sorted(times))
        speeds = [m.distance_m(a[1:], b[1:]) / (b[0] - a[0]) for a, b in zip(points, points[1:]) if b[0] - a[0] > .6]
        self.assertLess(max(speeds), 19)
        self.assertLess(m.distance_m(points[-1][1:], coords[-1]), 1)
        self.assertGreater(sum(b[0] - a[0] for a, b in zip(points, points[1:]) if b[0] - a[0] > 5), 7)
        corner = [m.distance_m(a[1:], b[1:]) / (b[0] - a[0]) for a, b in zip(points, points[1:])
                  if m.distance_m(a[1:], coords[1]) < 12 and b[0] - a[0] > .6]
        self.assertLess(min(corner), 10)


class OrphanTests(unittest.TestCase):
    def test_kills_leftover_set_and_play_helpers(self):
        import location_mcp
        for action in ("set", "play"):
            proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", f"simulate-location {action}"])
            try:
                time.sleep(0.3)
                location_mcp.kill_orphan({"helper_pid": proc.pid})
                self.assertEqual(proc.wait(5), -9)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()


class WebTests(unittest.TestCase):
    def test_secret_path_and_tools(self):
        import secrets
        import socket
        import urllib.error
        import urllib.request
        with tempfile.TemporaryDirectory() as tmp:
            token = secrets.token_urlsafe(32)
            Path(tmp, "token").write_text(token)
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                port = s.getsockname()[1]
            server = subprocess.Popen(
                [sys.executable, str(Path(__file__).with_name("location_mcp.py")), "--http", str(port), tmp + "/token"],
                env={**os.environ, "LOCATION_BENCH_STATE": tmp + "/state", "LOCATION_BENCH_HELPER": "/usr/bin/false"})

            def post(path, method, params=None):
                body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}).encode()
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                try:
                    with opener.open(f"http://127.0.0.1:{port}{path}", body, timeout=5) as r:
                        return r.status, json.load(r)
                except urllib.error.HTTPError as e:
                    e.close()
                    return e.code, None

            try:
                for _ in range(50):
                    try:
                        self.assertEqual(post("/wrong/mcp", "tools/list")[0], 404)
                        break
                    except urllib.error.URLError:
                        time.sleep(0.1)
                code, reply = post(f"/{token}/mcp", "tools/list")
                self.assertEqual({t["name"] for t in reply["result"]["tools"]},
                                 {"set_location", "drive", "plan_day", "history", "verify_location", "turn_off", "status", "check_connection",
                                  "save_place", "list_places", "delete_place"})
                _, reply = post(f"/{token}/mcp", "tools/call", {"name": "set_location", "arguments":
                                {"latitude": 1, "longitude": 1, "hours": 1, "route": "remote", "address": "x"}})
                self.assertIn("only the wifi route", reply["result"]["content"][0]["text"])
            finally:
                server.terminate()
                server.wait(5)


if __name__ == "__main__":
    unittest.main()
