import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


CONTROL = Path(__file__).with_name("location_session.py")
FAKE_HELPER = '''#!/usr/bin/env python3
import os
import signal
import sys

if sys.argv[1:3] == ["remote", "rsd-info"]:
    if os.environ.get("FAKE_PROBE_FAIL"):
        sys.exit(1)
    print('{"Services":{}}')
elif "set" in sys.argv:
    print("Press Ctrl+C to send a SIGINT")  # unflushed, like pymobiledevice3
    signal.signal(signal.SIGINT, lambda *_: sys.exit(0))
    signal.pause()
elif "clear" in sys.argv:
    address = sys.argv[sys.argv.index("--remotepairing-host") + 1]
    sys.exit(0 if address == os.environ.get("FAKE_CLEAR_ADDRESS", address) else 1)
else:
    sys.exit(2)
'''


@unittest.skipUnless(sys.platform == "linux", "server controls use /proc")
class SessionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.helper = self.root / "fake-helper"
        self.helper.write_text(FAKE_HELPER)
        self.helper.chmod(0o700)

    def run_control(self, *args):
        completed = subprocess.run(
            [sys.executable, str(CONTROL), "--state-dir", str(self.root / "state"),
             "--helper", str(self.helper), *args],
            text=True, capture_output=True, timeout=12, env=os.environ.copy(),
        )
        payload = json.loads(completed.stdout or completed.stderr)
        return completed.returncode, payload

    def test_check_start_restore_cycle(self):
        code, checked = self.run_control("check", "--endpoint", "127.0.0.1:49152")
        self.assertEqual((code, checked["developer_connection"]), (0, "verified"))

        code, started = self.run_control("start", "--endpoint", "127.0.0.1:49152",
                                         "39.9042", "116.4074")
        self.assertEqual(code, 0)
        self.assertEqual(started["phase"], "device_command_returned")
        self.assertTrue(started["needs_restore"])
        self.assertTrue(started["set_process_running"])

        code, second = self.run_control("start", "--endpoint", "127.0.0.1:49152", "1", "1")
        self.assertEqual(code, 1)
        self.assertIn("restore", second["error"])

        code, restored = self.run_control("restore")
        self.assertEqual(code, 0)
        self.assertEqual(restored["phase"], "restore_command_finished")
        self.assertFalse(restored["needs_restore"])
        self.assertFalse(restored["set_process_running"])

    def test_restore_endpoint_overrides_saved_one(self):
        code, _ = self.run_control("start", "--endpoint", "127.0.0.1:49152", "1", "1")
        self.assertEqual(code, 0)
        os.environ["FAKE_CLEAR_ADDRESS"] = "127.0.0.2:50000"
        self.addCleanup(os.environ.pop, "FAKE_CLEAR_ADDRESS", None)
        code, failed = self.run_control("restore")
        self.assertEqual((code, failed["phase"]), (1, "restore_failed"))
        code, restored = self.run_control("restore", "--endpoint", "127.0.0.2:50000")
        self.assertEqual((code, restored["phase"]), (0, "restore_command_finished"))

    def test_rejects_invalid_coordinates_before_device_command(self):
        completed = subprocess.run(
            [sys.executable, str(CONTROL), "--state-dir", str(self.root / "state"),
             "--helper", str(self.helper), "start", "--endpoint", "127.0.0.1:49152",
             "nan", "0"], text=True, capture_output=True, timeout=12,
        )
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("coordinate", completed.stderr)
        self.assertFalse((self.root / "state" / "state.json").exists())

    def test_failed_connection_prevents_location_command(self):
        previous = os.environ.get("FAKE_PROBE_FAIL")
        os.environ["FAKE_PROBE_FAIL"] = "1"
        try:
            code, response = self.run_control("start", "--endpoint", "127.0.0.1:49152",
                                              "39.9042", "116.4074")
        finally:
            if previous is None:
                os.environ.pop("FAKE_PROBE_FAIL", None)
            else:
                os.environ["FAKE_PROBE_FAIL"] = previous
        self.assertEqual(code, 1)
        self.assertIn("no location command sent", response["error"])
        self.assertFalse((self.root / "state" / "state.json").exists())


if __name__ == "__main__":
    unittest.main()
