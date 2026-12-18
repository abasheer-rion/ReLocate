"""Runs `pymobiledevice3 ... simulate-location play` so the open session follows its GPX file.

pymobiledevice3's own `play` reads the file once. Here, replacing the file switches the phone to the
new track over the same connection, so a location can change (or start driving) without reconnecting.
Must run under the Python that has pymobiledevice3 installed.
"""
import asyncio
import os
import sys
import time
from datetime import datetime, timezone

from pymobiledevice3.services.dvt.instruments.location_simulation_base import (
    LocationSimulationBase,
    iter_gpx_track_points,
)


RESUME = os.environ.get("LOCATION_BENCH_RESUME") == "1"
# Send the current spot again this often. A real phone keeps reporting, and iOS may drop a simulated spot while
# an old connection is still being torn down, so a spot sent once can quietly vanish. 0 = off.
REASSERT = float(os.environ.get("LOCATION_BENCH_REASSERT", "45"))


def version(filename):
    st = os.stat(filename)
    return f"{st.st_ino}:{st.st_mtime_ns}"


def acknowledge(filename, playing):
    path = os.path.join(os.path.dirname(os.path.abspath(filename)), "ack")
    with open(path + ".tmp", "w") as f:
        f.write(playing)
    os.replace(path + ".tmp", path)


async def follow(self, filename, *args, **kwargs):
    first = True
    sent = {"at": 0.0, "where": None}

    async def put(point):
        await self.set(point.latitude, point.longitude)
        sent["at"], sent["where"] = time.monotonic(), point

    async def keep_alive():
        if REASSERT and sent["where"] and time.monotonic() - sent["at"] >= REASSERT:
            await put(sent["where"])

    while True:
        playing = version(filename)
        offset, acked = None, False
        points = list(iter_gpx_track_points(filename))
        if first and RESUME:
            # Reconnecting after a drop: the plan kept its clock. Skip to where it is now instead of replaying it.
            now = datetime.now(timezone.utc)
            due = sum(1 for p in points if p.time <= now)
            points = points[max(due - 1, 0):]
        for point in points:
            if offset is None:
                # Connecting took time: the first track starts now, rather than racing to catch up.
                late = datetime.now(timezone.utc) - point.time
                offset = max(late, late * 0) if first and not RESUME else late * 0
            # Absolute timestamps: sleeping to each one doesn't accumulate drift.
            while version(filename) == playing:
                wait = (point.time + offset - datetime.now(timezone.utc)).total_seconds()
                if wait <= 0:
                    break
                await asyncio.sleep(min(wait, 0.5))
                await keep_alive()
            if version(filename) != playing:
                break
            await put(point)
            if not acked:
                acknowledge(filename, playing)
                acked = True
            if first:
                print("waiting for commands", flush=True)
                first = False
        while version(filename) == playing:
            await asyncio.sleep(0.5)
            await keep_alive()


if __name__ == "__main__":
    LocationSimulationBase.play_gpx_file = follow
    from pymobiledevice3.__main__ import main

    sys.argv[0] = "pymobiledevice3"
    sys.exit(main())
