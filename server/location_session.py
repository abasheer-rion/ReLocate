#!/usr/bin/env python3
"""Local Linux server controls for one iPhone developer location session.

The CLI never claims that Find My changed: a contact must verify that separately.
"""

import argparse
import fcntl
import ipaddress
import json
import math
import os
import signal
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path


READY_MARKER = "Press Ctrl+C to send a SIGINT"
DEFAULT_STATE_DIR = Path.home() / ".local/state/location-bench"


def endpoint(value):
    host, separator, port = value.partition(":")
    try:
        ipaddress.ip_address(host)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("use a numeric IPv4 address") from exc
    if separator and (not port.isdecimal() or not 1 <= int(port) <= 65535):
        raise argparse.ArgumentTypeError("invalid port")
    return value


def coordinate(value, low, high):
    try:
        number = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("invalid coordinate") from exc
    if not math.isfinite(number) or not low <= number <= high:
        raise argparse.ArgumentTypeError("coordinate out of range")
    return number


def prepare(directory):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    return directory


@contextmanager
def locked(directory):
    prepare(directory)
    fd = os.open(directory / "control.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def read_state(directory):
    try:
        return json.loads((directory / "state.json").read_text())
    except FileNotFoundError:
        return {"phase": "idle", "needs_restore": False}


def write_state(directory, state):
    prepare(directory)
    path = directory / "state.json"
    temporary = directory / f"state.{os.getpid()}.tmp"
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "w") as file:
            json.dump(state, file, separators=(",", ":"))
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def process_start(pid):
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return None if fields[0] in ("Z", "X") else int(fields[19])
    except (FileNotFoundError, IndexError, ValueError):
        return None


def process_alive(state):
    pid = state.get("pid")
    return bool(pid and process_start(pid) == state.get("process_start"))


def command(helper, action, address, coordinates=()):
    return [str(helper), "developer", "dvt", "simulate-location", action,
            "--remotepairing-host", address, *coordinates]


def probe(helper, address):
    result = subprocess.run(
        [str(helper), "remote", "rsd-info", "--remotepairing-host", address],
        capture_output=True, text=True, timeout=25, check=False,
    )
    return result.returncode == 0 and '"Services"' in result.stdout


def check(args):
    with locked(args.state_dir):
        state = read_state(args.state_dir)
        if state["needs_restore"]:
            raise RuntimeError("restore the previous session before checking")
        verified = probe(args.helper, args.endpoint)
        return {"developer_connection": "verified" if verified else "unavailable"}


def start(args):
    with locked(args.state_dir):
        old = read_state(args.state_dir)
        if old["needs_restore"]:
            raise RuntimeError("restore the previous session before starting another")
        if not probe(args.helper, args.endpoint):
            raise RuntimeError("developer connection unavailable; no location command sent")
        session_id = uuid.uuid4().hex
        log_path = args.state_dir / f"{session_id}.log"
        fd = os.open(log_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        # Saved before launch: the child outlives this process and may set a pin.
        state = {
            "phase": "starting", "needs_restore": True, "endpoint": args.endpoint,
            "session_id": session_id, "log": log_path.name,
        }
        write_state(args.state_dir, state)
        with os.fdopen(fd, "w") as log:
            process = subprocess.Popen(
                command(args.helper, "set", args.endpoint,
                        ("--", str(args.latitude), str(args.longitude))),
                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                start_new_session=True,
                # The helper print()s its ready message; a log file would block-buffer it.
                env={**os.environ, "PYTHONUNBUFFERED": "1"},
            )
        state.update({"pid": process.pid, "process_start": process_start(process.pid)})
        try:
            write_state(args.state_dir, state)
        except OSError:
            process.send_signal(signal.SIGINT)
            raise
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            if READY_MARKER in log_path.read_text(errors="replace"):
                state["phase"] = "device_command_returned"
                write_state(args.state_dir, state)
                return public_status(state)
            if process.poll() is not None:
                state["phase"] = "set_process_ended"
                write_state(args.state_dir, state)
                return public_status(state)
            time.sleep(0.2)
        process.send_signal(signal.SIGINT)
        state["phase"] = "device_response_timeout"
        write_state(args.state_dir, state)
        return public_status(state)


def restore(args):
    with locked(args.state_dir):
        state = read_state(args.state_dir)
        address = args.endpoint or state.get("endpoint")
        if not address:
            raise RuntimeError("no saved endpoint; pass --endpoint to run clear")
        if process_alive(state):
            try:
                os.kill(state["pid"], signal.SIGINT)
            except ProcessLookupError:
                pass
            deadline = time.monotonic() + 10
            while process_alive(state) and time.monotonic() < deadline:
                time.sleep(0.2)
            if process_alive(state):
                state["phase"] = "set_process_still_running"
                write_state(args.state_dir, state)
                return public_status(state)
        try:
            result = subprocess.run(command(args.helper, "clear", address),
                                    capture_output=True, text=True, timeout=25, check=False)
            success = result.returncode == 0
        except subprocess.TimeoutExpired:
            success = False
        state.update({"phase": "restore_command_finished" if success else "restore_failed",
                      "needs_restore": not success, "pid": None, "process_start": None})
        write_state(args.state_dir, state)
        return public_status(state)


def public_status(state):
    phase = state["phase"]
    if phase == "device_command_returned" and not process_alive(state):
        phase = "set_process_ended"
    return {"phase": phase, "needs_restore": state["needs_restore"],
            "set_process_running": process_alive(state)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR)
    parser.add_argument("--helper", type=Path,
                        default=Path(sys.executable).with_name("pymobiledevice3"))
    sub = parser.add_subparsers(dest="action", required=True)
    check_parser = sub.add_parser("check")
    check_parser.add_argument("--endpoint", required=True, type=endpoint)
    start_parser = sub.add_parser("start")
    start_parser.add_argument("--endpoint", required=True, type=endpoint)
    start_parser.add_argument("latitude", type=lambda v: coordinate(v, -90, 90))
    start_parser.add_argument("longitude", type=lambda v: coordinate(v, -180, 180))
    sub.add_parser("status")
    restore_parser = sub.add_parser("restore")
    restore_parser.add_argument("--endpoint", type=endpoint)
    args = parser.parse_args()
    try:
        if args.action == "check":
            result = check(args)
        elif args.action == "start":
            result = start(args)
        elif args.action == "restore":
            result = restore(args)
        else:
            result = public_status(read_state(args.state_dir))
        print(json.dumps(result, separators=(",", ":")))
        failed = result.get("phase") in ("restore_failed", "set_process_still_running",
                                         "device_response_timeout", "set_process_ended")
        return 1 if failed or result.get("developer_connection") == "unavailable" else 0
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
