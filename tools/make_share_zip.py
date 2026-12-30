"""Package the files that are safe to hand to someone else into one zip.

What goes in: the app's own source, the browser UI, the setup templates, the
build scripts, the simulator harness, the photos used for mock mode, and the
recorded rehearsal log. What never goes in: `.env` (it holds your Gemini key),
the virtual environment, PyInstaller output, captured field photos and the
ArduPilot dataflash logs - those are either secret, regenerable or huge.

The list below is an allow-list, so a new file is only shared once it is named
here. A `.env` (or anything else in `NEVER`) found inside a shared folder is
skipped; naming one in `SHARE` is refused outright. The finished zip is then
read back and checked: if it contains a `.env` or something that looks like an
API key, it is deleted and the script fails.

    .venv\\Scripts\\python.exe tools\\make_share_zip.py

Exit codes: 0 = zip written, 1 = refused (a secret was found, nothing kept),
2 = the project is missing a file named in SHARE.
"""

from __future__ import annotations

import argparse
import re
import sys
import zipfile
from datetime import date
from pathlib import Path

DEFAULT_ROOT = Path(__file__).resolve().parents[1]

# Everything that is fine to give away. Folders are expanded; files are taken
# (or refused) as they are.
SHARE: tuple[str, ...] = (
    # the app
    "main.py",
    "mission.py",
    "drone.py",
    "camera.py",
    "vision.py",
    "storage.py",
    "config.py",
    "paths.py",
    "webapp.py",
    "lens.py",
    "outbox.py",
    "update.py",
    "certificate.py",
    "sim.py",
    "VERSION",
    # the browser UI, its icon and the vendored TensorFlow.js the phone lens
    # needs (webui/vendor, ~1.7 MB)
    "webui",
    "assets/drone.ico",
    # setup and dependencies (the template, never the real .env)
    ".env.example",
    ".gitignore",
    "supabase_setup.sql",
    "requirements.txt",
    "requirements-dev.txt",
    "requirements-build.txt",
    # launch and build scripts
    "start_app.bat",
    "start_sim.bat",
    "stop_sim.bat",
    "build_exe.bat",
    "make_share_zip.bat",
    "DroneSurvey.spec",
    # the simulator rehearsal
    "tools/sitl_flight_test.py",
    "tools/sitl_camera.py",
    "tools/sitl_check.py",
    "tools/start_qgc.ps1",
    "tools/make_icon.py",
    "tools/make_release.py",
    # the training-photo fetcher (the photos themselves are never shared)
    "tools/fetch_pictures.py",
    "tools/picture_rules.py",
    "pictures_classes.json",
    "tools/augment_pictures.py",
    "tools/make_share_zip.py",
    "tools/test_commands_doc.py",
    "tools/test_lens.py",
    "sitl/router.py",
    # docs, demo photos and the recorded proof
    "README.md",
    "commands.txt",
    "sitl_all.log",
    "sample_photos",
)

# Names that are never added, even when they sit inside a shared folder.
NEVER: frozenset[str] = frozenset(
    {
        ".env",
        ".env.local",
        ".env.development",
        ".env.production",
        "certs",  # private keys for the phone's https lane; made per computer
        ".venv",
        "venv",
        "__pycache__",
        ".freebuff",
        ".pytest_cache",
        ".mypy_cache",
        "build",
        "dist",
        "logs",
        "captured_photos",
        "eeprom.bin",
    }
)

# Suffixes that are build leftovers rather than source.
NEVER_SUFFIXES = (".pyc", ".pyo", ".bin", ".spec.bak", ".pem")

# Shell scripts must arrive executable, or the reader has to chmod them by hand.
EXECUTABLE_SUFFIXES = (".sh",)

# Text that must not leave the machine, whatever file it hides in.
SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("a Google API key", re.compile(r"AIza[0-9A-Za-z_\-]{30,}")),
    ("a Supabase/JWT key", re.compile(r"eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.")),
    ("an sk- style key", re.compile(r"\bsk-[A-Za-z0-9]{20,}")),
)


def blocked_reason(rel: Path) -> str | None:
    """Why `rel` must not be shared, or None if it may be."""
    for part in rel.parts:
        if part in NEVER:
            return f"'{part}' is on the never-share list"
    if rel.suffix.lower() in NEVER_SUFFIXES:
        return f"'{rel.suffix}' is generated, not source"
    return None


def collect(root: Path) -> tuple[list[Path], list[str], list[str]]:
    """Return (files to share, skipped notices, problems that stop the run)."""
    files: list[Path] = []
    skipped: list[str] = []
    problems: list[str] = []

    for entry in SHARE:
        path = root / entry
        rel = Path(entry)
        if not path.exists():
            problems.append(f"missing: {entry} (named in SHARE but not on disk)")
            continue
        reason = blocked_reason(rel)
        if reason:
            problems.append(f"refused: {entry} - {reason}")
            continue

        if path.is_dir():
            for child in sorted(path.rglob("*")):
                if not child.is_file():
                    continue
                child_rel = child.relative_to(root)
                why = blocked_reason(child_rel)
                if why:
                    skipped.append(f"{child_rel.as_posix()} ({why})")
                    continue
                files.append(child_rel)
        else:
            files.append(rel)

    # De-duplicate while keeping a stable order.
    unique = sorted(dict.fromkeys(files), key=lambda p: p.as_posix().lower())
    return unique, skipped, problems


def scan_secrets(root: Path, files: list[Path]) -> list[str]:
    """Find anything in the chosen files that looks like a live credential."""
    findings: list[str] = []
    for rel in files:
        try:
            text = (root / rel).read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue  # photos, icons: nothing to parse
        for label, pattern in SECRET_PATTERNS:
            match = pattern.search(text)
            if match:
                findings.append(f"{rel.as_posix()} contains {label}")
    return findings


def write_zip(root: Path, files: list[Path], target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for rel in files:
            path = root / rel
            # Carry unix permissions, so shell scripts unpack runnable.
            info = zipfile.ZipInfo.from_file(path, rel.as_posix())
            info.compress_type = zipfile.ZIP_DEFLATED
            mode = 0o755 if rel.suffix in EXECUTABLE_SUFFIXES else 0o644
            info.external_attr = mode << 16
            archive.writestr(info, path.read_bytes())


def verify_zip(target: Path) -> list[str]:
    """Read the zip back: no .env, no build leftovers, nothing empty."""
    problems: list[str] = []
    with zipfile.ZipFile(target) as archive:
        infos = archive.infolist()
    if not infos:
        problems.append("the zip is empty")
    for info in infos:
        name = info.filename
        rel = Path(name)
        if rel.name.startswith(".env") and rel.name != ".env.example":
            problems.append(f"{name} is an environment file")
            continue
        why = blocked_reason(rel)
        if why:
            problems.append(f"{name}: {why}")
            continue
        if rel.suffix in EXECUTABLE_SUFFIXES and not (info.external_attr >> 16) & 0o111:
            problems.append(f"{name} would unpack without execute permission")
    return problems


def human_size(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.0f} KB"
    return f"{num_bytes / (1024 * 1024):.1f} MB"


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description="Zip the shareable files of this project, never .env."
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=DEFAULT_ROOT,
        help="project folder to package (default: the folder above tools/)",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="zip to write (default: DroneSurvey-share-<date>.zip in the project)",
    )
    args = parser.parse_args(argv)

    root = args.root.resolve()
    target = (args.out or root / f"DroneSurvey-share-{date.today():%Y%m%d}.zip").resolve()

    if not (root / "drone.py").exists():
        print(f"  !! {root} does not look like the Drone App folder.", flush=True)
        return 2

    files, skipped, problems = collect(root)
    if problems:
        print("  !! Nothing was written:", flush=True)
        for line in problems:
            print(f"     - {line}", flush=True)
        return 2

    findings = scan_secrets(root, files)
    if findings:
        print("  !! Refusing to package - these contain live credentials:", flush=True)
        for line in findings:
            print(f"     - {line}", flush=True)
        print("     Move the value into .env (which is never shared) and retry.", flush=True)
        return 1

    total = sum((root / rel).stat().st_size for rel in files)

    print(f"  Packaging {len(files)} files from {root.name}", flush=True)
    for rel in files:
        size = human_size((root / rel).stat().st_size)
        print(f"     + {rel.as_posix():<38} {size:>8}", flush=True)
    for line in skipped:
        print(f"     - skipped {line}", flush=True)

    if target.exists():
        target.unlink()
    write_zip(root, files, target)

    problems = verify_zip(target)
    if problems:
        target.unlink()
        print("  !! The zip failed its own check and was deleted:", flush=True)
        for line in problems:
            print(f"     - {line}", flush=True)
        return 1

    print(flush=True)
    print(f"  {len(files)} files, {human_size(total)} -> {target}", flush=True)
    print("  Checked: no .env, no API keys, no virtualenv or build output.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
