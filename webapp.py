"""
webapp.py
=========
A friendly face for the drone: start it from a browser, watch the map, read the
photos, browse everything already stored.

    python webapp.py            open http://127.0.0.1:8000 in your browser
    python webapp.py --lan      also reachable from your phone on the same Wi-Fi

It is a thin shell around `mission.py` - the same flight code the command line
uses - so there is only one mission implementation to trust.

Security note: this page can fly a drone, so by default it only listens on this
computer (127.0.0.1) and asks for no key. `--lan` shares the **phone lens only**,
and only with the key printed at startup (`LENS_TOKEN` in `.env`). Flying the
drone, changing settings and reading stored photos stay on this computer.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import json
import os
import queue
import secrets
import shutil
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path

from dotenv import load_dotenv
from flask import (
    Flask,
    Response,
    abort,
    jsonify,
    request,
    send_file,
    send_from_directory,
)

import access
import outbox
import sim
import update
from config import MODE_MOCK, MODE_REAL, ConfigError, Settings, set_env_value
from lens import LensError, lens, model_file
from mission import run_checks, run_mission
from paths import APP_DIR, BUNDLE_DIR, ENV_EXAMPLE, ENV_FILE, SAMPLE_PHOTOS, WEBUI_DIR
from storage import SightingStore, SupabaseSetupError

# The page travels inside the .exe; .env and photos live next to it.
UI_DIR = WEBUI_DIR
ENV_PATH = ENV_FILE

app = Flask(__name__, static_folder=None)
app.config["JSON_SORT_KEYS"] = False
# Phone photos arrive as base64 JSON. A generous ceiling still stops a stray
# upload from filling memory; lens.py enforces the real 8 MB limit.
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024

# ===================================================================== #
#  Who may open this (see access.py)
# ===================================================================== #
@app.before_request
def _guard():
    """Loopback is trusted; a phone needs the key, and only gets the lens."""
    return access.guard()


@app.after_request
def _secure_headers(response):
    return access.security_headers(response, request.path)


# ===================================================================== #
#  Keeping every connected browser in sync
# ===================================================================== #
class Hub:
    """Holds the current mission state and fans events out to open browsers."""

    HISTORY = 400

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: list[queue.Queue] = []
        self._history: list[dict] = []
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._job = ""
        self._settings: Settings | None = None
        self.state: dict = {
            "running": False,
            "job": "",
            "status": "idle",
            "message": "Ready when you are",
            "mode": None,
            "connection": None,
            "sim_only": False,
            "started_at": None,
            "index": None,
            "total": None,
            "waypoint": None,
            "position": None,
            "findings": [],
            "failures": [],
            "checks": [],
            "last_error": None,
        }

    # ---- subscriptions ------------------------------------------------ #
    def subscribe(self) -> queue.Queue:
        channel: queue.Queue = queue.Queue(maxsize=2000)
        with self._lock:
            self._subscribers.append(channel)
        return channel

    def unsubscribe(self, channel: queue.Queue) -> None:
        with self._lock:
            if channel in self._subscribers:
                self._subscribers.remove(channel)

    def snapshot(self) -> dict:
        with self._lock:
            return {"state": dict(self.state), "events": list(self._history[-80:])}

    # ---- publishing --------------------------------------------------- #
    def publish(self, event: dict) -> None:
        event = _json_safe(event)
        with self._lock:
            self._apply(event)
            self._history.append(event)
            if len(self._history) > self.HISTORY:
                del self._history[: len(self._history) - self.HISTORY]
            subscribers = list(self._subscribers)
        for channel in subscribers:
            try:
                channel.put_nowait(event)
            except queue.Full:
                pass

    def _apply(self, event: dict) -> None:
        """Fold one event into the snapshot a freshly opened page receives."""
        kind = event.get("kind")
        if kind == "status":
            self.state["status"] = event.get("state", self.state["status"])
            if event.get("message"):
                self.state["message"] = event["message"]
            if event.get("latitude") is not None:
                self.state["position"] = {
                    "latitude": event["latitude"],
                    "longitude": event.get("longitude"),
                    "relative_altitude_m": event.get("altitude_m"),
                }
        elif kind == "waypoint":
            self.state["index"] = event.get("index")
            self.state["total"] = event.get("total")
            self.state["waypoint"] = event.get("name")
        elif kind == "position":
            self.state["position"] = {
                key: event.get(key)
                for key in (
                    "latitude",
                    "longitude",
                    "relative_altitude_m",
                    "absolute_altitude_m",
                    "remaining_m",
                )
            }
            self.state["position"]["target"] = event.get("target")
            self.state["status"] = "flying"
        elif kind == "sighting":
            self.state["findings"].append(
                {
                    "waypoint": event.get("waypoint"),
                    "species": event.get("species"),
                    "category": event.get("category"),
                    "description": event.get("description"),
                    "latitude": event.get("latitude"),
                    "longitude": event.get("longitude"),
                    "photo_url": event.get("photo_url"),
                    "filename": event.get("filename"),
                }
            )
        elif kind == "summary":
            self.state["failures"] = event.get("failures", [])
            self.state["status"] = "finished"
            self.state["message"] = (
                "Stopped by you"
                if event.get("cancelled")
                else "Mission complete"
                if not event.get("failures")
                else "Mission finished with problems"
            )
        elif kind == "check":
            self.state["checks"].append(
                {
                    "name": event.get("name"),
                    "ok": event.get("ok"),
                    "detail": event.get("detail"),
                }
            )
        elif kind == "checks_done":
            self.state["status"] = "idle"
            self.state["message"] = (
                "Everything is ready"
                if event.get("everything_ok")
                else "Some checks need attention"
            )
        elif kind == "error":
            self.state["last_error"] = event.get("text")

    def start(self, job: str, settings: Settings) -> bool:
        """Begin a mission/check run. False if one is already going."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._stop.clear()
            self._job = job
            self._settings = settings
            self.state.update(
                running=True,
                job=job,
                status="starting",
                message=(
                    "Starting"
                    if job == "mission"
                    else "Moving the drone"
                    if job == "move"
                    else "Running checks"
                ),
                mode=settings.drone_mode,
                connection=settings.drone_connection,
                sim_only=settings.sim_only,
                started_at=time.time(),
                index=None,
                total=len(settings.waypoints) if job == "mission" else None,
                waypoint=None,
                position=None,
                findings=[],
                failures=[],
                checks=[],
                last_error=None,
            )
            self._history = []
            self._thread = threading.Thread(target=self._run, daemon=True)
            thread = self._thread
        thread.start()
        return True

    def request_stop(self) -> bool:
        with self._lock:
            alive = self._thread is not None and self._thread.is_alive()
            job = self._job
        # Only a flight can be stopped; a setup test is brief and harmless.
        if not alive or job != "mission":
            return False
        self._stop.set()
        self.publish(
            {
                "kind": "warn",
                "text": "Stop requested - finishing the current step, then landing.",
            }
        )
        return True

    @property
    def stop_requested(self) -> bool:
        return self._stop.is_set()

    # ---- the worker --------------------------------------------------- #
    def _run(self) -> None:
        settings = self._settings
        if settings is None:
            self.publish({"kind": "error", "text": "No settings were prepared for this run."})
            with self._lock:
                self.state["running"] = False
                self.state["job"] = ""
            return
        tee = _StdoutTee(sys.stdout, self.publish)
        sys.stdout = tee  # type: ignore[assignment]
        try:
            if self._job == "mission":
                asyncio.run(
                    run_mission(
                        settings,
                        emit=self.publish,
                        # A lambda, not the property: the value must be checked
                        # each time the mission looks, not captured once here.
                        should_stop=lambda: self.stop_requested,
                    )
                )
            elif self._job == "move":
                self._move_drone(settings)
            else:
                asyncio.run(run_checks(settings, emit=self.publish))
        except Exception as exc:  # noqa: BLE001 - never leave the UI spinning
            self.publish({"kind": "error", "text": f"{type(exc).__name__}: {exc}"})
            self.publish({"kind": "status", "state": "idle", "message": "Something failed"})
        finally:
            tee.flush()
            sys.stdout = tee.original
            with self._lock:
                self.state["running"] = False
                self.state["job"] = ""
            self.publish({"kind": "finished", "ok": self.state["last_error"] is None})


    # ---- moving the simulator ------------------------------------------ #
    def _move_drone(self, settings: Settings) -> None:
        """Start the simulator again so the drone stands at the first waypoint."""
        latitude, longitude, _height, name = settings.waypoints[0]
        self.publish(
            {"kind": "status", "state": "moving", "message": f"Moving the drone to {name}"}
        )
        try:
            sim.move_to(
                latitude,
                longitude,
                log=lambda text: self.publish({"kind": "log", "text": text}),
            )
        except sim.SimulatorError as exc:
            self.publish({"kind": "error", "text": str(exc)})
            return
        self.publish(
            {"kind": "log", "text": f"  the drone is at {name}. Press Start mission."}
        )
        self.publish(
            {"kind": "status", "state": "idle", "message": f"Drone is at {name}"}
        )


class _StdoutTee:
    """Pass text through to the terminal and also push each line to the browser.

    The drone, Gemini and Supabase modules already print helpful progress lines;
    this way those same lines show up in the web console without rewriting them.
    """

    def __init__(self, stream, publish) -> None:
        self.original = stream
        self.publish = publish
        # One buffer per thread: Gemini and Supabase print from worker threads
        # while the mission prints from its own, and sharing one buffer makes
        # half-lines from different threads collide.
        self._buffers: dict[int, str] = {}
        self._lock = threading.Lock()
        self.encoding = getattr(stream, "encoding", "utf-8")
        self.errors = getattr(stream, "errors", "replace")

    def write(self, text: str) -> int:
        try:
            self.original.write(text)
        except Exception:  # noqa: BLE001
            pass
        ident = threading.get_ident()
        lines: list[str] = []
        with self._lock:
            buffer = self._buffers.get(ident, "") + text
            while "\n" in buffer:
                line, buffer = buffer.split("\n", 1)
                line = line.rstrip("\r")
                if line.strip():
                    lines.append(line)
            self._buffers[ident] = buffer
        for line in lines:
            self.publish({"kind": "log", "text": line})
        return len(text)

    def flush(self) -> None:
        try:
            self.original.flush()
        except Exception:  # noqa: BLE001
            pass
        with self._lock:
            pending = [buffer.strip() for buffer in self._buffers.values() if buffer.strip()]
            self._buffers.clear()
        for line in pending:
            self.publish({"kind": "log", "text": line})

    def isatty(self) -> bool:
        return False

    def fileno(self) -> int:
        return self.original.fileno()

    def writable(self) -> bool:
        return True


hub = Hub()


def _json_safe(value):
    """Make sure every event can be turned into JSON for the browser."""
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


# ===================================================================== #
#  Settings helpers
# ===================================================================== #
def _fresh_settings() -> Settings:
    """Read .env again, so edits saved from the Settings tab take effect at once."""
    load_dotenv(ENV_PATH, override=True)
    return Settings.from_env()


def _settings_from_request(data: dict) -> Settings:
    """Start from .env, then apply whatever the browser asked for."""
    settings = _fresh_settings()

    mode = (data.get("mode") or settings.drone_mode).strip().lower()
    if mode not in {MODE_MOCK, MODE_REAL}:
        raise ConfigError("Mode must be 'mock' or 'real'.")
    settings.drone_mode = mode

    connection = (data.get("connection") or settings.drone_connection).strip()
    if connection:
        settings.drone_connection = connection

    if data.get("dry_run") is not None:
        settings.dry_run = bool(data["dry_run"])

    if data.get("sim_only") is not None:
        settings.sim_only = bool(data["sim_only"])

    if data.get("takeoff_altitude_m") not in (None, ""):
        try:
            altitude = float(data["takeoff_altitude_m"])
        except (TypeError, ValueError) as exc:
            raise ConfigError("Takeoff height must be a number of metres.") from exc
        if not 0 < altitude <= 400:
            raise ConfigError("Takeoff height should be between 1 and 400 metres.")
        settings.takeoff_altitude_m = altitude

    waypoints = data.get("waypoints")
    if waypoints:
        settings.waypoints = _parse_waypoint_payload(waypoints)
    settings.validate_sim_only()
    return settings


def _parse_waypoint_payload(waypoints) -> list[tuple[float, float, float, str]]:
    if not isinstance(waypoints, list) or not waypoints:
        raise ConfigError("The route needs at least one waypoint.")
    parsed: list[tuple[float, float, float, str]] = []
    for index, item in enumerate(waypoints, start=1):
        if not isinstance(item, dict):
            raise ConfigError(f"Waypoint {index} is not in the right shape.")
        try:
            latitude = float(item["lat"])
            longitude = float(item["lon"])
            height = float(item.get("height", 15))
        except (KeyError, TypeError, ValueError) as exc:
            raise ConfigError(
                f"Waypoint {index} needs numeric latitude, longitude and height."
            ) from exc
        if not -90 <= latitude <= 90 or not -180 <= longitude <= 180:
            raise ConfigError(f"Waypoint {index} has coordinates outside the world.")
        name = str(item.get("name") or f"Waypoint {index}").strip()
        # .env is line-based and comma/semicolon separated, so keep names plain.
        name = name.replace(",", " ").replace(";", " ").replace("#", " ").replace("\n", " ")
        if not name:
            name = f"Waypoint {index}"
        parsed.append((latitude, longitude, height, name[:60]))
    return parsed


def _serialise_waypoints(waypoints) -> str:
    return ";".join(
        f"{lat:.6f},{lon:.6f},{height:g},{name}"
        for lat, lon, height, name in waypoints
    )


def _update_env(updates: dict[str, str]) -> None:
    """Replace (or append) simple KEY=value lines in .env, keeping the rest."""
    lines = ENV_PATH.read_text(encoding="utf-8").splitlines() if ENV_PATH.exists() else []
    remaining = dict(updates)
    for position, line in enumerate(lines):
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key = stripped.split("=", 1)[0].strip()
        if key in remaining:
            lines[position] = f"{key}={remaining.pop(key)}"
    if remaining:
        if lines and lines[-1].strip():
            lines.append("")
        lines.extend(f"{key}={value}" for key, value in remaining.items())
    ENV_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _public_settings(settings: Settings) -> dict:
    return {
        "mode": settings.drone_mode,
        "connection": settings.drone_connection,
        "takeoff_altitude_m": settings.takeoff_altitude_m,
        "dry_run": settings.dry_run,
        "sim_only": settings.sim_only,
        "gemini_model": settings.gemini_model,
        "photo_dir": settings.photo_dir,
        "bucket": settings.supabase_bucket,
        "table": settings.supabase_table,
        "project": _project_ref(settings.supabase_url),
        "waypoints": [
            {"lat": lat, "lon": lon, "height": height, "name": name}
            for lat, lon, height, name in settings.waypoints
        ],
    }


def _project_ref(url: str) -> str:
    from urllib.parse import urlparse

    host = urlparse(url).hostname or ""
    return host.split(".")[0]


def _dashboard(settings: Settings, page: str) -> str:
    return f"https://supabase.com/dashboard/project/{_project_ref(settings.supabase_url)}/{page}"


# ===================================================================== #
#  Pages and assets
# ===================================================================== #
@app.get("/")
def index():
    return send_from_directory(UI_DIR, "index.html")


@app.get("/ui/<path:filename>")
def ui_asset(filename: str):
    response = send_from_directory(UI_DIR, filename)
    # Our own scripts change when the app is updated, and a stale copy in the
    # browser looks like "the fix did nothing". The vendored libraries are the
    # big files and never change, so they keep the default caching.
    if not filename.startswith("vendor/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


@app.get("/favicon.ico")
def favicon():
    return Response(status=204)


@app.get("/lens")
def lens_page():
    """The phone page: camera at the top, the answer underneath."""
    return send_from_directory(UI_DIR, "lens.html")


@app.get("/lens-model/<model_id>/<path:filename>")
def lens_model_file(model_id: str, filename: str):
    """Serve a model's files from this computer instead of Google.

    The first time a link is used its files are copied into `lens_models/`;
    after that the phone loads them from here, so recognising still works when
    the phone has no internet. Only a known model id and a plain file name can
    be asked for - nothing outside the cache folder is reachable.
    """
    path = model_file(model_id, filename)
    if path is None:
        abort(404)
    response = send_file(
        path,
        mimetype="application/json" if filename.endswith(".json") else "application/octet-stream",
        conditional=True,
    )
    # A model changes only when the team re-pastes the link, and nothing here
    # is secret, so the phone may keep it for a day.
    response.headers["Cache-Control"] = "public, max-age=86400"
    return response


@app.get("/api/health")
def health():
    return jsonify(ok=True, running=hub.state["running"], job=hub.state["job"])


@app.get("/api/state")
def state():
    return jsonify(hub.snapshot())


@app.get("/api/events")
def events():
    """Server-Sent Events: the browser keeps this open and gets live updates."""

    def stream():
        channel = hub.subscribe()
        try:
            yield _sse({"kind": "hello", **hub.snapshot()})
            while True:
                try:
                    event = channel.get(timeout=15)
                    yield _sse(event)
                except queue.Empty:
                    yield ": keep-alive\n\n"
        finally:
            hub.unsubscribe(channel)

    return Response(
        stream(),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


def _sse(event: dict) -> str:
    return f"data: {json.dumps(event)}\n\n"


# ===================================================================== #
#  Mission control
# ===================================================================== #
@app.post("/api/mission/start")
def start_mission():
    data = request.get_json(silent=True) or {}
    try:
        settings = _settings_from_request(data)
    except ConfigError as exc:
        return jsonify(error=str(exc)), 400

    if not hub.start("mission", settings):
        return jsonify(error="A mission is already running. Stop it first."), 409

    label = "simulator only" if settings.sim_only else f"{settings.drone_mode} mode"
    hub.publish(
        {
            "kind": "status",
            "state": "starting",
            "message": f"Starting mission ({label})",
        }
    )
    return jsonify(ok=True, mode=settings.drone_mode, waypoints=len(settings.waypoints))


@app.post("/api/mission/stop")
def stop_mission():
    if not hub.request_stop():
        return jsonify(error="Nothing is flying right now."), 409
    return jsonify(ok=True, message="Landing as soon as the current step finishes.")


@app.post("/api/sim/move")
def move_simulator():
    """Put the simulator's drone at the first waypoint instead of flying there."""
    data = request.get_json(silent=True) or {}
    try:
        settings = _settings_from_request(data)
    except ConfigError as exc:
        return jsonify(error=str(exc)), 400

    if not settings.sim_only:
        return jsonify(error="Switch on Simulator only to move the simulator drone."), 400
    reason = sim.unsupported_reason()
    if reason:
        return jsonify(error=reason), 400

    latitude, longitude, _height, name = settings.waypoints[0]
    if not hub.start("move", settings):
        return jsonify(error="Something is already running. Wait for it to finish."), 409
    return jsonify(ok=True, latitude=latitude, longitude=longitude, name=name)


@app.post("/api/checks")
def start_checks():
    data = request.get_json(silent=True) or {}
    try:
        settings = _settings_from_request(data)
    except ConfigError as exc:
        return jsonify(error=str(exc)), 400
    if not hub.start("checks", settings):
        return jsonify(error="A mission is already running."), 409
    return jsonify(ok=True)


# ===================================================================== #
#  Photos and the gallery
# ===================================================================== #
@app.get("/api/photo")
def photo():
    name = request.args.get("name", "")
    try:
        settings = _fresh_settings()
    except ConfigError as exc:
        return jsonify(error=str(exc)), 500
    folder = Path(settings.photo_dir).resolve()
    target = (folder / name).resolve()
    if folder not in target.parents or not target.is_file():
        abort(404)
    return send_file(target)


@app.get("/api/sightings")
def sightings():
    try:
        limit = max(1, min(int(request.args.get("limit", 60)), 200))
    except ValueError:
        limit = 60
    try:
        settings = _fresh_settings()
        rows = SightingStore(settings).list_sightings(limit)
    except ConfigError as exc:
        return jsonify(error=str(exc)), 500
    except SupabaseSetupError as exc:
        return jsonify(error=str(exc)), 502
    return jsonify(rows=rows, limit=limit, dashboard=_dashboard(settings, "editor"))


# ===================================================================== #
#  Settings tab
# ===================================================================== #
@app.get("/api/settings")
def get_settings():
    try:
        return jsonify(_public_settings(_fresh_settings()))
    except ConfigError as exc:
        return jsonify(error=str(exc)), 500


@app.post("/api/settings")
def save_settings():
    data = request.get_json(silent=True) or {}
    updates: dict[str, str] = {}
    try:
        if data.get("mode") in {MODE_MOCK, MODE_REAL}:
            updates["DRONE_MODE"] = data["mode"]
        if data.get("connection"):
            updates["DRONE_CONNECTION"] = str(data["connection"]).strip()
        if data.get("takeoff_altitude_m") not in (None, ""):
            updates["TAKEOFF_ALTITUDE_M"] = f"{float(data['takeoff_altitude_m']):g}"
        if data.get("dry_run") is not None:
            updates["DRY_RUN"] = "true" if data["dry_run"] else "false"
        if data.get("sim_only") is not None:
            updates["SIM_ONLY"] = "true" if data["sim_only"] else "false"
        if data.get("waypoints"):
            waypoints = _parse_waypoint_payload(data["waypoints"])
            updates["MISSION_WAYPOINTS"] = _serialise_waypoints(waypoints)
        if data.get("sim_only"):
            _settings_from_request(data)
    except (ConfigError, TypeError, ValueError) as exc:
        return jsonify(error=str(exc)), 400

    if not updates:
        return jsonify(error="Nothing to save."), 400
    try:
        _update_env(updates)
    except OSError as exc:
        return jsonify(error=f"Could not write .env: {exc}"), 500
    return jsonify(ok=True, saved=sorted(updates), settings=_public_settings(_fresh_settings()))


# ===================================================================== #
#  Phone lens (see lens.py)
# ===================================================================== #
def _lens_image(data: dict) -> bytes:
    """The photo from a lens request: base64 JSON, or a plain file upload."""
    upload = request.files.get("image")
    if upload is not None:
        return upload.read()

    raw = data.get("image")
    if not isinstance(raw, str):
        raise LensError("The page did not send a photo.")
    if raw.startswith("data:"):
        _, _, raw = raw.partition(",")
    try:
        return base64.b64decode(raw, validate=False)
    except (binascii.Error, ValueError) as exc:
        raise LensError("The photo arrived damaged. Take another one.") from exc


def _optional_float(value) -> float | None:
    if value is None or value == "":
        return None
    return float(value)


@app.get("/api/lens/info")
def lens_info():
    """Everything the page needs to explain itself before the first snap."""
    payload = {
        # Browsers hand a page the live camera and the GPS only on https or
        # localhost. The phone lens is plain http, so live_camera is False on a
        # phone and True when the same page is opened on this computer.
        "live_camera": request.is_secure,
        # On plain http a phone can still get the live view: hand it the https
        # address, and the certificate to install once before that link works
        # without a browser warning.
        **(
            {
                "https_url": f"{_https_base()}/lens{_key_suffix()}",
                "trust_url": f"/trust.crt{_key_suffix()}",
            }
            if _https_base() and not request.is_secure
            else {}
        ),
    }
    payload["pending"] = outbox.pending_count()
    try:
        payload.update(lens.info(_fresh_settings()))
    except ConfigError as exc:
        payload.update(key_set=False, error=str(exc))
    return jsonify(payload)


@app.get("/trust.crt")
def trust_certificate_file():
    """The certificate a phone installs once, so the https link is trusted.

    Only the public authority is served - never its key - so this cannot be
    used to imitate anything: it just teaches the phone to trust the https
    address this app prints.
    """
    import certificate

    path = certificate.trust_certificate()
    if not path.is_file():
        return jsonify(error="Start the app once with --https to make it."), 404
    # Read it once: a handle left open on Windows keeps the file locked, and
    # this file is a few kilobytes.
    response = Response(path.read_bytes(), mimetype="application/x-x509-ca-cert")
    response.headers["Content-Disposition"] = 'attachment; filename="drone-survey-ca.crt"'
    response.headers["Cache-Control"] = "no-store"
    return response


@app.post("/api/lens/model")
def lens_set_model():
    """Check a Teachable Machine link and remember it in .env.

    The check happens here so a mistyped link is caught on the computer, with
    the phone still in someone's pocket.
    """
    data = request.get_json(silent=True) or {}
    try:
        result = lens.set_model(str(data.get("url") or ""))
    except LensError as exc:
        return jsonify(error=exc.message), exc.status

    hub.publish(
        {"kind": "log", "text": f"[lens] model ready: {result['class_count']} classes"}
    )
    return jsonify(
        ok=True,
        model_url=result["model_url"],
        models=result.get("models") or [],
        labels=result["labels"],
        class_count=result["class_count"],
        image_size=result.get("image_size", 224),
    )


@app.post("/api/lens/save")
def lens_save():
    if access.too_many(request.remote_addr):
        return jsonify(error="Saving too fast. Wait a minute, then try again."), 429
    data = request.get_json(silent=True) or {}
    try:
        settings = _fresh_settings()
    except ConfigError as exc:
        return jsonify(error=str(exc)), 503

    position = data.get("position") or {}
    try:
        result = lens.save(
            settings,
            _lens_image(data),
            data.get("sighting") or {},
            latitude=_optional_float(position.get("latitude")),
            longitude=_optional_float(position.get("longitude")),
            altitude_m=_optional_float(position.get("altitude_m")),
        )
    except LensError as exc:
        return jsonify(error=exc.message), exc.status
    except (TypeError, ValueError) as exc:
        return jsonify(error=f"That position could not be read: {exc}"), 400

    sighting = data.get("sighting") or {}
    species = sighting.get("label") or sighting.get("species_name") or "the sighting"
    if result.get("queued"):
        hub.publish(
            {
                "kind": "log",
                "text": (
                    f"[lens] kept {species} on this computer; "
                    f"{result.get('pending', 1)} waiting to upload"
                ),
            }
        )
    else:
        hub.publish({"kind": "log", "text": f"[lens] saved {species} to the survey"})
    return jsonify(result)


# ===================================================================== #
#  App update (see update.py)
# ===================================================================== #
@app.get("/api/update")
def update_status():
    """What this copy is, and whether an update link is configured."""
    return jsonify(update.status())


@app.post("/api/update/check")
def update_check():
    """Ask the version file what the newest release is. Downloads nothing."""
    try:
        return jsonify(update.check())
    except update.UpdateError as exc:
        return jsonify(error=str(exc)), 400


@app.post("/api/update/apply")
def update_apply():
    """Install the newest version, if the version file really offers one.

    The check is repeated here instead of trusting the browser: the browser
    could otherwise ask this server to download anything it liked.
    """
    try:
        found = update.check()
    except update.UpdateError as exc:
        return jsonify(error=str(exc)), 400
    if not found.get("available"):
        return jsonify(error="This is already the newest version."), 409
    try:
        result = update.install(found)
    except update.UpdateError as exc:
        return jsonify(error=str(exc)), 400
    if result.get("script"):
        # The folders cannot be swapped while this .exe is running, so hand over
        # to the batch file and get out of its way.
        threading.Thread(target=_exit_after_update, daemon=True).start()
    return jsonify(result)


def _exit_after_update() -> None:
    time.sleep(1.5)
    os._exit(0)


# ===================================================================== #
#  Start the server
# ===================================================================== #
def _lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            return sock.getsockname()[0]
    except OSError:
        return "your-computer-ip"


def _bootstrap_user_files() -> None:
    """First run of the .exe: give the user an editable .env and photo folders."""
    try:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        if not ENV_PATH.exists() and ENV_EXAMPLE.exists():
            shutil.copyfile(ENV_EXAMPLE, ENV_PATH)
            print(f"  created     : {ENV_PATH} (add your keys there)", flush=True)
        (APP_DIR / "captured_photos").mkdir(exist_ok=True)
        if not SAMPLE_PHOTOS.exists():
            SAMPLE_PHOTOS.mkdir(exist_ok=True)
            readme = BUNDLE_DIR / "sample_photos" / "README.txt"
            if readme.exists():
                shutil.copyfile(readme, SAMPLE_PHOTOS / "README.txt")
    except OSError as exc:
        print(f"  could not prepare the app folder: {exc}", flush=True)


def _default_port() -> int:
    # A PORT of 0 (some launch environments set it) means "any free port" to the
    # operating system, which is not something anyone can type into a phone.
    from_env = os.getenv("PORT", "").strip()
    if from_env.isdigit() and 1 <= int(from_env) <= 65535:
        return int(from_env)
    return 8000


def _access_token() -> str:
    """The key a phone needs, made once and kept in .env.

    Written to `.env` rather than printed fresh each run, so the phone's cookie
    keeps working after a restart - and so the key is never guessed short.
    """
    existing = (os.getenv("LENS_TOKEN") or "").strip()
    if existing:
        return existing
    made = secrets.token_hex(16)
    try:
        set_env_value("LENS_TOKEN", made)
    except OSError as exc:
        print(f"  note: could not write LENS_TOKEN to .env ({exc}); it is this run only")
    os.environ["LENS_TOKEN"] = made
    return made


def _key_suffix() -> str:
    """`?k=...` for the printed lens address, or nothing if there is no key."""
    key = access.token()
    return f"?k={key}" if key else ""


_HTTPS = {"port": 0}


def _https_base() -> str:
    """`https://<lan ip>:<port>`, or "" when this run has no https listener."""
    port = _HTTPS["port"]
    if not port:
        return ""
    return f"https://{_lan_ip()}:{port}"


def _start_https(args, port: int, host: str) -> int:
    """Start the same pages over https in the background; 0 means it is off."""
    if not getattr(args, "https", False):
        return 0
    import certificate

    try:
        leaf, key = certificate.ensure()
    except Exception as exc:
        print(f"  note         : https is off - {exc}", flush=True)
        return 0
    https_port = port + 1
    _HTTPS["port"] = https_port
    threading.Thread(
        target=_serve_https, args=(host, https_port, leaf, key), daemon=True, name="https"
    ).start()
    return https_port


def _serve_https(host: str, port: int, leaf, key) -> None:
    """A second copy of the app with a certificate, for the phone's live camera."""
    import ssl

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(leaf), str(key))
    try:
        app.run(
            host=host,
            port=port,
            threaded=True,
            debug=False,
            use_reloader=False,
            ssl_context=context,
        )
    except OSError as exc:
        print(f"  note         : https on port {port} did not start ({exc})", flush=True)


# ===================================================================== #
#  Sightings saved without internet (see outbox.py)
# ===================================================================== #
OUTBOX_RETRY_S = 30
_outbox_started = False


def _start_outbox() -> None:
    """One retry thread for the whole app, started once."""
    global _outbox_started
    if _outbox_started:
        return
    _outbox_started = True
    threading.Thread(target=_outbox_loop, name="outbox", daemon=True).start()


def _outbox_loop() -> None:
    """Keep trying the waiting sightings until Supabase takes them."""
    last = ""
    while True:
        note = ""
        try:
            result = outbox.flush(_fresh_settings())
            if result["sent"]:
                note = f"saved {result['sent']} sighting(s) that were waiting"
            elif result["left"] and result["errors"]:
                note = (
                    f"{result['left']} sighting(s) still waiting: "
                    + str(result["errors"][0]).splitlines()[0]
                )
        except Exception as exc:  # noqa: BLE001 - the retry must never die
            note = f"will try again: {str(exc).splitlines()[0]}"
        if note and note != last:
            print(f"  [outbox] {note}", flush=True)
        last = note
        time.sleep(OUTBOX_RETRY_S)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Browser interface for the drone survey app.")
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="port to listen on (default: 8000)",
    )
    parser.add_argument(
        "--lan",
        action="store_true",
        help="share the phone lens with phones on your Wi-Fi (the link carries a "
        "key; the dashboard stays on this computer)",
    )
    parser.add_argument("--no-browser", action="store_true", help="do not open a browser tab")
    parser.add_argument(
        "--https",
        action="store_true",
        help="serve the phone lens over https, so the phone gets live video "
        "(turns on --lan as well; install the printed certificate on the phone once)",
    )
    parser.add_argument(
        "--update",
        action="store_true",
        help="check UPDATE_URL for a newer version, install it, and exit (no server)",
    )
    args = parser.parse_args(argv)

    if args.update:
        # The .exe's entry point is this file, so the packaged app needs the
        # same flag the source has. No server is started for an update.
        return update.cli()

    # One switch is enough: asking for https means the phone is meant to use it,
    # so open the phone lens as well (--https on its own used to listen on this
    # computer only, where the page could never be reached from a phone).
    # --lan on its own is unchanged: plain http, no certificate.
    implied_lan = args.https and not args.lan
    if implied_lan:
        args.lan = True

    port = args.port if args.port is not None else _default_port()
    host = "0.0.0.0" if args.lan else "127.0.0.1"
    url = f"http://127.0.0.1:{port}/"

    _bootstrap_user_files()
    access.configure(_access_token())
    https_port = _start_https(args, port, host)

    print("=" * 66)
    print("  DRONE SURVEY - browser interface")
    print("=" * 66)
    print(f"  open        : {url}")
    print(f"  folder      : {APP_DIR}")
    print(f"  version     : {update.current_version()}")
    if implied_lan:
        print("  note        : https opens the phone lens too, like --lan")
    if args.lan:
        if https_port:
            print(f"  live lens   : https://{_lan_ip()}:{https_port}/lens{_key_suffix()}")
            print("  first time  : open this on the phone, and install the certificate")
            print(f"                http://{_lan_ip()}:{port}/trust.crt{_key_suffix()}")
        print(f"  phone lens  : http://{_lan_ip()}:{port}/lens{_key_suffix()}")
        print("  that link    : lens page only, and only with its key")
        print(
            "  camera       : live video on the https link, one photo at a time on http"
            if https_port
            else "  camera       : the phone's own camera app, one photo at a time"
        )
        print(
            "                 (a browser allows live video only on an https page)"
            if not https_port
            else "                 (nothing is exposed: only this Wi-Fi can reach it)"
        )
        print("  dashboard    : this computer only, no key needed")
    else:
        print("  phone lens  : add --lan to reach it from your phone")
    print("  stop        : press Ctrl+C in this window")
    print("=" * 66, flush=True)

    try:
        _fresh_settings()
    except ConfigError as exc:
        print(f"\nConfiguration problem:\n{exc}\n", flush=True)

    # Sightings saved offline are retried even if nobody opens the page.
    _start_outbox()

    if not args.no_browser:
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()

    try:
        app.run(
            host=host,
            port=port,
            threaded=True,
            debug=False,
            use_reloader=False,
        )
    except OSError as exc:
        print(
            f"\nCould not start on port {port}: {exc}\n"
            f"Try another port:  python webapp.py --port {port + 1}",
            flush=True,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
