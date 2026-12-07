"""
mission.py
==========
The flight engine, shared by the command line (`main.py`) and the web app
(`webapp.py`).

Nothing here prints. Every interesting moment is handed to an `emit` function
as a small dictionary, so the same flight can be shown in a terminal or in a
browser:

    {"kind": "section", "text": "TAKEOFF"}
    {"kind": "status",  "state": "flying", "message": "..."}
    {"kind": "waypoint", "index": 1, "total": 4, "name": "North field", ...}
    {"kind": "position", "latitude": ..., "remaining_m": 12.4, ...}
    {"kind": "photo",   "filename": "20261016_...png", ...}
    {"kind": "sighting", "species": "Common oak (Quercus robur)", ...}
    {"kind": "summary", "findings": [...], "failures": [...]}

`main.py` turns those events into the familiar terminal output; `webapp.py`
streams them straight to the browser.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path

from camera import CameraError, MockCamera, create_camera
from config import END_RTL, Settings
from drone import (
    DroneError,
    Position,
    create_drone,
    wait_until_arrived,
    wait_until_hovering,
    wait_until_landed,
)
from storage import SightingStore, SupabaseSetupError
from vision import PlantAnimalIdentifier, VisionError

Event = dict


class MissionCancelled(Exception):
    """Raised when the pilot presses Stop in the middle of a flight."""


def _ignore(event: Event) -> None:
    """Default emitter: used by tests and by anything that only wants the result."""


@dataclass
class MissionResult:
    """What happened during one flight."""

    ok: bool
    findings: list[dict] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    cancelled: bool = False


# ===================================================================== #
#  The mission
# ===================================================================== #
class Mission:
    """One flight: connect, take off, visit each waypoint, land."""

    def __init__(
        self,
        settings: Settings,
        emit=None,
        should_stop=None,
    ) -> None:
        self.settings = settings
        self._emit = emit or _ignore
        self._should_stop = should_stop or (lambda: False)

    # --------------------------------------------------------------- #
    #  Event helpers
    # --------------------------------------------------------------- #
    def emit(self, kind: str, text: str | None = None, **data) -> None:
        event: Event = {"kind": kind}
        if text is not None:
            event["text"] = text
        event.update(data)
        try:
            self._emit(event)
        except Exception:  # noqa: BLE001 - a broken UI must never crash the flight
            pass

    def _section(self, text: str) -> None:
        self.emit("section", text)

    def _step(self, text: str) -> None:
        self.emit("step", text)

    def _log(self, text: str) -> None:
        self.emit("log", text)

    def _warn(self, text: str) -> None:
        self.emit("warn", text)

    def _check_stop(self) -> None:
        if self._should_stop():
            raise MissionCancelled("Stopped by the user.")

    @property
    def stopped(self) -> bool:
        return bool(self._should_stop())

    # --------------------------------------------------------------- #
    #  The flight
    # --------------------------------------------------------------- #
    async def run(self) -> MissionResult:
        settings = self.settings
        drone = create_drone(settings)
        camera = create_camera(settings)
        # Simulator only never creates the Gemini or Supabase clients at all.
        identifier = None if settings.sim_only else PlantAnimalIdentifier(settings)
        store = None if settings.sim_only else SightingStore(settings)

        findings: list[dict] = []
        failures: list[str] = []
        airborne = False
        cancelled = False
        aborted: str | None = None

        try:
            self._section("CONNECTING")
            self.emit("status", state="connecting", message="Connecting to the drone")
            await drone.connect()
            await drone.wait_until_ready()

            self._check_stop()
            self._section("TAKEOFF")
            self.emit("status", state="taking off", message="Arming and taking off")
            await drone.arm_and_takeoff()
            airborne = True
            home = await drone.current_position()
            self.emit(
                "status",
                state="flying",
                message="Airborne",
                latitude=home.latitude_deg,
                longitude=home.longitude_deg,
                altitude_m=home.relative_altitude_m,
            )

            total = len(settings.waypoints)
            for index, (latitude, longitude, height, name) in enumerate(
                settings.waypoints, start=1
            ):
                self._check_stop()

                self._section(f"WAYPOINT {index}/{total} - {name}")
                self.emit(
                    "waypoint",
                    index=index,
                    total=total,
                    name=name,
                    latitude=latitude,
                    longitude=longitude,
                    height=height,
                    state="heading",
                )
                self._log(
                    f"  target: {latitude:.6f}, {longitude:.6f} "
                    f"({height:g} m above takeoff)"
                )
                await drone.goto(latitude, longitude, height)
                position: Position = await wait_until_arrived(
                    drone,
                    latitude,
                    longitude,
                    name,
                    should_stop=self._should_stop,
                    on_position=lambda pos, remaining: self.emit(
                        "position",
                        latitude=pos.latitude_deg,
                        longitude=pos.longitude_deg,
                        absolute_altitude_m=pos.absolute_altitude_m,
                        relative_altitude_m=pos.relative_altitude_m,
                        remaining_m=round(remaining, 1),
                        target=name,
                        index=index,
                        total=total,
                    ),
                )
                self._log(
                    f"  arrived at {position.latitude_deg:.6f}, "
                    f"{position.longitude_deg:.6f}"
                )
                self.emit(
                    "waypoint",
                    index=index,
                    total=total,
                    name=name,
                    latitude=position.latitude_deg,
                    longitude=position.longitude_deg,
                    height=height,
                    state="arrived",
                )
                # Stop pressed on the way here: land without spending a photo or
                # a Gemini request on a waypoint we no longer need.
                self._check_stop()

                # --- 1. take the photo ---------------------------------
                try:
                    photo = await camera.capture(index - 1, name)
                    self._log(
                        f"  captured {photo.path.name} ({photo.size_kb():.0f} KB)"
                    )
                    self.emit(
                        "photo",
                        filename=photo.path.name,
                        path=str(photo.path),
                        waypoint=name,
                        index=index,
                        total=total,
                    )
                except CameraError as exc:
                    failures.append(f"waypoint {index} ({name}): camera problem - {exc}")
                    self._warn(str(exc))
                    continue

                if settings.sim_only:
                    finding = {
                        "waypoint": name,
                        "species": "Not identified",
                        "category": "none",
                        "description": (
                            "Simulator only - Gemini and Supabase were not used."
                        ),
                        "latitude": position.latitude_deg,
                        "longitude": position.longitude_deg,
                        "photo": str(photo.path),
                        "url": "",
                    }
                    findings.append(finding)
                    self.emit("finding", **finding)
                    self.emit(
                        "sighting",
                        waypoint=name,
                        index=index,
                        total=total,
                        species=finding["species"],
                        category=finding["category"],
                        description=finding["description"],
                        latitude=position.latitude_deg,
                        longitude=position.longitude_deg,
                        altitude_m=round(position.absolute_altitude_m, 2),
                        photo_url="",
                        filename=photo.path.name,
                    )
                    continue

                # --- 2. upload it to Supabase --------------------------
                # The supabase client is synchronous, so it runs in a worker
                # thread. `to_thread` keeps the drone's flight loop responsive.
                try:
                    photo_url = await asyncio.to_thread(
                        store.upload_photo, photo.path, photo.mime_type, name
                    )
                except SupabaseSetupError as exc:
                    failures.append(f"waypoint {index} ({name}): upload failed - {exc}")
                    self._warn(str(exc))
                    photo_url = ""

                # --- 3. ask Gemini what it sees ------------------------
                try:
                    sighting = await asyncio.to_thread(
                        identifier.identify, photo.path, photo.mime_type
                    )
                    self._log(
                        f"  [gemini] {sighting.category}: {sighting.species_name} - "
                        f"{sighting.description}"
                    )
                    self.emit(
                        "sighting",
                        waypoint=name,
                        index=index,
                        total=total,
                        species=sighting.species_name,
                        category=sighting.category,
                        description=sighting.description,
                        latitude=position.latitude_deg,
                        longitude=position.longitude_deg,
                        altitude_m=round(position.absolute_altitude_m, 2),
                        photo_url=photo_url,
                        filename=photo.path.name,
                    )
                except VisionError as exc:
                    failures.append(
                        f"waypoint {index} ({name}): identification failed - {exc}"
                    )
                    self._warn(str(exc))
                    continue

                # --- 4. save the row in the sightings table ------------
                try:
                    await asyncio.to_thread(
                        store.save_sighting, sighting, photo_url, position, photo.path, name
                    )
                except SupabaseSetupError as exc:
                    failures.append(
                        f"waypoint {index} ({name}): database insert failed - {exc}"
                    )
                    self._warn(str(exc))

                finding = {
                    "waypoint": name,
                    "species": sighting.species_name,
                    "category": sighting.category,
                    "description": sighting.description,
                    "latitude": position.latitude_deg,
                    "longitude": position.longitude_deg,
                    "photo": str(photo.path),
                    "url": photo_url,
                }
                findings.append(finding)
                self.emit("finding", **finding)

            self._check_stop()

            # --- the flight home -----------------------------------
            # RTL flies the aircraft back to where it took off and lands it
            # there, which is how a survey should finish. "land" is for tight
            # spaces where flying home is not an option.
            if settings.mission_end == END_RTL:
                self._section("RETURN TO LAUNCH")
                self.emit("status", state="returning", message="Returning to launch")
                self._log("  flying back to the takeoff point, then landing there.")
                await drone.return_to_launch()
                await wait_until_landed(
                    drone,
                    on_position=lambda pos: self.emit(
                        "position",
                        latitude=pos.latitude_deg,
                        longitude=pos.longitude_deg,
                        absolute_altitude_m=pos.absolute_altitude_m,
                        relative_altitude_m=pos.relative_altitude_m,
                        remaining_m=None,
                        target="Launch point",
                    ),
                )
                airborne = False
                self._log("  landed back at the launch point.")
            else:
                self._section("LANDING")
                self.emit("status", state="landing", message="Landing here")
                await drone.land()
                await wait_until_landed(
                    drone,
                    on_position=lambda pos: self.emit(
                        "position",
                        latitude=pos.latitude_deg,
                        longitude=pos.longitude_deg,
                        absolute_altitude_m=pos.absolute_altitude_m,
                        relative_altitude_m=pos.relative_altitude_m,
                        remaining_m=None,
                        target="Landing",
                    ),
                )
                airborne = False
                self._log("  on the ground.")

        except MissionCancelled:
            cancelled = True
            self._warn("Stopped by the user. Landing safely before stopping.")
        except KeyboardInterrupt:
            cancelled = True
            self._warn("Interrupted. Landing safely before stopping.")
        except (DroneError, CameraError) as exc:
            # A stop requested while flying surfaces as a DroneError from the
            # "wait until arrived" loop; report it as a cancellation, not a fault.
            if self._should_stop():
                cancelled = True
                self._warn("Stopped by the user. Landing safely before stopping.")
            else:
                aborted = str(exc)
                self._warn(f"Mission stopped: {exc}")
        finally:
            # Whatever happened above, bring the drone down and close everything.
            # During a normal flight this is already done; on a stop or an error
            # it is the safe way out: set down where we are, then disconnect.
            if airborne:
                self._section("LANDING")
                self.emit("status", state="landing", message="Landing")
                try:
                    # Stop the forward motion before going down. Coming to a
                    # halt first is what makes "land here" land *here*: at
                    # cruise speed the aircraft drifts tens of metres during
                    # the seconds the descent takes.
                    try:
                        await drone.hold()
                        # The brake takes a moment to bite; wait for it, or the
                        # descent starts while still travelling at cruise speed.
                        await wait_until_hovering(drone)
                    except Exception as exc:  # noqa: BLE001 - braking is optional
                        self._log(f"  (could not brake before landing: {exc})")
                    await drone.land()
                    await wait_until_landed(
                        drone,
                        on_position=lambda pos: self.emit(
                            "position",
                            latitude=pos.latitude_deg,
                            longitude=pos.longitude_deg,
                            absolute_altitude_m=pos.absolute_altitude_m,
                            relative_altitude_m=pos.relative_altitude_m,
                            remaining_m=None,
                            target="Landing",
                        ),
                    )
                    self._log("  on the ground.")
                except Exception as exc:  # noqa: BLE001
                    self._warn(
                        f"Could not land automatically ({exc}).\n"
                        "   If this is a real drone, land it manually (RC transmitter or "
                        "QGroundControl) straight away."
                    )
            else:
                self._section("LANDING")
                self._log("  already on the ground, nothing to land.")
            try:
                await drone.close()
            except Exception as exc:  # noqa: BLE001 - closing must never hide the result
                self._log(f"  (closing the drone connection reported: {exc})")
            if identifier is not None:
                identifier.close()

        self.emit(
            "summary",
            findings=findings,
            failures=failures,
            cancelled=cancelled,
            aborted=aborted,
            photo_dir=str(Path(settings.photo_dir).resolve()),
            dry_run=settings.dry_run,
            sim_only=settings.sim_only,
            mock=settings.is_mock,
            mission_end=settings.mission_end,
        )
        ok = not failures and not cancelled and aborted is None
        return MissionResult(
            ok=ok,
            findings=findings,
            failures=failures,
            cancelled=cancelled,
        )


async def run_mission(
    settings: Settings,
    emit=None,
    should_stop=None,
) -> MissionResult:
    """Convenience wrapper: fly one mission and return the result."""
    return await Mission(settings, emit=emit, should_stop=should_stop).run()


# ===================================================================== #
#  `python main.py --check`, also used by the web app's Setup tab
# ===================================================================== #
async def run_checks(settings: Settings, emit=None) -> list[tuple[str, bool, str]]:
    """Try every external piece and report pass/fail with friendly advice."""
    push = emit or _ignore

    def send(kind: str, text: str | None = None, **data) -> None:
        event: Event = {"kind": kind}
        if text is not None:
            event["text"] = text
        event.update(data)
        try:
            push(event)
        except Exception:  # noqa: BLE001
            pass

    results: list[tuple[str, bool, str]] = []

    def record(name: str, ok: bool, detail: str) -> None:
        results.append((name, ok, detail))
        send("check", name=name, ok=ok, detail=detail)

    send("status", state="checking", message="Testing the setup")

    # ---- 1. the drone -------------------------------------------------
    send("step", "Drone connection")
    drone = None
    try:
        drone = create_drone(settings)
        await drone.connect()
        if settings.is_mock:
            record("Drone (mock)", True, "mock drone is always available")
        else:
            await drone.wait_until_ready(timeout_s=30)
            position = await drone.current_position()
            record(
                "Drone (real)",
                True,
                f"GPS {position.latitude_deg:.5f}, {position.longitude_deg:.5f}, "
                f"{position.relative_altitude_m:.1f} m up",
            )
    except (DroneError, CameraError) as exc:
        record("Drone", False, str(exc))
    finally:
        if drone is not None:
            await drone.close()

    # ---- 2. Camera ----------------------------------------------------
    send("step", "Camera")
    try:
        camera = create_camera(settings)
        if settings.is_mock:
            samples = camera._sample_photos() if isinstance(camera, MockCamera) else []
            detail = (
                f"will reuse {len(samples)} photo(s) from sample_photos/"
                if samples
                else "will draw test photos in Python (no camera needed)"
            )
        else:
            detail = "real camera command is configured"
        record("Camera", True, detail)
    except CameraError as exc:
        record("Camera", False, str(exc))

    if settings.sim_only:
        record("Gemini", True, "not used - simulator only")
        record("Supabase", True, "not used - simulator only")
        send(
            "checks_done",
            results=[
                {"name": name, "ok": ok, "detail": detail}
                for name, ok, detail in results
            ],
            everything_ok=all(ok for _, ok, _ in results),
        )
        return results

    # ---- 3 + 4. Gemini, checked with one real photo --------------------
    # The photo pipeline proves the key, the model AND the JSON parsing in a
    # single request. The free tier only allows a small number of requests per
    # day, so a separate text ping would waste one on every check.
    send("step", "Gemini API key, model and photo pipeline")
    identifier = PlantAnimalIdentifier(settings)
    try:
        test_camera = MockCamera(settings, Path(settings.photo_dir))
        test_photo = await test_camera.capture(99, "self test")
        test_sighting = await asyncio.to_thread(
            identifier.identify, test_photo.path, test_photo.mime_type
        )
        model_used = identifier.active_model
        note = (
            ""
            if model_used == settings.gemini_model
            else f" (fallback from {settings.gemini_model})"
        )
        record("Gemini", True, f"{model_used} answered{note}")
        record(
            "Photo pipeline",
            True,
            f"{test_photo.path.name} -> {test_sighting.category}: "
            f"{test_sighting.species_name}",
        )
    except VisionError as exc:
        # The photo call failed. A text-only ping tells us whether the key works
        # at all, which is worth the extra request when something is broken.
        record("Photo pipeline", False, str(exc))
        try:
            identifier.ping()
            record("Gemini", True, "the key works, so the failure is about the photo")
        except Exception as ping_exc:  # noqa: BLE001
            record("Gemini", False, identifier.friendly_error(ping_exc))
    except CameraError as exc:
        record("Photo pipeline", False, str(exc))
        record("Gemini", False, "not tested, the camera step failed first")
    finally:
        identifier.close()

    # ---- 5. Supabase --------------------------------------------------
    send("step", "Supabase bucket and table")
    store = SightingStore(settings)
    try:
        store.check_bucket()
        record(
            "Supabase storage",
            True,
            f"bucket '{settings.supabase_bucket}' is reachable",
        )
    except SupabaseSetupError as exc:
        record("Supabase storage", False, str(exc))
    try:
        store.check_table()
        record(
            "Supabase table",
            True,
            f"table '{settings.supabase_table}' is reachable",
        )
    except SupabaseSetupError as exc:
        record("Supabase table", False, str(exc))

    send(
        "checks_done",
        results=[
            {"name": name, "ok": ok, "detail": detail} for name, ok, detail in results
        ],
        everything_ok=all(ok for _, ok, _ in results),
    )
    return results
