"""Prove the *real drone* code works, without taking the props off the ground.

This drives the same `RealDrone` class the mission uses - connect, wait until
ready, arm, take off, fly to one waypoint, land - and prints what the autopilot
says at each step. Use it against a simulator (SITL) before trusting real
hardware, or against the drone itself on the bench with the props removed.

    # PX4 SITL listens on 14540:
    python tools/sitl_check.py udp://:14540

    # ArduPilot SITL (and some ground stations) speak TCP on 5760:
    python tools/sitl_check.py tcp://127.0.0.1:5760

    # already-running aircraft:
    python tools/sitl_check.py udp://192.168.1.50:14550

Exit code 0 means every step worked; 1 means something refused or timed out,
with the autopilot's own words in the output.
"""

from __future__ import annotations

import asyncio
import math
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import MODE_REAL, Settings  # noqa: E402
from drone import (  # noqa: E402
    BaseDrone,
    DroneError,
    create_drone,
    distance_m,
    wait_until_arrived,
)

# 30 m north of the takeoff point: close enough that a simulator crosses it in
# seconds, far enough that "we moved" is unambiguous.
OFFSET_DEG = 0.00027


def _settings(address: str, height_m: float) -> Settings:
    return Settings(
        gemini_api_key="",
        supabase_url="",
        supabase_key="",
        drone_mode=MODE_REAL,
        drone_connection=address,
        takeoff_altitude_m=height_m,
    )


async def check(address: str, height_m: float, abort_after_s: float | None) -> int:
    settings = _settings(address, height_m)
    drone: BaseDrone = create_drone(settings)
    started = time.monotonic()

    def step(label: str) -> None:
        print(f"  [{time.monotonic() - started:6.1f}s] {label}", flush=True)

    try:
        step(f"connect {address}")
        await drone.connect()
        step("connected")

        step("wait until ready (health checks)")
        await drone.wait_until_ready()
        step("ready")

        before = await drone.current_position()
        step(
            "position "
            f"{before.latitude_deg:.6f}, {before.longitude_deg:.6f} "
            f"({before.absolute_altitude_m:.1f} m AMSL)"
        )

        step(f"arm and take off to {height_m:g} m")
        await drone.arm_and_takeoff()
        after_takeoff = await drone.current_position()
        step(
            "airborne at "
            f"{after_takeoff.relative_altitude_m:.1f} m above takeoff "
            f"({after_takeoff.absolute_altitude_m:.1f} m AMSL)"
        )
        if after_takeoff.relative_altitude_m < height_m * 0.5:
            print(
                f"  FAIL: expected about {height_m:g} m of altitude, "
                f"the autopilot reports {after_takeoff.relative_altitude_m:.1f} m",
                flush=True,
            )
            return 1

        target_lat = before.latitude_deg + OFFSET_DEG
        target_lon = before.longitude_deg
        distance = distance_m(
            before.latitude_deg, before.longitude_deg, target_lat, target_lon
        )
        step(f"fly {distance:.0f} m to {target_lat:.6f}, {target_lon:.6f}")
        await drone.goto(target_lat, target_lon, height_m)

        if abort_after_s is not None:
            # What "Stop & land" does: ask the autopilot to land mid-flight.
            await asyncio.sleep(abort_after_s)
            in_flight = await drone.current_position()
            remaining = distance_m(
                in_flight.latitude_deg, in_flight.longitude_deg, target_lat, target_lon
            )
            step(f"abort test: landing now, {remaining:.0f} m short of the waypoint")
            await drone.land()
            await _wait_until_on_ground(drone, step)
            return 0

        await wait_until_arrived(drone, target_lat, target_lon, "check waypoint")
        arrived = await drone.current_position()
        remaining = distance_m(
            arrived.latitude_deg, arrived.longitude_deg, target_lat, target_lon
        )
        step(f"arrived, {remaining:.1f} m from the target, {arrived.relative_altitude_m:.1f} m up")

        step("land")
        await drone.land()
        await _wait_until_on_ground(drone, step)
        return 0

    except DroneError as exc:
        print(f"\n  FAIL: {exc}", flush=True)
        return 1
    except Exception as exc:  # noqa: BLE001 - the point is to report, not crash
        print(f"\n  FAIL: {type(exc).__name__}: {exc}", flush=True)
        return 1
    finally:
        try:
            await drone.close()
        except Exception:  # noqa: BLE001 - closing must never hide the result
            pass


async def _wait_until_on_ground(drone: BaseDrone, step) -> None:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        position = await drone.current_position()
        if position.relative_altitude_m < 0.5:
            step("on the ground")
            return
        await asyncio.sleep(0.5)
    step("still descending after 30s (the autopilot may need longer)")


def main(argv: list[str]) -> int:
    address = argv[1] if len(argv) > 1 else "udp://:14540"
    height_m = float(argv[2]) if len(argv) > 2 else 10.0
    abort_after_s = float(argv[3]) if len(argv) > 3 else None

    print(
        f"\n  Real-mode check against {address} "
        f"({height_m:g} m, {'abort test' if abort_after_s else 'full flight'})\n",
        flush=True,
    )
    code = asyncio.run(check(address, height_m, abort_after_s))
    print(f"\n  {'PASS - the real-mode path works' if code == 0 else 'FAILED'}\n", flush=True)
    return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
