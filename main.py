"""
main.py
=======
The mission: fly a route, photograph each stop, identify what is in the photo
with Google Gemini, and store the finding in Supabase.

Run it like this:

    python main.py                 # fly the mission from your .env settings
    python main.py --check         # test drone + Gemini + Supabase, no flying
    python main.py --dry-run       # fly and identify, but write nothing to the cloud
    python main.py --sim-only      # fly the simulator, no Gemini or Supabase
    python main.py --mode mock     # same as DRONE_MODE=mock in .env
    python main.py --list-connections
    python main.py --help

Prefer buttons, a map and photo cards? Close this and double-click
`start_app.bat` (or run `python webapp.py`) - it is the same mission code with a
browser interface.

The drone part is the only thing that changes between the two modes:
`DRONE_MODE=mock` uses a pretend drone (no hardware, works on any computer) and
`DRONE_MODE=real` uses MAVSDK to reach a real drone or a simulator. Everything
else - camera, Gemini, Supabase - behaves identically in both modes.
"""

from __future__ import annotations

import argparse
import asyncio
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse

from config import (
    CONNECTION_PRESETS,
    END_ACTIONS,
    MODE_MOCK,
    MODE_REAL,
    ConfigError,
    Settings,
    parse_waypoints,
)
from drone import DroneError
from camera import CameraError
from mission import MissionResult, run_checks as _run_checks, run_mission as _run_mission
from storage import SupabaseSetupError
from vision import VisionError


# ===================================================================== #
#  Small printing helpers, so the terminal output stays readable
# ===================================================================== #
def section(title: str) -> None:
    print(f"\n{'=' * 70}\n  {title}\n{'=' * 70}", flush=True)


def step(message: str) -> None:
    print(f"\n>> {message}", flush=True)


def warn(message: str) -> None:
    print(f"\n!! {message}", flush=True)


def supabase_dashboard_url(settings: Settings, page: str = "editor") -> str:
    """Turn the project URL into a clickable dashboard link for the summary."""
    host = urlparse(settings.supabase_url).hostname or ""
    ref = host.split(".")[0]
    return f"https://supabase.com/dashboard/project/{ref}/{page}"


def cli_emit(event: dict) -> None:
    """Turn mission events into the terminal output this app has always had."""
    kind = event.get("kind")
    text = event.get("text", "")
    if kind == "section":
        section(text)
    elif kind == "step":
        step(text)
    elif kind == "warn":
        warn(text)
    elif kind == "log":
        print(text, flush=True)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Fly a drone route, identify plants and animals with Gemini, "
        "and save the findings to Supabase.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  python main.py                       fly the mission\n"
            "  python main.py --check               test the setup, do not fly\n"
            "  python main.py --dry-run             no writes to Supabase\n"
            "  python main.py --end land            set down at the last waypoint\n"
            "  python main.py --mode real --connection udp://:14540\n"
            '  python main.py --waypoints "47.3977,8.5456,15,Pond"\n'
        ),
    )
    parser.add_argument(
        "--mode",
        choices=[MODE_MOCK, MODE_REAL],
        help="mock = pretend drone (no hardware), real = actual drone via MAVSDK",
    )
    parser.add_argument(
        "--connection",
        help="MAVSDK connection string for a real drone, e.g. udp://:14540 or serial://COM3:57600",
    )
    parser.add_argument(
        "--waypoints",
        help="override the route: 'lat,lon,height,name;lat,lon,height,name'",
    )
    parser.add_argument(
        "--end",
        choices=list(END_ACTIONS),
        help="how to finish after the last waypoint: rtl (fly home and land) or land",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="do everything except writing photos and rows to Supabase",
    )
    parser.add_argument(
        "--sim-only",
        action="store_true",
        help="fly a local simulator only: take photos, skip Gemini and Supabase",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="test the drone connection, the Gemini key and the Supabase setup, then stop",
    )
    parser.add_argument(
        "--list-connections",
        action="store_true",
        help="show ready-made connection strings for common setups",
    )
    parser.add_argument(
        "--test-all",
        action="store_true",
        help="test every tool and every check in one go, writing no files",
    )
    parser.add_argument(
        "--update",
        action="store_true",
        help="check UPDATE_URL for a newer version and install it (no flying)",
    )
    return parser.parse_args(argv)


def build_settings(args: argparse.Namespace) -> Settings:
    settings = Settings.from_env()
    # Command-line flags win over .env, which is handy for a quick experiment.
    if args.mode:
        settings.drone_mode = args.mode
    if args.connection:
        settings.drone_connection = args.connection
    if args.waypoints:
        settings.waypoints = parse_waypoints(args.waypoints)
    if args.end:
        settings.mission_end = args.end
    if args.dry_run:
        settings.dry_run = True
    if args.sim_only:
        settings.sim_only = True
    settings.validate_sim_only()
    return settings


# ===================================================================== #
#  `python main.py --check` - is my setup ready?
# ===================================================================== #
async def run_checks(settings: Settings) -> bool:
    """Try every external piece and report pass/fail with friendly advice."""
    section("SETUP CHECK")
    print(settings.safe_summary(), flush=True)

    results = await _run_checks(settings, emit=cli_emit)

    section("CHECK RESULTS")
    for name, ok, detail in results:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}: {detail}", flush=True)

    everything_ok = all(ok for _, ok, _ in results)
    if everything_ok:
        print("\nEverything is ready. Run `python main.py` to fly the mission.", flush=True)
    else:
        print(
            "\nFix the FAIL lines above. For Supabase, the usual fix is to paste\n"
            "supabase_setup.sql into the SQL editor:\n"
            f"  {supabase_dashboard_url(settings, 'sql/new')}",
            flush=True,
        )
    return everything_ok


# ===================================================================== #
#  The mission itself
# ===================================================================== #
def print_summary(result: MissionResult, settings: Settings) -> None:
    findings = result.findings
    failures = result.failures

    section("MISSION SUMMARY")
    if findings:
        print(f"  {'waypoint':<18} {'species':<34} {'coords':<22}", flush=True)
        print(f"  {'-' * 18} {'-' * 34} {'-' * 22}", flush=True)
        for item in findings:
            species = item["species"][:33]
            coords = f"{item['latitude']:.5f}, {item['longitude']:.5f}"
            print(f"  {item['waypoint'][:17]:<18} {species:<34} {coords:<22}", flush=True)
    else:
        print("  no findings recorded.", flush=True)

    # Mock mode draws simple test pictures, which a vision model correctly
    # refuses to name - say so, otherwise "Not identified" looks like a bug.
    if settings.sim_only:
        print(
            "\n  Simulator only: photos were kept on this computer; Gemini and "
            "Supabase were not used.",
            flush=True,
        )
    elif findings and all(item["category"] == "none" for item in findings):
        if settings.is_mock:
            print(
                "\n  Every photo came back 'Not identified': mock mode draws plain "
                "test patterns,\n  so there is nothing real for Gemini to name. Drop a few "
                "real photos into sample_photos/\n  and run again to see true "
                "identifications.",
                flush=True,
            )
        else:
            print(
                "\n  Every photo came back 'Not identified'. Check that the camera is "
                "pointing at\n  the ground and not straight at the sky or into the sun.",
                flush=True,
            )

    print(f"\n  photos on this computer : {Path(settings.photo_dir).resolve()}", flush=True)
    if settings.sim_only:
        print("  Gemini                  : skipped (simulator only)", flush=True)
        print("  Supabase                : skipped (simulator only)", flush=True)
    elif settings.dry_run:
        print("  Supabase                : skipped (dry run)", flush=True)
    else:
        print(f"  Supabase table          : {supabase_dashboard_url(settings)}", flush=True)
        print(
            f"  Supabase storage        : {supabase_dashboard_url(settings, 'storage/buckets')}",
            flush=True,
        )

    if failures:
        print(f"\n  {len(failures)} step(s) did not complete:", flush=True)
        for failure in failures:
            print(f"    - {failure}", flush=True)
    else:
        print("\n  every step completed cleanly.", flush=True)


async def run_mission(settings: Settings) -> bool:
    result = await _run_mission(settings, emit=cli_emit)
    print_summary(result, settings)
    return result.ok


# ===================================================================== #
#  `python main.py --update` - see update.py
# ===================================================================== #
def run_update() -> int:
    """Check the version file, ask, then install. No drone, no flying.

    The work lives in update.py, so this, the dashboard button and the packaged
    .exe all run exactly the same code.
    """
    import update as update_module

    return update_module.cli()


# ===================================================================== #
#  `python main.py --test-all` - see tools/test_all.py
# ===================================================================== #
def test_everything() -> int:
    """Hand over to the read-only suite, which writes no files at all."""
    sys.path.insert(0, str(Path(__file__).resolve().parent / "tools"))
    from test_all import run_all_tests

    return run_all_tests()


# ===================================================================== #
#  Entry point
# ===================================================================== #
def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    if args.list_connections:
        print("Connection strings for DRONE_CONNECTION in .env:\n")
        for name, description in CONNECTION_PRESETS.items():
            print(f"  {name:<16} {description}")
        print(
            "\n  Tip: `python main.py --check` verifies the connection without flying."
        )
        return 0

    if args.test_all:
        return test_everything()

    if args.update:
        return run_update()

    section("DRONE APP")
    print("Autonomous drone survey: fly -> photograph -> identify -> store", flush=True)

    try:
        settings = build_settings(args)
    except ConfigError as exc:
        print(f"\nConfiguration problem:\n{exc}", file=sys.stderr)
        return 2

    try:
        if args.check:
            return 0 if asyncio.run(run_checks(settings)) else 1
        ok = asyncio.run(run_mission(settings))
        return 0 if ok else 1
    except KeyboardInterrupt:
        print("\nStopped by the user.", flush=True)
        return 130
    except (DroneError, CameraError, SupabaseSetupError, VisionError) as exc:
        # Anything that stops the mission before it even starts is reported as
        # plain advice instead of a Python traceback.
        warn(str(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
