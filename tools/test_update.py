"""
tools/test_update.py
====================
Check the update function without the internet and without installing anything
for real.

    .venv\\Scripts\\python.exe tools\\test_update.py

The version file is a string here, the download is a zip built in a temporary
folder, and the install lands in another temporary folder that deletes itself.
Nothing is fetched, nothing outside the temp folder is written.
"""

from __future__ import annotations

import io
import json
import os
import pathlib
import sys
import tempfile
import zipfile

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

import update  # noqa: E402

failures: list[str] = []


def check(name: str, ok, detail: str = "") -> None:
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" - {detail}" if detail else ""), flush=True)
    if not ok:
        failures.append(name)


def fake_manifest(payload: dict) -> io.BytesIO:
    """A stand-in for the response body of the version file."""
    return io.BytesIO(json.dumps(payload).encode("utf-8"))


# --------------------------------------------------------------------- #
def test_versions() -> None:
    print("version numbers")
    check("1.10 is newer than 1.9", update.is_newer("1.10.0", "1.9.0"))
    check("the same version is not newer", not update.is_newer("1.2.3", "1.2.3"))
    check("2.0 and 2.0.0 are the same version", not update.is_newer("2.0", "2.0.0"))
    check("a v prefix is ignored", update.is_newer("v2.0", "1.9.9"))
    check("an unreadable version counts as zero", update.version_tuple("nonsense") == (0,))
    check(
        "this copy has a version in VERSION",
        update.version_tuple(update.current_version()) != (0,),
        update.current_version(),
    )


# --------------------------------------------------------------------- #
def test_manifest() -> None:
    print("the version file")
    real_open = update._open
    try:
        update._open = lambda url, limit: fake_manifest(
            {"version": "9.9.9", "url": "https://example.com/app.zip", "notes": "newer"}
        )
        found = update.check("https://example.com/version.json")
        check("a newer version is offered", found["available"] is True, str(found["latest"]))
        check("the download link comes back", found["url"] == "https://example.com/app.zip")
        check("the notes come back", found["notes"] == "newer")

        update._open = lambda url, limit: fake_manifest(
            {"version": update.current_version(), "url": "https://example.com/app.zip"}
        )
        check(
            "this same version is not offered",
            update.check("https://example.com/v.json")["available"] is False,
        )

        update._open = lambda url, limit: fake_manifest(
            {"version": "0.9.0", "url": "https://example.com/app.zip"}
        )
        older = update.check("https://example.com/v.json")
        check("an older published version is not offered", older["available"] is False)
        check("and the page is told this copy is ahead", older["ahead"] is True, str(older))

        update._open = lambda url, limit: fake_manifest({"url": "https://example.com/app.zip"})
        try:
            update.check("https://example.com/v.json")
            check("a version file with no version is refused", False, "it was accepted")
        except update.UpdateError as exc:
            check(
                "a version file with no version is refused",
                "version" in str(exc).lower(),
                str(exc).splitlines()[0],
            )

        update._open = lambda url, limit: fake_manifest({"version": "2.0"})
        try:
            update.check("https://example.com/v.json")
            check("a version file with no download is refused", False, "it was accepted")
        except update.UpdateError as exc:
            check(
                "a version file with no download is refused",
                "'url'" in str(exc),
                str(exc).splitlines()[0],
            )

        update._open = lambda url, limit: io.BytesIO(b"not json at all")
        try:
            update.check("https://example.com/v.json")
            check("a damaged version file is refused", False, "it was accepted")
        except update.UpdateError as exc:
            check("a damaged version file is refused", "json" in str(exc).lower(), str(exc)[:80])
    finally:
        update._open = real_open

    print("with no link configured")
    previous = os.environ.pop("UPDATE_URL", None)
    try:
        found = update.check()
        check("nothing is checked", found["configured"] is False)
        check("nothing is offered", found["available"] is False)
        check("the status says so too", update.status()["configured"] is False)
        try:
            update.read_manifest()
            check("installing is refused without a link", False, "it was accepted")
        except update.UpdateError as exc:
            check(
                "installing is refused without a link",
                "UPDATE_URL" in str(exc),
                str(exc).splitlines()[0],
            )
    finally:
        if previous is not None:
            os.environ["UPDATE_URL"] = previous

    try:
        update.read_manifest("ftp://example.com/v.json")
        check("a non-web link is refused", False, "it was accepted")
    except update.UpdateError as exc:
        check("a non-web link is refused", "http" in str(exc).lower(), str(exc)[:80])


# --------------------------------------------------------------------- #
def build_zip(path: pathlib.Path, files: dict[str, str]) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        for name, text in files.items():
            archive.writestr(name, text)


def test_install() -> None:
    print("installing into a copy of the app")
    with tempfile.TemporaryDirectory() as workspace:
        room = pathlib.Path(workspace)
        app = room / "app"
        app.mkdir()
        (app / "VERSION").write_text("1.0.0\n", encoding="utf-8")
        (app / ".env").write_text("LENS_TOKEN=keep-me\n", encoding="utf-8")
        (app / "webapp.py").write_text("# old\n", encoding="utf-8")
        (app / "captured_photos").mkdir()
        (app / "captured_photos" / "old.jpg").write_bytes(b"photo")

        good = room / "good.zip"
        build_zip(good, {"webapp.py": "# new\n", "VERSION": "2.0.0\n", "update.py": "# module\n"})

        real_download = update.download
        try:
            update.download = lambda url, destination, sha="": _stub(good, destination)
            # Exactly the shape `check()` returns, which is what the dashboard and
            # the exe hand to install(). 'latest', not 'version'.
            result = update.install(
                {"latest": "2.0.0", "url": "https://example.com/good.zip"}, app_dir=app
            )

            check("the new files are in place", (app / "webapp.py").read_text() == "# new\n")
            check("a file the update added comes too", (app / "update.py").is_file())
            check("the version moves on", (app / "VERSION").read_text().strip() == "2.0.0")
            check("the .env is untouched", (app / ".env").read_text().strip() == "LENS_TOKEN=keep-me")
            check("the photos are untouched", (app / "captured_photos" / "old.jpg").is_file())
            check("it says to restart", "restart" in result["message"].lower(), result["message"])
            check("running from source needs no swap script", result["script"] == "", result["script"])

            empty = room / "empty.zip"
            build_zip(empty, {"readme.txt": "nothing useful here"})
            update.download = lambda url, destination, sha="": _stub(empty, destination)
            try:
                update.install({"version": "3.0.0", "url": "https://example.com/empty.zip"}, app_dir=app)
                check("a zip with no app in it is refused", False, "it was accepted")
            except update.UpdateError as exc:
                check("a zip with no app in it is refused", "webapp.py" in str(exc), str(exc)[:80])

            wrong = room / "wrong.zip"
            build_zip(wrong, {"webapp.py": "# x\n", "VERSION": "0.1.0\n"})
            update.download = lambda url, destination, sha="": _stub(wrong, destination)
            try:
                update.install({"version": "4.0.0", "url": "https://example.com/wrong.zip"}, app_dir=app)
                check("a mismatched version is refused", False, "it was accepted")
            except update.UpdateError as exc:
                check("a mismatched version is refused", "0.1.0" in str(exc), str(exc)[:90])

            packaged = room / "packaged.zip"
            build_zip(packaged, {"DroneSurvey.exe": "MZ", "NEW-VERSION.txt": "new"})
            update.download = lambda url, destination, sha="": _stub(packaged, destination)
            try:
                update.install({"latest": "5.0.0", "url": "https://example.com/packaged.zip"}, app_dir=app)
                check("an .exe build is not copied into a source folder", False, "it was accepted")
            except update.UpdateError as exc:
                check(
                    "an .exe build is not copied into a source folder",
                    "packaged" in str(exc),
                    str(exc)[:90],
                )
        finally:
            update.download = real_download


def test_swap_script() -> None:
    """The batch file that does the swap, without running it."""
    print("the swap script")
    with tempfile.TemporaryDirectory() as workspace:
        room = pathlib.Path(workspace)
        app = room / "DroneSurvey"
        app.mkdir()
        (app / "DroneSurvey.exe").write_bytes(b"MZ")

        script = update._write_swap_script(app, room / "DroneSurvey-update")
        text = script.read_text(encoding="utf-8")

        check("it is written next to the app", script.is_file() and script.parent == room, str(script))
        check(
            "it pauses before renaming, with no poll loop that could hang",
            ":wait" not in text and "ping.exe" in text,
            "a wait loop is still in the script",
        )
        check("it retries the folder move", ":try_old" in text and ":try_new" in text, "no retries")
        check("it keeps a log", "update-log.txt" in text, "no update-log.txt")
        check("it starts the app again", 'start ""' in text, "it would leave nothing running")
        check("it takes the old version back out of the way", "DroneSurvey-old" in text)
        check("line endings are plain CRLF", b"\r\r" not in script.read_bytes(), "no doubled CR")


def _stub(archive: pathlib.Path, destination: pathlib.Path) -> pathlib.Path:
    """Copy a prepared zip where the downloader would have put it."""
    destination.write_bytes(archive.read_bytes())
    return destination


# --------------------------------------------------------------------- #
def test_routes() -> None:
    print("the dashboard and the terminal")
    import webapp

    client = webapp.app.test_client()
    response = client.get("/api/update")
    body = response.get_json() or {}
    check("/api/update answers", response.status_code == 200, str(response.status_code))
    check(
        "it names this copy's version",
        body.get("current") == update.current_version(),
        str(body.get("current")),
    )
    check("it says whether a link is configured", "configured" in body, str(sorted(body)))

    remote = {"REMOTE_ADDR": "192.168.1.50"}
    check(
        "a phone cannot read the update state",
        client.get("/api/update", environ_base=remote).status_code == 401,
        str(client.get("/api/update", environ_base=remote).status_code),
    )
    check(
        "a phone cannot install an update",
        client.post("/api/update/apply", environ_base=remote, json={}).status_code == 401,
        "a phone reached the update route",
    )

    import main as main_module

    check("--update is an option of main.py", main_module.parse_args(["--update"]).update is True)


# --------------------------------------------------------------------- #
def run() -> int:
    test_versions()
    test_manifest()
    test_install()
    test_swap_script()
    test_routes()

    print()
    if failures:
        print(f"  {len(failures)} of the update checks failed:")
        for failure in failures:
            print(f"    {failure}")
        return 1
    print("  the update function works: versions, version file, install, routes.")
    return 0


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(
        description="Check the update function without the internet. Writes nothing outside a temp folder."
    )
    parser.parse_args()
    raise SystemExit(run())
