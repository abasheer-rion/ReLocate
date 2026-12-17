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
elif "play" in a:
    open(root + "/pin", "w").write(open(a[-1]).read())
    signal.signal(signal.SIGINT, lambda *_: sys.exit(0))
    print("waiting for 2.000s")
    while True:
        signal.pause()
elif "set" in a:
    open(root + "/pin", "w").write(" ".join(a[-2:]))
    signal.signal(signal.SIGINT, lambda *_: sys.exit(0))
    print("Press Ctrl+C to send a SIGINT")  # unflushed, like the real helper
    while True:
        signal.pause()
elif "clear" in a:
    if os.path.exists(root + "/pin"):
        os.unlink(root + "/pin")
'''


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

    def call(self, name, **args):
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
        self.assertTrue((self.root / "pin").exists())
        self.assertIn("already", self.set())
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
                  re.findall(r'lat="([^"]+)" lon="([^"]+)"', (self.root / "pin").read_text())]
        self.assertGreater(len(set(points)), 20)
        self.assertLess(max(meters(a, b, lat0, lon0) for a, b in points), 102)
        self.assertLess(max(meters(*p, *q) for p, q in zip(points, points[1:])), 14)
        self.assertEqual(self.call("turn_off")["phase"], "off")
        self.assertFalse((self.root / "pin").exists())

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
                                 {"set_location", "turn_off", "status", "check_connection"})
                _, reply = post(f"/{token}/mcp", "tools/call", {"name": "set_location", "arguments":
                                {"latitude": 1, "longitude": 1, "hours": 1, "route": "remote", "address": "x"}})
                self.assertIn("only the wifi route", reply["result"]["content"][0]["text"])
            finally:
                server.terminate()
                server.wait(5)


if __name__ == "__main__":
    unittest.main()
