"""
sim.py
======
Put the simulator's drone at the first waypoint instead of flying it there.

The PX4 simulator always starts the drone at its home point (Zurich). When the
mission route is somewhere else, the drone spends minutes flying to waypoint 1
before the survey even starts.

PX4 cannot be moved while it runs: the estimator keeps the origin it learned at
startup, so changing the home or the simulated GPS mid-flight does not move the
aircraft (tried: `MAV_CMD_DO_SET_HOME` and `SIH_LOC_LAT0` both leave it where it
was). What does work is starting the simulator again with the first waypoint as
its home - `PX4_HOME_LAT` / `PX4_HOME_LON` tell the SIH simulator where to put
the vehicle, and it appears there at once.

So "move the drone" means: remove the container start_sim.bat made, make it
again with PX4_HOME_LAT / PX4_HOME_LON, and wait until PX4 answers. About 20
seconds, and the drone is standing at waypoint 1. If QGroundControl was open,
it is closed and opened again too: QGC 5.1.5 on Windows stays disconnected
after the simulator link drops.

The container names match start_sim.bat / stop_sim.bat on purpose: this is the
same simulator, so QGroundControl and the app find it where they expect it.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

# The three names start_sim.bat uses. Override them in .env only if you renamed
# the WSL distribution or the container.
DISTRO = os.getenv("SIM_DISTRO", "Ubuntu-24.04").strip()
CONTAINER = os.getenv("SIM_CONTAINER", "px4sitl").strip()
IMAGE = os.getenv("SIM_IMAGE", "docker.io/px4io/px4-sitl:latest").strip()

# PX4 opens this port for ground stations; start_sim.bat waits for it too.
GCS_PORT = 18570

# QGroundControl listens here. It has to be opened again after PX4 restarts:
# QGC 5.1.5 on Windows stops receiving on its UDP link when the simulator goes
# away and does not recover while it stays open.
QGC_PORT = 14550
QGC_PROCESS = "QGroundControl.exe"
QGC_EXE = os.getenv(
    "SIM_QGC_EXE", r"C:\Program Files\QGroundControl\bin\QGroundControl.exe"
).strip()
START_QGC = Path(__file__).with_name("tools") / "start_qgc.ps1"
# WSL is slow to answer after a reboot, so give each command room.
COMMAND_TIMEOUT_S = 300.0
START_TIMEOUT_S = 120.0


class SimulatorError(Exception):
    """The simulator could not be moved, with a message worth showing."""


def unsupported_reason() -> str:
    """Why moving the simulator cannot work here, or "" when it can."""
    if os.name != "nt":
        return (
            "Moving the drone only works with the Windows launcher: it starts the\n"
            "PX4 simulator through WSL. Start the simulator with a home point instead."
        )
    if shutil.which("wsl") is None:
        return (
            "WSL was not found, so the PX4 simulator cannot be started from here.\n"
            "Install WSL and run start_sim.bat once, then try again."
        )
    return ""


def _wsl(*arguments: str) -> subprocess.CompletedProcess:
    """Run one command inside WSL as root, and hand back what it said."""
    command = ["wsl", "-d", DISTRO, "-u", "root", "--", *arguments]
    try:
        return subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=COMMAND_TIMEOUT_S,
            encoding="utf-8",
            errors="replace",
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise SimulatorError(f"Could not run WSL: {exc}") from exc


def move_to(latitude_deg: float, longitude_deg: float, log=print) -> None:
    """Start the simulator again so the drone stands at this point.

    Raises:
        SimulatorError: if WSL, podman or PX4 refused; the text says what to do.
    """
    reason = unsupported_reason()
    if reason:
        raise SimulatorError(reason)

    log("  removing the old simulator container ...")
    # Failing here is normal: the container may not exist yet, and then there is
    # nothing to remove. The `run` below is what decides whether this worked.
    _wsl("podman", "rm", "-f", CONTAINER)

    log(f"  starting the simulator at {latitude_deg:.6f}, {longitude_deg:.6f} ...")
    result = _wsl(
        "podman",
        "run",
        "-d",
        "--name",
        CONTAINER,
        "--network=host",
        # Without this the image points MAVLink at host.docker.internal, which
        # only resolves inside WSL, and Windows never sees the packets.
        "--add-host",
        "host.docker.internal:127.0.0.1",
        "-e",
        f"PX4_HOME_LAT={latitude_deg:.7f}",
        "-e",
        f"PX4_HOME_LON={longitude_deg:.7f}",
        IMAGE,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        tail = "\n".join(detail[-4:]) or "podman said nothing."
        raise SimulatorError(
            "The simulator container did not start.\n"
            f"{tail}\n"
            "Try it once by hand:  start_sim.bat"
        )

    _wait_until_up(log)
    _restart_qgc(log)


def _qgc_running() -> bool:
    """True when a QGroundControl process exists, with or without a window."""
    try:
        result = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {QGC_PROCESS}", "/NH"],
            capture_output=True,
            text=True,
            timeout=30,
            encoding="utf-8",
            errors="replace",
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return QGC_PROCESS.lower() in (result.stdout or "").lower()


def _restart_qgc(log) -> None:
    """Close and reopen QGroundControl so it connects to the new PX4.

    Restarting the simulator drops QGC's UDP link, and QGC 5.1.5 on Windows
    stays disconnected after PX4 comes back. Closing it also clears a QGC that
    went unresponsive when the link vanished. If QGC was not open, leave it
    closed. A failed restart is reported but does not undo the move: the
    drone is already at the new home point.
    """
    if not _qgc_running():
        log("  QGroundControl is not open; nothing to restart.")
        return
    log("  restarting QGroundControl so it reconnects ...")
    try:
        result = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(START_QGC),
                "-Exe",
                QGC_EXE,
                "-Restart",
            ],
            capture_output=True,
            text=True,
            timeout=COMMAND_TIMEOUT_S,
            encoding="utf-8",
            errors="replace",
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log(f"  !! QGroundControl could not be restarted: {exc}")
        log("     Close it by hand and run start_sim.bat again.")
        return
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        tail = "\n".join(detail[-3:]) or "the restart script said nothing."
        log(f"  !! QGroundControl was not restarted:\n{tail}")
        log("     Close it by hand and run start_sim.bat again.")
        return
    log("  QGroundControl started again; it connects in a few seconds.")


def _wait_until_up(log, timeout_s: float = START_TIMEOUT_S) -> None:
    """Wait until PX4 has opened its ground-station port again."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if f":{GCS_PORT}" in (_wsl("ss", "-lun").stdout or ""):
            log("  the simulator is up.")
            return
        time.sleep(2.0)
    raise SimulatorError(
        f"PX4 did not open port {GCS_PORT} within {timeout_s:.0f} seconds.\n"
        f"Check it with:  wsl -d {DISTRO} -u root -- podman ps\n"
        "Then start it again with start_sim.bat."
    )
