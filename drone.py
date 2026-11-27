"""
drone.py
========
Talking to the drone - with a mock drone and a real drone behind one interface.

Why two implementations? Because you usually do not have a drone on your desk
while writing code. So:

    MockDrone  - a fake drone that "flies" instantly and reports the waypoint
                 coordinates. Lets you test the whole app, including Supabase
                 and Gemini, with zero hardware.
    RealDrone  - the real thing, driven by MAVSDK over the connection string in
                 your .env file (udp://:14540, serial://COM3:57600, ...).

Both classes have exactly the same methods, so the mission code in main.py
never needs to care which one it is holding:

    await drone.connect()
    await drone.wait_until_ready()
    await drone.arm_and_takeoff()
    await drone.goto(latitude, longitude, height_above_takeoff, name)
    position = await drone.current_position()
    await drone.land()
    await drone.close()

A note on MAVSDK versions: MAVSDK 4 changed its Python API completely
(`mavsdk.asyncio` + `ActionAsync(...)` instead of `drone.action.arm()`).
This module supports both flavours and picks whichever you have installed, so
you do not have to care. `requirements.txt` pins the well-documented 3.x API.
"""

from __future__ import annotations

import asyncio
import math
import warnings
from dataclasses import dataclass

from config import MODE_MOCK, Settings

EARTH_RADIUS_M = 6_371_000.0


class DroneError(Exception):
    """Something went wrong while talking to the drone."""


class DroneConnectionError(DroneError):
    """The drone never answered. Most common beginner problem - see README."""


@dataclass
class Position:
    """Where the drone is, in the units MAVSDK uses."""

    latitude_deg: float
    longitude_deg: float
    absolute_altitude_m: float  # height above sea level
    relative_altitude_m: float  # height above the takeoff point


def normalise_connection(address: str) -> str:
    """Spell a connection string the way current MAVSDK releases prefer.

    MAVSDK still accepts the old ``udp://`` wording but warns that it is
    deprecated. The modern spelling depends on the direction:

        udp://:14540                -> udpin://0.0.0.0:14540   (listen here)
        udp://192.168.1.50:14550    -> udpout://192.168.1.50:14550 (talk to them)
        serial://COM3:57600         -> unchanged
        udpin:// / udpout:// ...    -> unchanged
    """
    if not address.startswith("udp://"):
        return address
    rest = address[len("udp://") :]
    host, _, port = rest.rpartition(":")
    if host in {"", "*", "0.0.0.0"}:
        return f"udpin://0.0.0.0:{port or rest}"
    return f"udpout://{host}:{port or rest}"


def distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Straight-line distance between two GPS points, in metres (haversine)."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)
    a = math.sin(d_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(a))


# ===================================================================== #
#  The shared interface
# ===================================================================== #
class BaseDrone:
    """The shape every drone implementation must have."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        # Height above sea level of the takeoff point. We learn this during
        # takeoff because `goto_location` asks for *absolute* altitude (AMSL),
        # while human beings think in "20 metres above the ground".
        self.home_altitude_m: float | None = None

    async def connect(self) -> None:
        raise NotImplementedError

    async def wait_until_ready(self, timeout_s: float = 60.0) -> None:
        """Wait until the drone is healthy enough to fly."""

    async def arm_and_takeoff(self) -> None:
        raise NotImplementedError

    async def goto(
        self, latitude_deg: float, longitude_deg: float, height_above_takeoff_m: float
    ) -> None:
        raise NotImplementedError

    async def current_position(self) -> Position:
        raise NotImplementedError

    async def land(self) -> None:
        raise NotImplementedError

    async def hold(self) -> None:
        """Stop flying forward and hover where we are.

        A landing takes a few seconds and the aircraft keeps its momentum, so
        asking it to land at full speed makes it touch down tens of metres past
        the spot the pilot pressed Stop at. Braking first fixes that.
        """

    async def return_to_launch(self) -> None:
        """Fly back to the takeoff point and land there (autopilot RTL)."""
        raise NotImplementedError

    async def close(self) -> None:
        """Release the connection. Safe to call twice."""

    def absolute_altitude_for(self, height_above_takeoff_m: float) -> float:
        """Convert "20 m above the ground" into the AMSL value MAVSDK wants."""
        home = 0.0 if self.home_altitude_m is None else self.home_altitude_m
        return home + height_above_takeoff_m


async def wait_until_arrived(
    drone: BaseDrone,
    latitude_deg: float,
    longitude_deg: float,
    name: str,
    radius_m: float = 3.0,
    timeout_s: float = 120.0,
    should_stop=None,
    on_position=None,
) -> Position:
    """Block until the drone reports it is within `radius_m` of a waypoint.

    MAVSDK's `goto_location` only *starts* the movement - it returns straight
    away. This helper is what actually waits for the drone to get there.

    `should_stop` is an optional function returning True when the pilot wants to
    abort; `on_position` is an optional function called with the live position
    and the remaining distance, which is how the web app draws the map.
    """
    deadline = asyncio.get_running_loop().time() + timeout_s
    position = await drone.current_position()
    while True:
        position = await drone.current_position()
        remaining = distance_m(
            position.latitude_deg, position.longitude_deg, latitude_deg, longitude_deg
        )
        print(
            f"    flying to {name}: {remaining:5.0f} m to go, "
            f"{position.relative_altitude_m:4.1f} m up",
            flush=True,
        )
        if on_position is not None:
            on_position(position, remaining)
        if should_stop is not None and should_stop():
            raise DroneError("Stopped by the user")
        if remaining <= radius_m:
            return position
        if asyncio.get_running_loop().time() > deadline:
            raise DroneError(
                f"Timed out waiting for {name}. The drone is {remaining:.0f} m away. "
                "Check the waypoint coordinates and the GPS signal."
            )
        await asyncio.sleep(1.0)


async def wait_until_landed(
    drone: BaseDrone,
    timeout_s: float = 180.0,
    on_position=None,
) -> Position:
    """Block until the drone reports it is on the ground.

    The autopilot flies itself down after ``land()`` or ``return_to_launch()``,
    so this is what stops us disconnecting (or declaring the mission finished)
    while the aircraft is still in the air.
    """
    deadline = asyncio.get_running_loop().time() + timeout_s
    while True:
        position = await drone.current_position()
        if on_position is not None:
            on_position(position)
        if position.relative_altitude_m <= 0.5:
            return position
        if asyncio.get_running_loop().time() > deadline:
            raise DroneError(
                "The drone did not report touchdown within "
                f"{timeout_s:.0f} seconds (last altitude "
                f"{position.relative_altitude_m:.1f} m). Check it visually."
            )
        await asyncio.sleep(1.0)


async def wait_until_hovering(
    drone: BaseDrone,
    max_speed_mps: float = 1.0,
    timeout_s: float = 20.0,
) -> None:
    """Block until the aircraft has stopped moving over the ground.

    ``hold()`` is accepted the moment it is sent, but the autopilot needs a
    couple of seconds to shed the cruise speed. Sending ``land()`` inside that
    window is what makes "land here" touch down tens of metres further on, so
    this measures the ground speed and only returns once it is really stopped.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    window_s = 1.5
    # One slow window is not "stopped". Braking in GUIDED overshoots the hold
    # point, turns round and flies back, so the ground speed also passes
    # through zero at the far end of that swing - land there and the aircraft
    # touches down 20 m past where the pilot pressed Stop. Three calm windows
    # in a row is a hover.
    calm_windows_needed = 3
    calm = 0
    previous = await drone.current_position()
    while True:
        # Compare two samples taken a good second apart: MAVSDK hands back its
        # latest cached position, so two reads a few milliseconds apart can be
        # the same number even while the aircraft is travelling at speed.
        await asyncio.sleep(window_s)
        position = await drone.current_position()
        moved = distance_m(
            previous.latitude_deg,
            previous.longitude_deg,
            position.latitude_deg,
            position.longitude_deg,
        )
        calm = calm + 1 if moved / window_s <= max_speed_mps else 0
        if calm >= calm_windows_needed:
            return
        if loop.time() > deadline:
            print(
                "  the aircraft was still moving when the wait ended; landing anyway",
                flush=True,
            )
            return
        previous = position


# ===================================================================== #
#  1) Mock drone - no hardware
# ===================================================================== #
class MockDrone(BaseDrone):
    """A pretend drone.

    It keeps a fake GPS position in memory and "flies" to each waypoint after a
    short, human-speed pause so the mission output looks realistic.
    """

    def __init__(self, settings: Settings, seconds_per_waypoint: float = 1.5) -> None:
        super().__init__(settings)
        self.seconds_per_waypoint = seconds_per_waypoint
        first_lat, first_lon, _, _ = settings.waypoints[0]
        self._position = Position(
            latitude_deg=first_lat,
            longitude_deg=first_lon,
            absolute_altitude_m=488.0,  # Zurich-ish, matches PX4's SITL home
            relative_altitude_m=0.0,
        )
        self._airborne = False

    async def connect(self) -> None:
        print(f"  [mock] connecting to {self.settings.drone_connection} ...", flush=True)
        await asyncio.sleep(0.3)
        print("  [mock] connected (pretend autopilot).", flush=True)

    async def wait_until_ready(self, timeout_s: float = 60.0) -> None:
        print("  [mock] GPS fix ok, home position ok, battery 100%.", flush=True)
        await asyncio.sleep(0.2)

    async def arm_and_takeoff(self) -> None:
        print("  [mock] arming motors ...", flush=True)
        await asyncio.sleep(0.3)
        print("  [mock] spinning up and taking off ...", flush=True)
        self.home_altitude_m = self._position.absolute_altitude_m
        await asyncio.sleep(0.5)
        self._position.relative_altitude_m = self.settings.takeoff_altitude_m
        self._position.absolute_altitude_m = (
            self.home_altitude_m + self.settings.takeoff_altitude_m
        )
        self._airborne = True
        print(
            f"  [mock] airborne at {self._position.relative_altitude_m:.0f} m "
            f"(home is {self.home_altitude_m:.0f} m above sea level).",
            flush=True,
        )

    async def goto(
        self, latitude_deg: float, longitude_deg: float, height_above_takeoff_m: float
    ) -> None:
        if not self._airborne:
            raise DroneError("Cannot fly to a waypoint before takeoff.")
        # Glide in a few small steps so the progress output feels real.
        start_lat, start_lon = self._position.latitude_deg, self._position.longitude_deg
        start_alt = self._position.relative_altitude_m
        steps = 3
        for step in range(1, steps + 1):
            fraction = step / steps
            self._position = Position(
                latitude_deg=start_lat + (latitude_deg - start_lat) * fraction,
                longitude_deg=start_lon + (longitude_deg - start_lon) * fraction,
                absolute_altitude_m=(0.0 if self.home_altitude_m is None else self.home_altitude_m)
                + start_alt
                + (height_above_takeoff_m - start_alt) * fraction,
                relative_altitude_m=start_alt + (height_above_takeoff_m - start_alt) * fraction,
            )
            await asyncio.sleep(self.seconds_per_waypoint / steps)

    async def current_position(self) -> Position:
        return self._position

    async def land(self) -> None:
        if not self._airborne:
            print("  [mock] already on the ground.", flush=True)
            return
        print("  [mock] descending ...", flush=True)
        await asyncio.sleep(0.5)
        self._position.relative_altitude_m = 0.0
        self._position.absolute_altitude_m = float(self.home_altitude_m or 0.0)
        self._airborne = False
        print("  [mock] landed and motors stopped.", flush=True)

    async def hold(self) -> None:
        print("  [mock] hovering in place ...", flush=True)

    async def return_to_launch(self) -> None:
        if not self._airborne:
            print("  [mock] already on the ground, no return to launch needed.", flush=True)
            return
        home_lat, home_lon, _, _ = self.settings.waypoints[0]
        print("  [mock] returning to launch ...", flush=True)
        await self.goto(home_lat, home_lon, self._position.relative_altitude_m)
        await self.land()

    async def close(self) -> None:
        print("  [mock] connection closed.", flush=True)


# ===================================================================== #
#  2) Real drone - MAVSDK
# ===================================================================== #
def _load_mavsdk():
    """Find whichever MAVSDK Python API is installed.

    Returns:
        A tuple ``(flavour, module)`` where flavour is "grpc" (the classic
        `drone.action.arm()` API) or "native" (MAVSDK 4's `ActionAsync` API).
    """
    # MAVSDK 3.x was renamed to `mavsdk-grpc`; some people install that name.
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", FutureWarning)
            import mavsdk_grpc as legacy  # type: ignore
        return "grpc", legacy
    except ImportError:
        pass

    try:
        with warnings.catch_warnings():
            # The 3.17 release prints a "package renamed" FutureWarning on import.
            warnings.simplefilter("ignore", FutureWarning)
            import mavsdk as legacy  # type: ignore

        if hasattr(legacy, "System"):  # 3.x classic gRPC API
            return "grpc", legacy
        return "native", legacy  # 4.x native binding
    except ImportError as exc:
        raise DroneError(
            "MAVSDK is not installed, so a real drone cannot be used.\n"
            "Fix it with:\n    pip install -r requirements.txt\n"
            "or switch to the simulator-free mock mode with DRONE_MODE=mock in .env."
        ) from exc


class RealDrone(BaseDrone):
    """A real drone (or a SITL simulator) reached through MAVSDK.

    The work is delegated to a small adapter for whichever MAVSDK API is
    installed, so the rest of the app sees one consistent drone.
    """

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        self._last_altitude = 0.0
        flavour, module = _load_mavsdk()
        self._flavour = flavour
        self._mavsdk = module
        self._adapter: _GrpcAdapter | _NativeAdapter = (
            _GrpcAdapter(module) if flavour == "grpc" else _NativeAdapter(module)
        )

    @property
    def address(self) -> str:
        """The connection string, e.g. ``udp://:14540``."""
        return self.settings.drone_connection

    async def connect(self, timeout_s: float = 30.0) -> None:
        print(f"  connecting to {self.address} (MAVSDK {self._flavour} API) ...", flush=True)
        await self._adapter.connect(self.address, timeout_s)
        print("  connected: the autopilot is responding.", flush=True)

    async def wait_until_ready(self, timeout_s: float = 60.0) -> None:
        await self._adapter.wait_until_ready(timeout_s)
        # The mode decides whether a takeoff is even allowed (ArduPilot only
        # takes off in GUIDED), so it is worth showing before we try.
        try:
            mode = await self._adapter.flight_mode()
        except Exception:  # noqa: BLE001 - not knowing the mode must not fail the run
            mode = ""
        if mode:
            print(f"  autopilot flight mode: {mode}", flush=True)

    async def _climbed(self, target_m: float, timeout_s: float) -> bool:
        """Wait for the drone to be clearly airborne. False if it never is."""
        need = max(1.0, target_m * 0.5)
        deadline = asyncio.get_running_loop().time() + timeout_s
        while True:
            position = await self.current_position()
            self._last_altitude = position.relative_altitude_m
            if position.relative_altitude_m >= need:
                print(
                    f"  airborne at {position.relative_altitude_m:.1f} m.", flush=True
                )
                return True
            if asyncio.get_running_loop().time() > deadline:
                return False
            await asyncio.sleep(0.5)

    async def arm_and_takeoff(self) -> None:
        await self._adapter.set_takeoff_altitude(self.settings.takeoff_altitude_m)
        self.home_altitude_m = (await self.current_position()).absolute_altitude_m
        print(
            f"  home is {self.home_altitude_m:.0f} m above sea level; "
            f"trimmed height will be {self.settings.takeoff_altitude_m:g} m above it.",
            flush=True,
        )
        try:
            await self._adapter.arm()
        except Exception as exc:  # noqa: BLE001 - surfaced as a friendly message
            raise DroneError(
                "The drone refused to arm. Most common reasons:\n"
                "  - no GPS fix yet (wait for more satellites, then retry)\n"
                "  - pre-flight checks failing (compass, battery, RC not connected)\n"
                "  - the autopilot is in a mode that blocks arming\n"
                f"Autopilot said: {exc}"
            ) from exc
        print("  armed. Taking off ...", flush=True)
        # Let the autopilot finish arming before asking for a takeoff. ArduPilot
        # acks a takeoff sent in the same instant as the arm and then quietly
        # never leaves the ground, which is the worst possible outcome.
        await asyncio.sleep(1.0)
        last_error: Exception | None = None
        for attempt in range(1, 3):
            try:
                await self._adapter.takeoff()
            except Exception as exc:  # noqa: BLE001 - retried, then reported
                last_error = exc
                print(f"  takeoff attempt {attempt} was refused: {exc}", flush=True)
            else:
                last_error = None
                # A takeoff command that was accepted is not a takeoff that
                # happened, so watch the altitude before believing it.
                if await self._climbed(
                    self.settings.takeoff_altitude_m, timeout_s=20.0
                ):
                    return
                print(
                    f"  takeoff attempt {attempt} did not climb; retrying ...",
                    flush=True,
                )
            if attempt == 1:
                await asyncio.sleep(2.0)

        if last_error is not None:
            raise DroneError(
                "The autopilot armed, but refused to take off.\n"
                "  - ArduPilot only takes off in GUIDED mode: select GUIDED in\n"
                "    QGroundControl or Mission Planner, then start again.\n"
                "  - PX4 takes off from its normal flight mode; if it says no,\n"
                "    your ground station will be showing a pre-flight failure.\n"
                f"Autopilot said: {last_error}"
            ) from last_error
        raise DroneError(
            "The drone accepted the takeoff command but never left the ground "
            f"(still at {self._last_altitude:.1f} m after 45 seconds).\n"
            "  - ArduPilot: has GUIDED been selected in your ground station?\n"
            "  - is a pre-arm check failing (battery, compass, RC)?\n"
            "  - is the drone actually armed (LEDs / ground station) ?\n"
            "Stop here rather than flying blind."
            )

    async def goto(
        self, latitude_deg: float, longitude_deg: float, height_above_takeoff_m: float
    ) -> None:
        # goto_location wants absolute altitude (AMSL) and a yaw angle in
        # degrees. yaw=0 means "keep pointing north".
        await self._adapter.goto_location(
            latitude_deg,
            longitude_deg,
            self.absolute_altitude_for(height_above_takeoff_m),
            0.0,
        )

    async def current_position(self) -> Position:
        return await self._adapter.position()

    async def land(self) -> None:
        print("  landing ...", flush=True)
        await self._adapter.land()

    async def hold(self) -> None:
        print("  braking, then hovering in place ...", flush=True)
        # "Fly to exactly where you are" is how you brake in GUIDED: the
        # position controller slows the aircraft down and holds that point.
        # Switching modes instead is unreliable - MAVSDK names ArduPilot's
        # GUIDED "OFFBOARD", and a hover mode it cannot name is a command the
        # autopilot can refuse.
        position = await self.current_position()
        await self._adapter.goto_location(
            position.latitude_deg,
            position.longitude_deg,
            position.absolute_altitude_m,
            0.0,
        )

    async def return_to_launch(self) -> None:
        print("  returning to launch ...", flush=True)
        await self._adapter.return_to_launch()

    async def close(self) -> None:
        await self._adapter.close()


class _GrpcAdapter:
    """Adapter for MAVSDK 3.x style API: drone.action.arm(), drone.telemetry.*."""

    def __init__(self, mavsdk_module) -> None:
        self._mavsdk = mavsdk_module
        self._system = None
        # One long-lived subscription each, not one per read: a flight reads the
        # position once a second for minutes on end, and opening a fresh gRPC
        # stream per read eventually stops delivering anything new (the value
        # freezes at the last one) without ever raising an error. That is how a
        # perfectly healthy return-to-launch looked like a drone hovering at
        # altitude until "touchdown" timed out.
        self._latest: Position | None = None
        self._latest_at = 0.0
        self._mode = ""
        self._watchers: list[asyncio.Task] = []

    async def connect(self, address: str, timeout_s: float) -> None:
        self._system = self._mavsdk.System()
        # `connect()` launches a helper program (mavsdk_server) and can block for
        # a long time when nothing answers, so it is bounded by a timeout too.
        try:
            await asyncio.wait_for(
                self._system.connect(system_address=normalise_connection(address)), timeout_s
            )
        except asyncio.TimeoutError as exc:
            raise self._no_answer(address, timeout_s) from exc
        try:
            await asyncio.wait_for(self._wait_for_connected(), timeout_s)
        except asyncio.TimeoutError as exc:
            raise self._no_answer(address, timeout_s) from exc
        for watcher in (self._watch_position, self._watch_mode):
            self._watchers.append(asyncio.get_running_loop().create_task(watcher()))

    async def _watch_position(self) -> None:
        """Keep the newest position from one subscription for the whole flight."""
        loop = asyncio.get_running_loop()
        try:
            async for raw in self._system.telemetry.position():
                self._latest = Position(
                    latitude_deg=raw.latitude_deg,
                    longitude_deg=raw.longitude_deg,
                    absolute_altitude_m=raw.absolute_altitude_m,
                    relative_altitude_m=raw.relative_altitude_m,
                )
                self._latest_at = loop.time()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a dead link is reported by position()
            pass

    async def _watch_mode(self) -> None:
        """Track the flight mode without asking for it every time."""
        try:
            async for mode in self._system.telemetry.flight_mode():
                self._mode = getattr(mode, "name", str(mode))
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - an unknown mode is handled by callers
            pass

    @staticmethod
    def _no_answer(address: str, timeout_s: float) -> DroneConnectionError:
        return DroneConnectionError(
            f"No drone answered on {address} within {timeout_s:.0f} seconds.\n"
            "Checklist:\n"
            "  - is the drone / simulator actually running?\n"
            "  - does DRONE_CONNECTION in .env match how you connect?\n"
            "      PX4 SITL ............ udp://:14540\n"
            "      ArduPilot SITL ...... udp://:14550\n"
            "      USB / radio ....... serial://COM3:57600\n"
            "  - is another program (Mission Planner, QGroundControl) already\n"
            "    using that port? Only one of them can at a time.\n"
            "  - run `python main.py --check` to test the connection alone."
        )

    @staticmethod
    async def _first(stream):
        """Return the first item of an async stream, then close the stream.

        For the one-off questions (health, connection state). Position and mode
        are long-lived subscriptions instead, see _watch_position(). Closing the
        stream matters: a stream left half-read stays open on the MAVSDK server.
        """
        try:
            async for item in stream:
                return item
            return None
        finally:
            closer = getattr(stream, "aclose", None)
            if closer is not None:
                try:
                    await closer()
                except Exception:  # noqa: BLE001 - closing must never fail a read
                    pass

    async def _wait_for_connected(self) -> None:
        stream = self._system.core.connection_state()
        try:
            async for state in stream:
                if state.is_connected:
                    return
        finally:
            closer = getattr(stream, "aclose", None)
            if closer is not None:
                try:
                    await closer()
                except Exception:  # noqa: BLE001
                    pass

    async def wait_until_ready(self, timeout_s: float) -> None:
        """Wait until the autopilot has a usable position fix.

        Only the global position flag is required. ArduPilot does not report a
        home position until the aircraft is armed, so demanding it here would
        make a perfectly healthy ArduPilot wait forever (and then fail).
        """

        async def poll() -> None:
            health = await self._first(self._system.telemetry.health())
            while health is not None:
                if health.is_global_position_ok:
                    if health.is_home_position_ok:
                        print("  drone health: GPS and home position are ready.", flush=True)
                    else:
                        print(
                            "  drone health: GPS ready; home position is set by the "
                            "autopilot at arming.",
                            flush=True,
                        )
                    return
                await asyncio.sleep(0.2)
                health = await self._first(self._system.telemetry.health())

        try:
            await asyncio.wait_for(poll(), timeout_s)
        except asyncio.TimeoutError as exc:
            raise DroneError(
                "The drone never reported a good GPS fix. Move to open sky (or set "
                "SIM_HOME in the simulator) and try again."
            ) from exc

    async def set_takeoff_altitude(self, altitude_m: float) -> None:
        await self._system.action.set_takeoff_altitude(altitude_m)

    async def arm(self) -> None:
        await self._system.action.arm()

    async def takeoff(self) -> None:
        await self._system.action.takeoff()

    async def goto_location(self, lat: float, lon: float, abs_alt_m: float, yaw_deg: float) -> None:
        await self._system.action.goto_location(lat, lon, abs_alt_m, yaw_deg)

    async def flight_mode(self) -> str:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 5.0
        while not self._mode and loop.time() < deadline:
            await asyncio.sleep(0.1)
        return self._mode

    async def position(self) -> Position:
        loop = asyncio.get_running_loop()
        # The first sample arrives shortly after connecting; after that the
        # subscription delivers about one a second.
        deadline = loop.time() + 10.0
        while self._latest is None and loop.time() < deadline:
            await asyncio.sleep(0.1)
        if self._latest is None:
            raise DroneError("The drone stopped sending telemetry.")
        stale_s = loop.time() - self._latest_at
        if stale_s > 5.0:
            # Better than quietly handing back the last known value: a frozen
            # altitude is impossible to tell apart from a drone that will not
            # move, and it makes every later decision wrong.
            raise DroneError(
                f"The drone stopped reporting its position {stale_s:.0f} seconds ago.\n"
                "The link to the autopilot is probably gone (radio, cable, or the\n"
                "simulator was closed). Check it before continuing."
            )
        return self._latest

    async def land(self) -> None:
        await self._system.action.land()

    async def return_to_launch(self) -> None:
        await self._system.action.return_to_launch()

    async def close(self) -> None:
        for watcher in self._watchers:
            watcher.cancel()
        for watcher in self._watchers:
            try:
                await watcher
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._watchers.clear()
        system, self._system = self._system, None
        if system is None:
            return
        # MAVSDK 3.x has no public close(); it keeps the helper process in a
        # private attribute, so we use that to leave nothing running.
        for name in ("close", "_stop_mavsdk_server"):
            method = getattr(system, name, None)
            if method is None:
                continue
            try:
                result = method()
                if asyncio.iscoroutine(result):
                    await result
            except Exception:  # noqa: BLE001 - closing must never crash the mission
                pass


class _NativeAdapter:
    """Adapter for MAVSDK 4.x native API: ActionAsync(drone).arm()."""

    def __init__(self, mavsdk_module) -> None:
        self._mavsdk = mavsdk_module
        self._mavsdk_instance = None
        self._system = None
        self._action = None
        self._telemetry = None

    async def connect(self, address: str, timeout_s: float) -> None:
        from mavsdk.asyncio import ComponentType, Configuration, Mavsdk
        from mavsdk.asyncio.plugins.action import ActionAsync
        from mavsdk.asyncio.plugins.telemetry import TelemetryAsync

        configuration = Configuration.create_with_component_type(ComponentType.GROUND_STATION)
        self._mavsdk_instance = Mavsdk(configuration)
        try:
            self._system = await asyncio.wait_for(
                self._discover(address, timeout_s, ActionAsync, TelemetryAsync), timeout_s + 5.0
            )
        except asyncio.TimeoutError as exc:
            raise DroneConnectionError(
                f"No drone answered on {address} within {timeout_s:.0f} seconds. "
                "Is the drone or simulator running? `python main.py --check` tests "
                "the connection on its own."
            ) from exc
        if self._system is None:
            raise DroneConnectionError(
                f"No autopilot was discovered on {address}. Is the drone or the "
                "simulator running? `python main.py --check` tests this by itself."
            )
    async def _discover(self, address: str, timeout_s: float, action_class, telemetry_class):
        """Open the connection, find the autopilot and build the plugin objects."""
        await self._mavsdk_instance.add_any_connection(normalise_connection(address))
        system = await self._mavsdk_instance.first_autopilot(timeout_s)
        if system is not None:
            self._action = action_class(system)
            self._telemetry = telemetry_class(system)
        return system

    async def wait_until_ready(self, timeout_s: float) -> None:
        if not self._system.has_autopilot():
            raise DroneError("A MAVSDK system answered, but it has no autopilot.")
        print("  drone health: connected and reporting an autopilot.", flush=True)

    async def set_takeoff_altitude(self, altitude_m: float) -> None:
        await self._action.set_takeoff_altitude(altitude_m)

    async def arm(self) -> None:
        await self._action.arm()

    async def takeoff(self) -> None:
        await self._action.takeoff()

    async def goto_location(self, lat: float, lon: float, abs_alt_m: float, yaw_deg: float) -> None:
        await self._action.goto_location(lat, lon, abs_alt_m, yaw_deg)

    async def flight_mode(self) -> str:
        raw = await self._telemetry.flight_mode()
        return getattr(raw, "name", str(raw))

    async def position(self) -> Position:
        raw = await self._telemetry.position()
        return Position(
            latitude_deg=raw.latitude_deg,
            longitude_deg=raw.longitude_deg,
            absolute_altitude_m=raw.absolute_altitude_m,
            relative_altitude_m=raw.relative_altitude_m,
        )

    async def land(self) -> None:
        await self._action.land()

    async def return_to_launch(self) -> None:
        await self._action.return_to_launch()

    async def close(self) -> None:
        self._mavsdk_instance = None
        self._system = None


# ===================================================================== #
#  3) Factory - the one function main.py calls
# ===================================================================== #
def create_drone(settings: Settings) -> BaseDrone:
    """Return a MockDrone or a RealDrone depending on DRONE_MODE in .env.

    This is the switch you asked for: one line in .env, nothing else changes.
    """
    if settings.drone_mode == MODE_MOCK:
        return MockDrone(settings)
    print("Real drone mode: MAVSDK will try to reach", settings.drone_connection, flush=True)
    return RealDrone(settings)
