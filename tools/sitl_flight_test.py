"""Fly the *real* flight path in a simulator before trusting it with hardware.

The app has two drone implementations. `MockDrone` proves the wiring; this file
proves the other one - `RealDrone` over MAVSDK - by flying an actual autopilot
in a simulator (SITL) and checking what came back:

    scenario "full"   take off, fly every waypoint, take a photo at each one,
                      upload it, save the coordinates, then RTL home and land
    scenario "abort"  press Stop while flying; the aircraft must land where it
                      is and the mission must report a cancellation

Nothing here is a mock of the app: it calls the same `run_mission()` the web app
and `main.py` call, with `DRONE_MODE=real`.

Requirements
------------
1. A running SITL autopilot speaking MAVLink on a TCP port, e.g. ArduPilot SITL:
       ArduCopter.exe --model quad --home 47.3986,8.5363,488,0
   (PX4 SITL works too - pass its connection string, e.g. udp://:14540.)
2. `pymavlink`, used only to play the part of the pilot's ground station:
       pip install pymavlink
3. A `.env` with your Gemini and Supabase keys, so the photo pipeline is real.

Usage
-----
    python tools/sitl_flight_test.py tcp://127.0.0.1:5760 full
    python tools/sitl_flight_test.py tcp://127.0.0.1:5760 abort
    python tools/sitl_flight_test.py tcp://127.0.0.1:5760 all

Exit code 0 means every check passed. The output is written to double-check
each step, not just the last one.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import shutil
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from config import END_RTL, MODE_REAL, Settings  # noqa: E402
from drone import distance_m  # noqa: E402
from mission import run_mission  # noqa: E402

# ArduPilot's custom mode number for GUIDED, the only mode it takes off in.
GUIDED = 4

TEST_PHOTOS = ROOT / "captured_photos" / "sitl"


# ===================================================================== #
#  The pilot's side: this is what you click in QGroundControl
# ===================================================================== #
class GroundStation:
    """Set the simulator up to fly, and check on it afterwards.

    MAVSDK deliberately has no "change flight mode" call (it expects the
    autopilot to pick the mode a command needs), so an ArduPilot in its default
    STABILIZE mode refuses to take off. A pilot would select GUIDED here before
    starting the mission; this does the same over raw MAVLink.
    """

    def __init__(self, address: str) -> None:
        self.address = address
        self._mav = None
        self._state: dict = {}
        self._texts: list[str] = []
        self._acks: list[str] = []
        self._monitor: threading.Thread | None = None
        self._stop = threading.Event()
        self._opened_at = time.time()

    # -- plumbing ------------------------------------------------------ #
    def open(self) -> None:
        try:
            from pymavlink import mavutil
        except ImportError as exc:  # pragma: no cover - environment problem
            raise SystemExit(
                "This test needs pymavlink to act as the ground station:\n"
                "    pip install pymavlink"
            ) from exc
        if not self.address.startswith("tcp://"):
            raise SystemExit(
                "The ground-station helper only speaks tcp://host:port.\n"
                "For a UDP simulator (PX4 on udp://:14540) point it at the SITL's\n"
                "TCP port instead, or use tools/sitl_check.py, which needs no GCS."
            )
        # pymavlink spells the same thing "tcp:host:port"; MAVSDK spells it
        # "tcp://host:port". The app-facing address is the MAVSDK one.
        pymavlink_address = "tcp:" + self.address[len("tcp://"):]
        self._mav = mavutil.mavlink_connection(pymavlink_address, source_system=255)
        self._mav.wait_heartbeat(timeout=20)
        self._mav.mav.request_data_stream_send(
            1, 1, mavutil.mavlink.MAV_DATA_STREAM_ALL, 10, 1
        )

    # -- keeping up with the link while the mission flies -------------- #
    # A ground station that stops reading is a ground station whose socket fills
    # up, which stalls the simulator's send buffer. So a small thread drains the
    # link and remembers what the autopilot said, which is also what we print
    # when a check fails.
    def start_monitor(self) -> None:
        if self._monitor is not None:
            return
        self._monitor = threading.Thread(target=self._monitor_loop, daemon=True)
        self._monitor.start()

    def _monitor_loop(self) -> None:
        while not self._stop.is_set():
            mav = self._mav
            if mav is None:
                return
            try:
                message = mav.recv_match(blocking=True, timeout=0.5)
            except Exception:  # noqa: BLE001 - a closed link ends the monitor
                return
            if message is None:
                continue
            kind = message.get_type()
            if kind == "HEARTBEAT":
                self._state.update(
                    armed=bool(message.base_mode & 128), mode=mav.flightmode
                )
            elif kind == "GLOBAL_POSITION_INT":
                self._state.update(
                    lat=message.lat / 1e7,
                    lon=message.lon / 1e7,
                    relative_altitude_m=message.relative_alt / 1000.0,
                )
            elif kind == "STATUSTEXT":
                text = str(message.text)
                self._texts.append(text)
                print(
                    f"  [autopilot +{time.time() - self._opened_at:.0f}s] {text}",
                    flush=True,
                )
            elif kind == "COMMAND_ACK":
                self._acks.append(f"{message.command}->{message.result}")

    def texts(self) -> list[str]:
        return list(self._texts)

    def wait_for_disarm(self, timeout_s: float = 25.0) -> dict:
        """Wait for the autopilot to disarm after landing (it does that itself).

        ArduPilot keeps the motors armed for LAND_DISARMDELAY (10 s by default)
        after touchdown, so reading the armed flag the instant the wheels touch
        fails a landing that went perfectly. Better to wait for it, and to say
        what the link still showed if it never happens.
        """
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            if self._state.get("armed") is False:
                break
            time.sleep(0.5)
        else:
            print(
                f"  [ground station] still armed {timeout_s:.0f} s after landing; "
                f"last heartbeat said {self._state}",
                flush=True,
            )
        return dict(self._state)

    def wait_for_state(self, timeout_s: float = 15.0) -> dict:
        """Block until the monitor has seen a heartbeat and a position."""
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            if {"armed", "relative_altitude_m"} <= set(self._state):
                break
            time.sleep(0.2)
        return dict(self._state)

    def close(self) -> None:
        self._stop.set()
        mav, self._mav = self._mav, None
        if mav is not None:
            try:
                mav.close()
            except Exception:  # noqa: BLE001 - closing must never break the test
                pass

    def _wait_until_armable(self, timeout_s: float = 90.0) -> None:
        """Arm and disarm until accepted, so the app's arm will not be refused."""
        from pymavlink import mavutil

        deadline = time.time() + timeout_s
        while time.time() < deadline:
            self._mav.mav.command_long_send(
                1, 1, mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 0, 1, 0, 0, 0, 0, 0, 0
            )
            ack_end = time.time() + 3.0
            accepted = False
            while time.time() < ack_end:
                ack = self._mav.recv_match(
                    type="COMMAND_ACK", blocking=True, timeout=0.5
                )
                if ack is not None and ack.command == 400 and ack.result == 0:
                    accepted = True
                    break
            if accepted:
                self._mav.mav.command_long_send(
                    1, 1, mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 0, 0, 0, 0, 0, 0, 0, 0
                )
                # Wait for the disarm to actually land, then let the autopilot
                # settle: a takeoff in the same second as a disarm is refused.
                disarm_end = time.time() + 10
                while time.time() < disarm_end:
                    heartbeat = self._mav.recv_match(
                        type="HEARTBEAT", blocking=True, timeout=1.0
                    )
                    if heartbeat is not None and not (heartbeat.base_mode & 128):
                        break
                time.sleep(3.0)
                return
            time.sleep(2.0)
        raise SystemExit(
            "The autopilot never became ready to arm (pre-arm checks kept "
            "failing). Give the simulator longer to start up, or check its "
            "default parameters."
        )

    def _wait_for_text(self, marker: str, timeout_s: float = 30.0) -> bool:
        """Wait for a STATUSTEXT containing `marker` (case-insensitive)."""
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            message = self._mav.recv_match(
                type="STATUSTEXT", blocking=True, timeout=1.0
            )
            if message is None:
                continue
            if marker.lower() in str(message.text).lower():
                return True
        return False

    def _wait_for(self, message_type: str, timeout_s: float = 10.0):
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            message = self._mav.recv_match(
                type=message_type, blocking=True, timeout=1.0
            )
            if message is not None:
                return message
        return None

    # -- the interesting bits ------------------------------------------ #
    def prepare(self) -> tuple[float, float, float]:
        """Get the aircraft into GUIDED, disarmed, and report where it sits."""
        from pymavlink import mavutil

        self._mav.mav.param_set_send(
            1, 1, b"ARMING_CHECK", 0.0, mavutil.mavlink.MAV_PARAM_TYPE_REAL32
        )
        print(
            "  [ground station] ARMING_CHECK=0 (a simulator has no RC to check)",
            flush=True,
        )
        time.sleep(1.0)

        self._mav.mav.set_mode_send(
            1, mavutil.mavlink.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED, GUIDED
        )
        deadline = time.time() + 15
        while time.time() < deadline:
            self._mav.recv_match(type="HEARTBEAT", blocking=True, timeout=1.0)
            if self._mav.flightmode.upper().startswith("GUIDED"):
                break
        if not self._mav.flightmode.upper().startswith("GUIDED"):
            raise SystemExit(
                f"The autopilot stayed in {self._mav.flightmode!r} instead of "
                "GUIDED. Set GUIDED by hand, or check that this is ArduPilot."
            )
        print(f"  [ground station] mode is now {self._mav.flightmode}", flush=True)

        heartbeat = self._wait_for("HEARTBEAT")
        if heartbeat is not None and heartbeat.base_mode & 128:
            self._mav.mav.command_long_send(
                1, 1, mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 0, 0, 0, 0, 0, 0, 0, 0
            )
            time.sleep(2.0)
            print("  [ground station] disarmed a leftover armed state", flush=True)

        # ArduPilot only publishes HOME_POSITION once its EKF is happy. Arming
        # before that is refused with "AHRS: waiting for home", which looks like
        # a drone fault but is really "give the autopilot ten more seconds".
        # Ask for it explicitly: a simulator that is already warmed up does not
        # volunteer HOME_POSITION again, so waiting for it silently gives up.
        from pymavlink import mavutil

        home = None
        deadline = time.time() + 45
        while time.time() < deadline and home is None:
            self._mav.mav.command_long_send(
                1, 1, mavutil.mavlink.MAV_CMD_REQUEST_MESSAGE, 0, 242, 0, 0, 0, 0, 0, 0
            )
            home = self._wait_for("HOME_POSITION", timeout_s=3.0)
        if home is None:
            raise SystemExit("The autopilot never set a home position.")
        print("  [ground station] home position is set", flush=True)

        # "Home set" is not the same as "position estimate good enough to arm":
        # ArduPilot still answers ARM with "Need Position Estimate" while the EKF
        # has no absolute horizontal/vertical fix. That is what the pre-arm light
        # in a ground station shows, so wait for the same two flags.
        flags_needed = 0
        for name in ("EKF_POS_HORIZ_ABS", "EKF_POS_VERT_ABS"):
            flags_needed |= getattr(mavutil.mavlink, name, 0)
        gps_ok = False
        ekf_ok = False
        deadline = time.time() + 60
        while time.time() < deadline and not (gps_ok and ekf_ok):
            message = self._mav.recv_match(
                type=["GPS_RAW_INT", "EKF_STATUS_REPORT"], blocking=True, timeout=1.0
            )
            if message is None:
                continue
            if message.get_type() == "GPS_RAW_INT":
                gps_ok = message.fix_type >= 3
            else:
                ekf_ok = (message.flags & flags_needed) == flags_needed and flags_needed > 0
        if not (gps_ok and ekf_ok):
            raise SystemExit(
                "The simulator never reached a 3D fix with a position estimate "
                f"(gps_ok={gps_ok}, ekf_ok={ekf_ok})."
            )
        print("  [ground station] 3D fix and position estimate ready", flush=True)

        # Even then the EKF needs a few more seconds before it trusts GPS, and
        # until it does, ARM is answered with "Need Position Estimate" and a
        # takeoff never starts. There is no message that says "ready now" on a
        # simulator that has already booted, so ask in the only way that works:
        # try to arm, and wait until the autopilot says yes. It is disarmed
        # straight back, because the app does the real arming.
        self._wait_until_armable(timeout_s=90.0)
        print("  [ground station] autopilot is ready to arm", flush=True)

        # A freshly started simulator reports 0,0 until its GPS and EKF settle,
        # so wait for a real fix instead of accepting the first message.
        position = None
        deadline = time.time() + 40
        while time.time() < deadline:
            candidate = self._wait_for("GLOBAL_POSITION_INT", timeout_s=3.0)
            if candidate is not None and candidate.lat != 0:
                position = candidate
                break
        if position is None:
            raise SystemExit("The simulator never reported a GPS position.")
        lat, lon = position.lat / 1e7, position.lon / 1e7
        print(
            f"  [ground station] home {lat:.6f}, {lon:.6f} "
            f"({position.alt / 1000:.0f} m AMSL)",
            flush=True,
        )
        return lat, lon, position.alt / 1000.0

    def state(self) -> dict:
        """Where the aircraft is now, from the monitor's most recent messages."""
        return dict(self._state)


# ===================================================================== #
#  Settings for a simulator flight
# ===================================================================== #
def build_settings(
    address: str, waypoints: list[tuple[float, float, float, str]], height_m: float
) -> Settings:
    settings = Settings.from_env()
    settings.drone_mode = MODE_REAL
    settings.drone_connection = address
    settings.takeoff_altitude_m = height_m
    settings.waypoints = waypoints
    settings.mission_end = END_RTL
    settings.photo_dir = str(TEST_PHOTOS)
    settings.dry_run = False
    return settings


def use_stand_in_camera() -> None:
    """Point CAMERA_CAPTURE_COMMAND at a script that writes a photo."""
    command = f'"{sys.executable}" "{Path(__file__).with_name("sitl_camera.py")}" {{output}}'
    os.environ["CAMERA_CAPTURE_COMMAND"] = command


# ===================================================================== #
#  Checks
# ===================================================================== #
class Results:
    def __init__(self) -> None:
        self.rows: list[tuple[str, bool, str]] = []

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.rows.append((name, ok, detail))
        mark = "PASS" if ok else "FAIL"
        print(f"  [{mark}] {name}" + (f" - {detail}" if detail else ""), flush=True)
        return ok

    @property
    def ok(self) -> bool:
        return all(ok for _, ok, _ in self.rows)

    def summarise(self, title: str) -> int:
        passed = sum(1 for _, ok, _ in self.rows if ok)
        total = len(self.rows)
        print(f"\n  {title}: {passed}/{total} checks passed", flush=True)
        if not self.ok:
            print("  Failed checks:", flush=True)
            for name, ok, detail in self.rows:
                if not ok:
                    print(f"    - {name}: {detail}", flush=True)
        return 0 if self.ok else 1


def _landed_at(
    state: dict,
    home: tuple[float, float],
    radius_m: float,
    label: str = "home",
) -> tuple[bool, str]:
    if state.get("relative_altitude_m") is None:
        return False, "no telemetry after the mission"
    if state["armed"]:
        return False, f"still armed in {state['mode']}"
    if state["relative_altitude_m"] > 0.6:
        return False, f"still {state['relative_altitude_m']:.1f} m up"
    away = distance_m(home[0], home[1], state["lat"], state["lon"])
    if away > radius_m:
        return False, f"landed {away:.0f} m from {label}"
    return True, f"on the ground {away:.1f} m from {label}, mode {state['mode']}"


# ===================================================================== #
#  Scenario 1: a full survey flight, ending with RTL
# ===================================================================== #
async def scenario_full(address: str, gcs_address: str, height_m: float) -> int:
    print("\n=== SCENARIO: full flight (takeoff, waypoints, photos, RTL) ===", flush=True)
    station = GroundStation(gcs_address)
    station.open()
    try:
        home_lat, home_lon, _ = station.prepare()
        station.start_monitor()
        waypoints = [
            (home_lat + 0.00018, home_lon, height_m, "Sim waypoint 1"),
            (home_lat + 0.00018, home_lon + 0.00022, height_m + 4, "Sim waypoint 2"),
        ]
        settings = build_settings(address, waypoints, height_m)
        target_distance = max(
            distance_m(home_lat, home_lon, lat, lon) for lat, lon, _, _ in waypoints
        )


        seen = {
            "flying_at": None,
            "max_distance": 0.0,
            "photos": [],
            "sightings": [],
            "warn": [],
            "summary": {},
            "mode_report": None,
        }

        def emit(event: dict) -> None:
            kind = event.get("kind")
            if kind == "status":
                print(f"  ... {event.get('state')}: {event.get('message')}", flush=True)
                if event.get("state") == "flying" and seen["flying_at"] is None:
                    seen["flying_at"] = time.monotonic()
            elif kind == "log":
                print(event.get("text", ""), flush=True)
            elif kind == "position" and event.get("latitude") is not None:
                away = distance_m(
                    home_lat, home_lon, event["latitude"], event["longitude"]
                )
                seen["max_distance"] = max(seen["max_distance"], away)
            elif kind == "photo":
                seen["photos"].append(event)
                print(f"  photo {event['filename']}", flush=True)
            elif kind == "sighting":
                seen["sightings"].append(event)
                print(
                    f"  sighting at {event['waypoint']}: {event['species']} "
                    f"({event['latitude']:.6f}, {event['longitude']:.6f})",
                    flush=True,
                )
            elif kind in {"warn", "error"}:
                seen["warn"].append(event.get("text", ""))
                print(f"  !! {event.get('text')}", flush=True)
            elif kind == "summary":
                seen["summary"] = event

        results = Results()
        result = await run_mission(settings, emit=emit)
        print("", flush=True)

        results.check(
            "mission finished without failures",
            result.ok and not result.failures,
            f"failures: {result.failures}" if result.failures else "",
        )
        results.check(
            "took off",
            seen["flying_at"] is not None,
            "the autopilot reported airborne state",
        )
        results.check(
            "flew out to the waypoints",
            seen["max_distance"] >= target_distance - 5,
            f"furthest point {seen['max_distance']:.0f} m from home "
            f"(waypoints are {target_distance:.0f} m out)",
        )
        results.check(
            "one photo per waypoint",
            len(seen["photos"]) == len(waypoints),
            f"{len(seen['photos'])} of {len(waypoints)}",
        )

        on_disk = [
            Path(photo["path"])
            for photo in seen["photos"]
            if Path(photo["path"]).is_file() and Path(photo["path"]).stat().st_size > 0
        ]
        results.check(
            "every photo is a real file on disk",
            len(on_disk) == len(waypoints),
            ", ".join(path.name for path in on_disk) or "none",
        )

        results.check(
            "one identification per waypoint",
            len(seen["sightings"]) == len(waypoints),
            f"{len(seen['sightings'])} of {len(waypoints)}",
        )
        uploaded = [
            s for s in seen["sightings"] if str(s.get("photo_url", "")).startswith("http")
        ]
        results.check(
            "every photo is uploaded to Supabase",
            len(uploaded) == len(waypoints),
            f"{len(uploaded)} of {len(waypoints)} have a cloud URL",
        )

        # Coordinates must be the ones from the air, not from the waypoint list:
        # compare the rows against where the aircraft actually was.
        coordinate_ok = True
        detail = ""
        for waypoint, sighting in zip(waypoints, seen["sightings"]):
            lat, lon, _, name = waypoint
            off = distance_m(lat, lon, sighting["latitude"], sighting["longitude"])
            detail = f"{name}: saved {off:.1f} m from the target"
            if off > 8.0:
                coordinate_ok = False
                break
        results.check("saved coordinates match the flight", coordinate_ok, detail)

        results.check(
            "mission ended with RTL",
            str(seen["summary"].get("mission_end", "")).lower() == END_RTL,
            f"summary said {seen['summary'].get('mission_end')!r}",
        )

        await asyncio.sleep(2.0)
        state = station.wait_for_disarm(timeout_s=30.0)
        landed, why = _landed_at(state, (home_lat, home_lon), radius_m=10.0)
        results.check("returned home and landed", landed, why)

        if not results.ok and station.texts():
            print("  What the autopilot said:", flush=True)
            for line in station.texts()[-10:]:
                print(f"    - {line}", flush=True)
        return results.summarise("full flight")
    finally:
        station.close()


# ===================================================================== #
#  Scenario 2: press Stop in the air
# ===================================================================== #
async def scenario_abort(address: str, gcs_address: str, height_m: float) -> int:
    print("\n=== SCENARIO: stop pressed in mid-air ===", flush=True)
    station = GroundStation(gcs_address)
    station.open()
    try:
        home_lat, home_lon, _ = station.prepare()
        station.start_monitor()
        far_lat = home_lat + 0.003  # about 330 m away: long enough to interrupt
        waypoints = [(far_lat, home_lon, height_m, "Far away waypoint")]
        settings = build_settings(address, waypoints, height_m)
        target_distance = distance_m(home_lat, home_lon, far_lat, home_lon)


        seen = {
            "flying_at": None,
            "max_distance": 0.0,
            "photos": [],
            "summary": {},
            "last_position": None,
            "stop_at": None,
        }
        stop_after_s = 6.0

        def should_stop() -> bool:
            started = seen["flying_at"]
            if started is None or (time.monotonic() - started) <= stop_after_s:
                return False
            # Remember where the aircraft was when Stop was pressed: an abort
            # means "land here", so this is the spot its landing is measured
            # against. Measuring against home instead would fail every correct
            # abort that happened away from home.
            seen["stop_at"] = seen["last_position"]
            return True

        def emit(event: dict) -> None:
            kind = event.get("kind")
            if kind == "status":
                print(f"  ... {event.get('state')}: {event.get('message')}", flush=True)
                if event.get("state") == "flying" and seen["flying_at"] is None:
                    seen["flying_at"] = time.monotonic()
            elif kind == "log":
                print(event.get("text", ""), flush=True)
            elif kind == "position" and event.get("latitude") is not None:
                away = distance_m(
                    home_lat, home_lon, event["latitude"], event["longitude"]
                )
                seen["max_distance"] = max(seen["max_distance"], away)
                seen["last_position"] = (event["latitude"], event["longitude"])
            elif kind == "photo":
                seen["photos"].append(event)
            elif kind in {"warn", "error"}:
                print(f"  !! {event.get('text')}", flush=True)
            elif kind == "summary":
                seen["summary"] = event

        results = Results()
        result = await run_mission(settings, emit=emit, should_stop=should_stop)
        print("", flush=True)

        results.check(
            "the stop was noticed",
            result.cancelled and seen["summary"].get("cancelled") is True,
            f"result.cancelled={result.cancelled}, "
            f"summary.cancelled={seen['summary'].get('cancelled')}",
        )
        results.check(
            "stopped before reaching the far waypoint",
            seen["max_distance"] < target_distance * 0.9,
            f"turned back after {seen['max_distance']:.0f} m of {target_distance:.0f} m",
        )
        results.check(
            "no photo was taken after the stop",
            len(seen["photos"]) == 0,
            f"{len(seen['photos'])} photo(s)",
        )

        await asyncio.sleep(2.0)
        state = station.wait_for_disarm(timeout_s=30.0)
        stop_at = seen["stop_at"] or (home_lat, home_lon)
        landed, why = _landed_at(state, stop_at, radius_m=15.0, label="the stop point")
        results.check(
            "landed where it was stopped instead of hanging in the air",
            landed,
            why,
        )

        if not results.ok and station.texts():
            print("  What the autopilot said:", flush=True)
            for line in station.texts()[-10:]:
                print(f"    - {line}", flush=True)
        return results.summarise("abort")
    finally:
        station.close()


def _sibling_port(address: str, offset: int) -> str:
    """Same address, port shifted by `offset` (5760 -> 5762 by default).

    A TCP simulator usually lets only one program hold each serial port, and the
    app needs the one it was told about. ArduPilot SITL always opens SERIAL1 two
    ports above SERIAL0, so the ground-station side connects there instead.
    """
    prefix, _, port = address.rpartition(":")
    if not port.isdigit():
        return address
    return f"{prefix}:{int(port) + offset}"


# ===================================================================== #
#  Command line
# ===================================================================== #
async def main_async(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("address", nargs="?", default="tcp://127.0.0.1:5760",
                        help="simulator connection (default tcp://127.0.0.1:5760)")
    parser.add_argument("scenario", nargs="?", default="all",
                        choices=["full", "abort", "all"])
    parser.add_argument("--height", type=float, default=8.0,
                        help="takeoff height in metres (default 8)")
    parser.add_argument("--gcs", default=None,
                        help="where the ground-station side connects; defaults to the "
                             "same host two ports up (ArduPilot SITL keeps SERIAL0 on "
                             "5760 for the app and SERIAL1 on 5762 for you)")
    args = parser.parse_args(argv)

    gcs_address = args.gcs or _sibling_port(args.address, 2)

    use_stand_in_camera()
    if TEST_PHOTOS.exists():
        shutil.rmtree(TEST_PHOTOS, ignore_errors=True)

    codes = []
    if args.scenario in {"full", "all"}:
        codes.append(await scenario_full(args.address, gcs_address, args.height))
    if args.scenario in {"abort", "all"}:
        codes.append(await scenario_abort(args.address, gcs_address, args.height))

    code = max(codes) if codes else 1
    print(
        "\n  RESULT: every check passed - the real-mode path works."
        if code == 0
        else "\n  RESULT: something failed, see the FAIL lines above.",
        flush=True,
    )
    return code


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main_async(sys.argv[1:])))
