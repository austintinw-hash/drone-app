"""
tools/test_all.py
=================
Test every part of the app and every tool, in one command, without writing a
single file.

    .venv\\Scripts\\python.exe tools\\test_all.py
    .venv\\Scripts\\python.exe main.py --test-all      (same thing)

What it does:

  * compiles every Python file of ours in memory - `compile()` builds a code
    object and touches no disk, so no `__pycache__` appears;
  * runs `--help` on each tool that has an argument parser;
  * names the tools it only compiles, because running them would write a file
    (`make_icon` -> assets/drone.ico, `sitl_camera` -> a photo) or take off
    (`sitl_check`);
  * runs `tools/test_commands_doc.py`, `tools/test_lens.py` and
    `tools/test_update.py` in their own processes - all three keep scratch files
    in a temporary folder that deletes itself;
  * reads the model in `TM_MODEL_URL` to prove it still answers.

Deliberately never run here: `tools/fetch_pictures.py` (downloads into
`pictures/`), `tools/make_share_zip.py` (writes a zip), and the simulator
harness (needs a live simulator).

Exit code: 0 = everything passed, 1 = something failed.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# Folders that hold generated output rather than source.
NOT_SOURCE = {
    ".venv",
    "venv",
    "dist",
    "build",
    "__pycache__",
    ".freebuff",
    ".cloud-attachments",
    "pictures",
    "captured_photos",
    "logs",
}

# Tools that can safely be asked for their `--help`.
HELP_TOOLS = (
    "tools/fetch_pictures.py",
    "tools/make_share_zip.py",
    "tools/make_release.py",
    "tools/sitl_flight_test.py",
    "tools/test_commands_doc.py",
    "tools/test_lens.py",
    "tools/test_update.py",
)

# Tools this only compiles, because running them does real work.
NOT_RUN = (
    "tools/make_icon.py",
    "tools/sitl_camera.py",
    "tools/sitl_check.py",
    "sitl/router.py",
)


def section(title: str) -> None:
    """A banner, in the same style the rest of the app prints."""
    print(flush=True)
    print("=" * 70, flush=True)
    print(f" {title}", flush=True)
    print("=" * 70, flush=True)


def project_sources() -> list[Path]:
    """Every Python file of ours, in a stable order."""
    return sorted(
        path
        for path in ROOT.rglob("*.py")
        if not NOT_SOURCE & set(path.relative_to(ROOT).parts)
    )


def run_script(script: str, *extra: str) -> tuple[bool, str]:
    """Run a script in its own process and return (did it succeed, output)."""
    try:
        finished = subprocess.run(
            [sys.executable, str(ROOT / script), *extra],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=300,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    return finished.returncode == 0, (finished.stdout or "") + (finished.stderr or "")


def last_line(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else "no output"


def run_all_tests() -> int:
    """Check every file, tool and test, writing nothing to disk."""
    section("TEST EVERYTHING")
    print("  read-only: this run writes no photos, zips, logs or caches.", flush=True)

    results: list[tuple[str, bool, str]] = []

    sources = project_sources()
    broken: list[str] = []
    for path in sources:
        try:
            compile(path.read_text(encoding="utf-8", errors="replace"), str(path), "exec")
        except SyntaxError as exc:
            broken.append(f"{path.relative_to(ROOT)} line {exc.lineno}: {exc.msg}")
    results.append(
        (
            f"all {len(sources)} Python files compile",
            not broken,
            "; ".join(broken[:3]) if broken else "clean",
        )
    )

    for tool in HELP_TOOLS:
        ok, text = run_script(tool, "--help")
        good = ok and "usage:" in text.lower()
        results.append((f"{tool} --help", good, "usage printed" if good else last_line(text)))

    for tool in NOT_RUN:
        results.append((f"{tool} is present", (ROOT / tool).is_file(), "not run on purpose"))

    ok, text = run_script("tools/test_commands_doc.py")
    results.append(("tools/test_commands_doc.py", ok, last_line(text)))

    ok, text = run_script("tools/test_lens.py")
    results.append(("tools/test_lens.py", ok, last_line(text)))

    ok, text = run_script("tools/test_update.py")
    results.append(("tools/test_update.py", ok, last_line(text)))

    model_url = ""
    try:
        from config import ConfigError, Settings

        try:
            model_url = (Settings.from_env().tm_model_url or "").strip()
        except ConfigError as exc:
            results.append(("TM_MODEL_URL in .env", False, str(exc).splitlines()[0] or "unreadable"))
    except ImportError as exc:
        results.append(("config.py imports", False, str(exc)))

    if model_url:
        try:
            from lens import LensError, probe_model, split_model_urls

            urls = split_model_urls(model_url)
            details = [probe_model(url) for url in urls]
            labels = {label for one in details for label in one["labels"]}
            assert isinstance(labels, set)
            which = "model" if len(urls) == 1 else f"{len(urls)} models"
            results.append(
                (
                    "the published model answers",
                    bool(labels),
                    f"{len(labels)} classes from {which}, {details[0]['image_size']} px",
                )
            )
        except LensError as exc:
            results.append(("the published model answers", False, exc.message))
        except Exception as exc:  # noqa: BLE001 - any surprise is a FAIL line
            results.append(("the published model answers", False, str(exc)))

    section("RESULTS")
    for name, ok, detail in results:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}: {detail}", flush=True)

    failures = [name for name, ok, _ in results if not ok]
    print(flush=True)
    if failures:
        print(f"  {len(failures)} of {len(results)} checks failed.", flush=True)
        return 1
    print(
        f"  all {len(results)} checks passed. Compiled only, never run (they write"
        f" or fly): {', '.join(NOT_RUN)}",
        flush=True,
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Test every file, tool and test in one go. Writes no files."
    )
    parser.parse_args(argv)
    return run_all_tests()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
