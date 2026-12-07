"""
config.py
=========
One place for every setting the app needs.

Everything is read from the `.env` file (or from real environment variables,
which is handy in CI). If something important is missing you get a friendly
error message instead of a crash deep inside the drone code.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

from paths import APP_DIR, ENV_FILE

# Load the .env file sitting next to the app (or the .exe).
# `override=False` means real environment variables win, which is nice for tests.
load_dotenv(ENV_FILE, override=False)

# How a mission finishes once the last waypoint has been photographed.
END_RTL = "rtl"
END_LAND = "land"
END_ACTIONS = (END_RTL, END_LAND)

# The two ways this app can talk to a drone.
MODE_MOCK = "mock"
MODE_REAL = "real"

# A short route near the PX4 simulator's default home position. Overwritten by
# MISSION_WAYPOINTS in .env. Each waypoint is:
#   (latitude, longitude, height_above_takeoff_in_metres, name)
DEFAULT_WAYPOINTS: list[tuple[float, float, float, str]] = [
    (47.397742, 8.545594, 15.0, "Start point"),
    (47.398100, 8.546200, 20.0, "North field"),
    (47.397400, 8.546800, 15.0, "Treeline"),
    (47.397100, 8.545300, 18.0, "Back to start"),
]

# Ready-made connection strings, shown by `python main.py --connections`.
CONNECTION_PRESETS: dict[str, str] = {
    "px4-sitl": "udp://:14540 (the Drone App default; PX4 simulator)",
    "ardupilot-sitl": "udp://:14550 (ArduPilot SITL / Mission Planner)",
    "wifi": "udp://192.168.1.50:14550 (drone or companion computer over Wi-Fi)",
    "usb-windows": "serial://COM3:57600 (USB cable or telemetry radio)",
    "usb-linux": "serial:///dev/ttyUSB0:57600 (USB cable or telemetry radio)",
}


class ConfigError(Exception):
    """Raised when a setting is missing or cannot be understood."""


def _env(name: str, default: str | None = None) -> str:
    """Read an environment variable, stripping accidental quotes/spaces."""
    value = os.getenv(name, default)
    if value is None:
        raise ConfigError(
            f"Missing setting {name}. Open the .env file and add a line like:\n"
            f"    {name}=your_value"
        )
    return value.strip().strip('"').strip("'")


def _env_float(name: str, default: float) -> float:
    raw = _env(name, str(default))
    try:
        return float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number, but got {raw!r}.") from exc


def _env_bool(name: str, default: bool = False) -> bool:
    raw = _env(name, "true" if default else "false").lower()
    return raw in {"1", "true", "yes", "y", "on"}


def is_simulator_connection(address: str) -> bool:
    """True when a MAVSDK connection points at a simulator on this computer."""
    scheme, separator, rest = (address or "").strip().partition("://")
    if not separator or scheme.lower() not in {
        "udp",
        "udpin",
        "udpout",
        "tcp",
        "tcpin",
        "tcpout",
    }:
        return False
    host = rest.rpartition(":")[0].strip("[]").lower()
    return host in {"", "*", "0.0.0.0", "127.0.0.1", "localhost", "::1"}


def set_env_value(name: str, value: str) -> None:
    """Put ``NAME=value`` into the .env file, replacing an existing line.

    Used by the phone lens to remember which Teachable Machine model the team
    published, so the link only has to be pasted once. The value is also set in
    the current process, so the change takes effect without a restart.
    """
    lines: list[str] = []
    if ENV_FILE.exists():
        lines = ENV_FILE.read_text(encoding="utf-8").splitlines()
    pattern = re.compile(rf"^\s*{re.escape(name)}\s*=")
    for index, line in enumerate(lines):
        if pattern.match(line):
            lines[index] = f"{name}={value}"
            break
    else:
        lines.append(f"{name}={value}")
    ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.environ[name] = value


def _local_path(value: str) -> str:
    """Turn a relative folder into one next to the app, not the current folder.

    Without this, starting the .exe from a shortcut whose "Start in" is somewhere
    else would put the photos in an unexpected place.
    """
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = APP_DIR / path
    return str(path)


def parse_waypoints(raw: str) -> list[tuple[float, float, float, str]]:
    """Turn ``"lat,lon,height,name;lat,lon,height,name"`` into a list.

    Raises:
        ConfigError: if a waypoint cannot be read, so you find typos fast.
    """
    waypoints: list[tuple[float, float, float, str]] = []
    for chunk in raw.split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        parts = [piece.strip() for piece in chunk.split(",")]
        if len(parts) < 3:
            raise ConfigError(
                f"Waypoint {chunk!r} is incomplete. Use "
                "'latitude,longitude,height,name' separated by semicolons."
            )
        try:
            latitude, longitude, height = (float(value) for value in parts[:3])
        except ValueError as exc:
            raise ConfigError(
                f"Waypoint {chunk!r} must start with three numbers "
                "(latitude, longitude, height in metres)."
            ) from exc
        name = parts[3] if len(parts) > 3 and parts[3] else f"Waypoint {len(waypoints) + 1}"
        waypoints.append((latitude, longitude, height, name))

    if not waypoints:
        raise ConfigError("MISSION_WAYPOINTS did not contain any waypoints.")
    return waypoints


@dataclass
class Settings:
    """All settings for one mission run."""

    # Secrets (kept out of logs - see `safe_summary`)
    gemini_api_key: str
    supabase_url: str
    supabase_key: str

    # Drone
    drone_mode: str = MODE_MOCK
    drone_connection: str = "udp://:14540"
    takeoff_altitude_m: float = 10.0

    # Cloud + AI
    gemini_model: str = "gemini-2.5-flash"
    supabase_bucket: str = "drone-photos"
    supabase_table: str = "sightings"
    # The team's own Teachable Machine model, used by the phone lens. Empty
    # until someone pastes the link; the drone mission does not use it.
    tm_model_url: str = ""

    # Local files
    photo_dir: str = "captured_photos"

    # Mission
    waypoints: list[tuple[float, float, float, str]] = field(default_factory=list)
    # "rtl" flies home and lands there, "land" sets down at the last waypoint.
    mission_end: str = END_RTL

    # Safety switch for testing without writing to the cloud
    dry_run: bool = False

    # Simulator rehearsal: fly the local SITL and skip Gemini/Supabase.
    sim_only: bool = False

    # ------------------------------------------------------------------ #
    # Loading
    # ------------------------------------------------------------------ #
    @classmethod
    def from_env(cls) -> "Settings":
        """Build a Settings object from the .env file."""
        mode = _env("DRONE_MODE", MODE_MOCK).lower()
        if mode not in {MODE_MOCK, MODE_REAL}:
            raise ConfigError(
                f"DRONE_MODE must be '{MODE_MOCK}' or '{MODE_REAL}', but got {mode!r}. "
                "Mock mode needs no drone at all."
            )

        mission_end = _env("MISSION_END", END_RTL).lower()
        if mission_end not in END_ACTIONS:
            raise ConfigError(
                f"MISSION_END must be '{END_RTL}' (fly home and land) or "
                f"'{END_LAND}' (set down where you are), but got {mission_end!r}."
            )

        return cls(
            gemini_api_key=_env("GEMINI_API_KEY"),
            supabase_url=_env("SUPABASE_URL"),
            supabase_key=_env("SUPABASE_KEY"),
            drone_mode=mode,
            drone_connection=_env("DRONE_CONNECTION", "udp://:14540"),
            takeoff_altitude_m=_env_float("TAKEOFF_ALTITUDE_M", 10.0),
            gemini_model=_env("GEMINI_MODEL", "gemini-2.5-flash"),
            tm_model_url=_env("TM_MODEL_URL", ""),
            supabase_bucket=_env("SUPABASE_BUCKET", "drone-photos"),
            supabase_table=_env("SUPABASE_TABLE", "sightings"),
            photo_dir=_local_path(_env("PHOTO_DIR", "captured_photos")),
            waypoints=parse_waypoints(
                _env(
                    "MISSION_WAYPOINTS",
                    ";".join(
                        f"{lat},{lon},{height},{name}"
                        for lat, lon, height, name in DEFAULT_WAYPOINTS
                    ),
                )
            ),
            dry_run=_env_bool("DRY_RUN", False),
            sim_only=_env_bool("SIM_ONLY", False),
            mission_end=mission_end,
        )

    # ------------------------------------------------------------------ #
    # Helpers
    # ------------------------------------------------------------------ #
    @property
    def is_mock(self) -> bool:
        return self.drone_mode == MODE_MOCK

    def validate_sim_only(self) -> None:
        """Refuse to call a real drone a simulator-only run."""
        if not self.sim_only:
            return
        if self.drone_mode != MODE_REAL:
            raise ConfigError(
                "Simulator only needs DRONE_MODE=real (or --mode real), so it "
                "can talk to PX4 with MAVSDK."
            )
        if not is_simulator_connection(self.drone_connection):
            raise ConfigError(
                "Simulator only is for a simulator on this computer, but "
                f"DRONE_CONNECTION is {self.drone_connection!r}. Use "
                "udp://:14540 for PX4 or tcp://127.0.0.1:5760 for ArduPilot, "
                "or turn simulator only off to fly a real drone."
            )

    def safe_summary(self) -> str:
        """A description of the run that never prints a secret."""

        def mask(secret: str) -> str:
            return f"{secret[:6]}...{secret[-4:]}" if len(secret) > 12 else "***"

        lines = [
            f"  drone mode        : {self.drone_mode}"
            + ("  (no hardware needed)" if self.is_mock else ""),
            f"  drone connection  : {self.drone_connection}",
            f"  takeoff height    : {self.takeoff_altitude_m:g} m above ground",
            f"  waypoints         : {len(self.waypoints)}",
            f"  ends with         : {self.mission_end.upper()}"
            + ("  (fly home and land)" if self.mission_end == END_RTL else "  (land at the last waypoint)"),
            f"  photos go to      : {self.photo_dir}/",
            f"  supabase bucket   : {self.supabase_bucket}",
            f"  supabase table    : {self.supabase_table}",
            f"  gemini model      : {self.gemini_model}",
            f"  phone lens model  : {self.tm_model_url or '(not set yet)'}",
            f"  gemini key        : {mask(self.gemini_api_key)}",
            f"  supabase url      : {self.supabase_url}",
            f"  supabase key      : {mask(self.supabase_key)}",
            f"  dry run           : {self.dry_run}"
            + ("  (no data will be written to Supabase)" if self.dry_run else ""),
            f"  simulator only    : {self.sim_only}"
            + ("  (no Gemini or Supabase calls)" if self.sim_only else ""),
        ]
        return "\n".join(lines)
