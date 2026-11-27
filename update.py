"""
update.py
=========
Check for a newer copy of this app, and install it if there is one.

Where the answer comes from: `UPDATE_URL` in `.env` points at a small JSON file
you keep somewhere public - a GitHub release asset, a file on the school
website, a raw gist link:

    {
      "version": "1.1.0",
      "url": "https://example.com/DroneSurvey-windows.zip",
      "sha256": "6f1c...",                       optional, but recommended
      "notes": "the map has a search box now"    optional
    }

`VERSION` - a one-line file next to the app, and inside the .exe - says what
this copy is. Nothing is downloaded unless that JSON offers something newer.

Two ways in, one implementation:

    python main.py --update        check, then install if you say yes
    Setup tab -> Check for updates  the same thing with a button

How the install lands depends on how the app is running:

    from source   the new files are copied over the old ones. `.env`, your
                  photos and `.venv` are left exactly as they are; restart the
                  app to use them.
    from the .exe a running .exe cannot be overwritten on Windows, so the new
                  copy is unpacked next to it and a small batch file swaps the
                  folders the moment the old window closes, then starts the new
                  version. The old folder is kept as `DroneSurvey-old`.

Safety rules, because this replaces files:

  * only http/https links are fetched;
  * the download must be a .zip of a sane size, and `sha256` must match when the
    version file gives one;
  * the zip must actually contain the app, and its own `VERSION` must agree
    with the version file, or nothing is touched;
  * `.env`, photos and `.venv` are never copied over.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

from paths import APP_DIR, BUNDLE_DIR

VERSION_FILE = BUNDLE_DIR / "VERSION"
MANIFEST_LIMIT = 256 * 1024
DOWNLOAD_LIMIT = 400 * 1024 * 1024
TIMEOUT_S = 20

# The user's own things. An update never writes over these, whichever way it lands.
KEEP = {
    ".env",
    ".venv",
    "venv",
    ".git",
    "captured_photos",
    "sample_photos",
    "pictures",
    "dist",
    "build",
    "logs",
    "__pycache__",
}


class UpdateError(Exception):
    """Something went wrong, with a sentence a human can act on."""


# --------------------------------------------------------------------- #
#  Which version is this?
# --------------------------------------------------------------------- #
def current_version() -> str:
    """The version of the copy that is running, or 0.0.0 if the file is missing."""
    try:
        text = VERSION_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return "0.0.0"
    return text or "0.0.0"


def version_tuple(text: str) -> tuple[int, ...]:
    """Turn 'v1.10.2' into (1, 10, 2) so numbers are compared as numbers.

    Trailing zeros are dropped, so '2.0' and '2.0.0' are the same version.
    """
    parts: list[int] = []
    for chunk in str(text).strip().lstrip("vV").replace("-", ".").split("."):
        digits = "".join(char for char in chunk if char.isdigit())
        parts.append(int(digits) if digits else 0)
    while parts and parts[-1] == 0:
        parts.pop()
    return tuple(parts) or (0,)


def is_newer(candidate: str, installed: str) -> bool:
    """True when `candidate` is a later version than `installed`."""
    return version_tuple(candidate) > version_tuple(installed)


# --------------------------------------------------------------------- #
#  Talking to the version file
# --------------------------------------------------------------------- #
def _open(url: str, limit: int):
    """Open a URL for reading, refusing anything that is not http(s)."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise UpdateError(
            "UPDATE_URL has to start with http:// or https:// - it is the address of "
            "the version file, not a folder on this computer."
        )
    request = urllib.request.Request(url, headers={"User-Agent": "DroneSurvey-update"})
    try:
        return urllib.request.urlopen(request, timeout=TIMEOUT_S)  # noqa: S310 - http(s) only
    except urllib.error.HTTPError as exc:
        raise UpdateError(
            f"{url} answered {exc.code}. Check the link in UPDATE_URL."
        ) from exc
    except (urllib.error.URLError, OSError) as exc:
        raise UpdateError(
            f"Could not reach {url} ({exc}). Check the link, and that the computer is online."
        ) from exc


def read_manifest(url: str | None = None) -> dict:
    """Fetch and check the version file. Returns its four fields, cleaned up."""
    address = (url if url is not None else os.getenv("UPDATE_URL", "")).strip()
    if not address:
        raise UpdateError(
            "No UPDATE_URL is set in .env, so there is nothing to check against. "
            "Put the address of your version file there, for example:\n"
            "    UPDATE_URL=https://example.com/DroneSurvey-version.json"
        )

    with _open(address, MANIFEST_LIMIT) as response:
        raw = response.read(MANIFEST_LIMIT + 1)
    if len(raw) > MANIFEST_LIMIT:
        raise UpdateError("The version file is unexpectedly large. Is the link right?")

    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except ValueError as exc:
        raise UpdateError(
            f"That link is not valid JSON ({exc}). It should be a small file like "
            '{"version": "1.1.0", "url": "https://.../DroneSurvey-windows.zip"}.'
        ) from exc
    if not isinstance(data, dict):
        raise UpdateError(
            "The version file should be a JSON object with 'version' and 'url' in it."
        )

    version = str(data.get("version") or "").strip()
    archive = str(data.get("url") or "").strip()
    if not version:
        raise UpdateError("The version file has no 'version' in it.")
    if not archive:
        raise UpdateError(
            "The version file has no 'url' in it, so there is nothing to download."
        )
    return {
        "version": version,
        "url": archive,
        "sha256": str(data.get("sha256") or "").strip(),
        "notes": str(data.get("notes") or "").strip(),
    }


def _blank(installed: str, configured: bool) -> dict:
    return {
        "current": installed,
        "configured": configured,
        "latest": "",
        "available": False,
        "ahead": False,
        "url": "",
        "sha256": "",
        "notes": "",
    }


def status() -> dict:
    """What this copy is, without touching the network."""
    installed = current_version()
    return _blank(installed, bool((os.getenv("UPDATE_URL") or "").strip()))


def check(url: str | None = None) -> dict:
    """Ask the version file what the newest release is. Downloads nothing."""
    installed = current_version()
    address = (url if url is not None else os.getenv("UPDATE_URL", "")).strip()
    if not address:
        return _blank(installed, False)
    manifest = read_manifest(address)
    return {
        "current": installed,
        "configured": True,
        "latest": manifest["version"],
        "available": is_newer(manifest["version"], installed),
        # True when this copy is newer than the published release, which happens
        # while a new build has not been uploaded yet. The page says so instead
        # of calling the published version the newest.
        "ahead": is_newer(installed, manifest["version"]),
        "url": manifest["url"],
        "sha256": manifest["sha256"],
        "notes": manifest["notes"],
    }


# --------------------------------------------------------------------- #
#  Downloading
# --------------------------------------------------------------------- #
def download(url: str, destination: Path, expected_sha256: str = "") -> Path:
    """Save the zip, checking its size, that it is a zip, and its sha256."""
    digest = hashlib.sha256()
    written = 0
    with _open(url, DOWNLOAD_LIMIT) as response, destination.open("wb") as handle:
        while True:
            chunk = response.read(256 * 1024)
            if not chunk:
                break
            written += len(chunk)
            if written > DOWNLOAD_LIMIT:
                raise UpdateError(
                    "The download is far bigger than this app should be, so it was stopped."
                )
            digest.update(chunk)
            handle.write(chunk)

    if written < 1024:
        raise UpdateError(
            "The download was empty. The 'url' in the version file probably points at "
            "a web page instead of the zip."
        )
    with destination.open("rb") as handle:
        if handle.read(2) != b"PK":
            raise UpdateError(
                "That download is not a .zip file. Check the 'url' in the version file."
            )
    if expected_sha256 and digest.hexdigest().lower() != expected_sha256.strip().lower():
        raise UpdateError(
            "The download did not match the sha256 in the version file, so it was "
            "thrown away and nothing was replaced."
        )
    return destination


# --------------------------------------------------------------------- #
#  Installing
# --------------------------------------------------------------------- #
def _is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def _payload_root(folder: Path) -> Path:
    """The folder inside the zip that holds the app.

    Zips are made two ways here: the source (a `webapp.py` at the top) and the
    packaged app (a `DroneSurvey/` folder with the .exe inside).
    """
    candidates = [folder]
    candidates += sorted(path for path in folder.iterdir() if path.is_dir())
    for candidate in candidates:
        if (candidate / "webapp.py").is_file() or any(candidate.glob("*.exe")):
            return candidate
    raise UpdateError(
        "The download does not contain the app - there is no webapp.py and no .exe "
        "in the zip, so nothing was replaced."
    )


def _payload_version(root: Path) -> str:
    """The VERSION inside the download, wherever this kind of build keeps it."""
    for candidate in (root / "VERSION", root / "_internal" / "VERSION"):
        try:
            text = candidate.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if text:
            return text
    return ""


def _copy_over(root: Path, target: Path, version: str) -> dict:
    """Running from source: copy the new files over the old ones."""
    if not (root / "webapp.py").is_file():
        raise UpdateError(
            "That download is the packaged .exe, not source files, so copying it into "
            "this folder would wreck it. Unzip it somewhere and run DroneSurvey.exe "
            "from there instead."
        )
    copied = 0
    for source in sorted(root.rglob("*")):
        if not source.is_file():
            continue
        relative = source.relative_to(root)
        if relative.parts and relative.parts[0] in KEEP:
            continue
        destination = target / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
        copied += 1
    return {
        "mode": "source",
        "version": version,
        "installed": copied,
        "staged": "",
        "script": "",
        "message": (
            f"{copied} files updated to {version}. Close this window and restart the app "
            "to use them - .env and your photos were left alone."
        ),
    }


def _stage_for_exe(root: Path, target: Path, version: str) -> dict:
    """Running from the .exe: unpack next to it, and let a batch file swap them."""
    stage = target.parent / f"{target.name}-update"
    if stage.exists():
        shutil.rmtree(stage, ignore_errors=True)
    shutil.copytree(root, stage)

    # The user's own files move with them, so the new version keeps its keys.
    for name in (".env", "captured_photos", "sample_photos"):
        source = target / name
        if source.is_file():
            shutil.copy2(source, stage / name)
        elif source.is_dir() and not (stage / name).exists():
            shutil.copytree(source, stage / name)

    script = _write_swap_script(target, stage)
    return {
        "mode": "exe",
        "version": version,
        "installed": 0,
        "staged": str(stage),
        "script": str(script),
        "message": (
            f"{version} is downloaded and ready. The window will close, the folders will "
            "be swapped, and the new version will start by itself. If it does not come "
            "back, update-log.txt next to it says why."
        ),
    }


def _write_swap_script(target: Path, stage: Path) -> Path:
    """A batch file that waits for this .exe to close, then swaps the folders.

    Three things learned the hard way:

    * no `tasklist | find` loop. It hung forever when find matched anything
      unexpected, and it is not needed: moving a folder that still holds the
      running .exe simply fails, and the retry below tries again a moment later.
      A short pause first is enough, and it cannot loop.
    * every path is absolute, so the script does not care what folder cmd starts
      in;
    * tasklist/findstr/ping are called through the System32 folder by full
      path. A "git bash" shell puts its own `find.exe` first on PATH.

    Renames also fail for a second or two while OneDrive or antivirus lets go of
    the files, so each move is retried, and every step goes to `update-log.txt`:
    a window that closes without a word explains nothing.
    """
    target = Path(target).resolve()
    stage = Path(stage).resolve()
    exe = Path(sys.executable).name if _is_frozen() else f"{target.name}.exe"
    old = target.parent / f"{target.name}-old"
    log = target.parent / "update-log.txt"
    script = target.parent / "finish-update.bat"
    windows = "%SystemRoot%\\System32"
    lines = [
        "@echo off",
        "setlocal",
        "title DroneSurvey update",
        f'cd /d "{target.parent}"',
        f'set "LOG={log}"',
        'echo [update] starting >> "%LOG%"',
        "echo Waiting for the old version to close...",
        f'"{windows}\\ping.exe" -n 4 127.0.0.1 >nul',
        f'if exist "{old}" rmdir /s /q "{old}" >> "%LOG%" 2>&1',
        'echo [update] moving the old version aside >> "%LOG%"',
        "set /a TRIES=0",
        ":try_old",
        f'move "{target}" "{old}" >nul 2>&1',
        "if not errorlevel 1 goto moved_old",
        "set /a TRIES+=1",
        'echo [update] old move attempt %TRIES% failed, retrying >> "%LOG%"',
        "if %TRIES% GEQ 15 goto failed",
        f'"{windows}\\ping.exe" -n 3 127.0.0.1 >nul',
        "goto try_old",
        ":moved_old",
        'echo [update] moving the new version in >> "%LOG%"',
        "set /a TRIES=0",
        ":try_new",
        f'move "{stage}" "{target}" >nul 2>&1',
        "if not errorlevel 1 goto swapped",
        "set /a TRIES+=1",
        'echo [update] new move attempt %TRIES% failed, retrying >> "%LOG%"',
        "if %TRIES% GEQ 15 (",
        f'  move "{old}" "{target}" >nul 2>&1',
        "  goto failed",
        ")",
        f'"{windows}\\ping.exe" -n 3 127.0.0.1 >nul',
        "goto try_new",
        ":swapped",
        'echo [update] swapped in the new version >> "%LOG%"',
        f'start "" "{target / exe}"',
        "exit /b 0",
        ":failed",
        'echo [update] the folders could not be swapped; nothing was lost >> "%LOG%"',
        f'echo [update] old: "{old}" >> "%LOG%"',
        f'echo [update] new: "{stage}" >> "%LOG%"',
        f'if exist "{target / exe}" start "" "{target / exe}"',
        f'if not exist "{target / exe}" if exist "{old / exe}" start "" "{old / exe}"',
        "exit /b 1",
    ]
    # newline="" stops Python turning each "\r\n" into "\r\r\n" on Windows.
    script.write_text("\r\n".join(lines) + "\r\n", encoding="utf-8", newline="")
    return script


def apply_staged(result: dict) -> None:
    """Start the swap batch file, detached, so it survives this process exiting."""
    script = str(result.get("script") or "")
    if not script:
        return
    flags = 0
    if os.name == "nt":
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
    try:
        subprocess.Popen(  # noqa: S603 - a file this module just wrote
            ["cmd", "/c", script],
            close_fds=True,
            creationflags=flags,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        raise UpdateError(
            f"Could not start the swap script ({exc}). The new version is in "
            f"{result.get('staged')} if you want to move it yourself."
        ) from exc


def install(manifest: dict, app_dir: Path | None = None) -> dict:
    """Download and install the version the manifest describes."""
    target = Path(app_dir or APP_DIR)
    # `check()` calls it 'latest' for the dashboard; a hand-made manifest may say
    # 'version'. Both name the same thing, so accept either.
    version = str(manifest.get("version") or manifest.get("latest") or "").strip()
    archive_url = str(manifest.get("url") or "").strip()
    if not version or not archive_url:
        raise UpdateError("There is no newer version to install.")

    workdir = Path(tempfile.mkdtemp(prefix="drone-update-"))
    try:
        archive = download(archive_url, workdir / "update.zip", str(manifest.get("sha256") or ""))
        unpacked = workdir / "unpacked"
        try:
            with zipfile.ZipFile(archive) as bundle:
                bundle.extractall(unpacked)
        except (zipfile.BadZipFile, OSError) as exc:
            raise UpdateError(
                "The download is not a readable .zip file, so nothing was replaced."
            ) from exc

        root = _payload_root(unpacked)
        packaged = _payload_version(root)
        if packaged and version_tuple(packaged) != version_tuple(version):
            raise UpdateError(
                f"The version file says {version} but that download contains {packaged}, "
                "so nothing was replaced. Check the 'url' in the version file."
            )

        if _is_frozen():
            return _stage_for_exe(root, target, version)
        return _copy_over(root, target, version)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


# --------------------------------------------------------------------- #
#  `--update` from a terminal, then, and from inside the .exe
# --------------------------------------------------------------------- #
def cli() -> int:
    """Check, ask, install. Returns an exit code the shell can use."""
    print()
    print("=" * 70)
    print("  UPDATE")
    print("=" * 70)
    print(f"  this copy : {current_version()}", flush=True)

    try:
        found = check()
    except UpdateError as exc:
        print(f"\n!! {exc}", flush=True)
        return 2

    if not found["configured"]:
        print(
            "\n!! No UPDATE_URL is set in .env, so there is nothing to check against.\n"
            "   Put the address of your version file there, for example:\n"
            "     UPDATE_URL=https://example.com/DroneSurvey-version.json",
            flush=True,
        )
        return 2

    if not found["available"]:
        print(f"  newest    : {found['latest']} - this copy is already up to date.", flush=True)
        return 0

    print(f"  newest    : {found['latest']}", flush=True)
    if found["notes"]:
        print(f"  notes     : {found['notes']}", flush=True)
    print(f"  download  : {found['url']}", flush=True)

    try:
        answer = input("\nInstall it now? [y/N] ").strip().lower()
    except EOFError:
        answer = ""
    if answer not in {"y", "yes"}:
        print("  nothing was changed.", flush=True)
        return 1

    try:
        result = install(found)
    except UpdateError as exc:
        print(f"\n!! {exc}", flush=True)
        return 1

    print(f"\n  {result['message']}", flush=True)
    if result.get("script"):
        try:
            apply_staged(result)
        except UpdateError as exc:
            print(f"\n!! {exc}", flush=True)
            return 1
    return 0
