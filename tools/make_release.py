"""
tools/make_release.py
=====================
Package the built app into the two files the update function expects.

    .venv\\Scripts\\python.exe tools\\make_release.py --base-url https://example.com/drone/

Writes:

    dist/DroneSurvey-windows.zip   the version itself (also the thing you hand out)
    dist/version.json              what UPDATE_URL points at

The version comes from the `VERSION` file inside the build, not from this
script, so bump `VERSION`, run `build_exe.bat`, and only then run this.
Upload the zip first, then the version.json, then put the version.json address
in UPDATE_URL in `.env`.

The zip is refused while `dist/DroneSurvey/.env` exists: that file holds your
API keys, and a release is something you give away.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import zipfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
APP = ROOT / "dist" / "DroneSurvey"
ZIP_NAME = "DroneSurvey-windows.zip"


def sha256_of(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def packaged_version() -> str:
    """The VERSION that travels inside the build (PyInstaller keeps it in _internal)."""
    for candidate in (APP / "_internal" / "VERSION", APP / "VERSION"):
        try:
            text = candidate.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if text:
            return text
    return ""


def project_version() -> str:
    try:
        return (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Package dist/DroneSurvey as the zip and version.json the updater downloads."
    )
    parser.add_argument(
        "--base-url",
        required=True,
        help="public folder the zip will live in; the file name is added to it",
    )
    parser.add_argument(
        "--notes",
        default="",
        help="one line about what changed, shown in the dashboard before installing",
    )
    parser.add_argument(
        "--out",
        type=pathlib.Path,
        default=ROOT / "dist",
        help="where to write the two files (default: dist)",
    )
    args = parser.parse_args(argv)

    if not (APP / "DroneSurvey.exe").is_file():
        print("  No build in dist/DroneSurvey. Run build_exe.bat first.", flush=True)
        return 1
    if (APP / ".env").is_file():
        print(
            "  dist/DroneSurvey/.env is there, and a release would carry your API keys.\n"
            "  Delete that file, then run this again.",
            flush=True,
        )
        return 1

    version = packaged_version()
    if not version:
        print("  The build has no VERSION file, so it cannot be offered as an update.", flush=True)
        return 1

    args.out.mkdir(parents=True, exist_ok=True)
    target = args.out / ZIP_NAME
    target.unlink(missing_ok=True)
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for path in sorted(APP.rglob("*")):
            relative = path.relative_to(APP)
            # certs/ belongs to one computer, not to a release: it holds private
            # keys, and a phone that never installed them would not trust them
            # anyway. It is made again the first time --https runs.
            if path.is_file() and "certs" not in relative.parts:
                archive.write(path, pathlib.Path(APP.name) / relative)

    digest = sha256_of(target)
    base = args.base_url.rstrip("/") + "/"
    manifest = {
        "version": version,
        "url": base + ZIP_NAME,
        "sha256": digest,
        "notes": args.notes,
    }
    manifest_path = args.out / "version.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    print(f"  version     : {version}", flush=True)
    print(f"  zip         : {target}  ({target.stat().st_size / 1_048_576:.0f} MB)", flush=True)
    print(f"  sha256      : {digest}", flush=True)
    print(f"  version file: {manifest_path}", flush=True)
    print(f"  UPDATE_URL  : {base}version.json", flush=True)

    wanted = project_version()
    if wanted and wanted != version:
        print(
            f"\n  note: this build says {version} but VERSION says {wanted}. Bump VERSION and "
            "rebuild, or the release will claim a version it does not carry.",
            flush=True,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
