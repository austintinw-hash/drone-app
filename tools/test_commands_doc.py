"""
tools/test_commands_doc.py
==========================
Check that every command in `commands.txt` still exists, so the cheat sheet
cannot quietly rot away from the code.

    .venv\\Scripts\\python.exe tools\\test_commands_doc.py

For each command line in the file this checks:

  * the script or launcher it names exists;
  * `--help` succeeds - the only thing ever executed, the documented command
    itself is never run;
  * every `--flag` it shows appears in that help;
  * a value given to a flag with fixed choices (`--mode mock`) is one of them;
  * a bare-word positional (`... full`) is one of the listed choices;
  * for scripts with no argument parser at all (`tools/sitl_check.py`, which
    would start flying on `--help`), the doc shows no flags for them. Seeing a
    flag there is the prompt to give the script a real parser first.

Format rule: a note for the reader may follow a command after a gap of three or
more spaces, exactly like the aligned columns in the file. Only the text before
that gap is treated as the command.

Exit code: 0 = every command in the file is valid, 1 = something rotted.
"""

from __future__ import annotations

import argparse
import re
import shlex
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "commands.txt"

# Every script the cheat sheet may name, and whether `<script> --help` is safe.
SCRIPTS: dict[str, bool] = {
    "main.py": True,
    "webapp.py": True,
    "tools/test_commands_doc.py": True,
    "tools/test_lens.py": True,
    "tools/make_release.py": True,
    "tools/fetch_pictures.py": True,
    "tools/augment_pictures.py": True,
    "tools/sitl_check.py": False,       # takes only an address; would start flying
    "tools/sitl_flight_test.py": True,
    "sitl/router.py": False,            # fixed ports, no arguments
}

# Commands that are files rather than scripts: they only have to exist.
LAUNCHERS = (
    "start_app.bat",
    "start_sim.bat",
    "stop_sim.bat",
    "build_exe.bat",
    "make_share_zip.bat",
)

# Both spellings the project's own docs use for "the venv interpreter".
VENV_PYTHON = {
    "win32": r".venv\Scripts\python.exe",
    "other": ".venv/bin/python",
}

# The words a line can start with when it is meant to be a command.
STARTS = frozenset({"PYTHON", "python", "python3", "bash"} | set(SCRIPTS) | set(LAUNCHERS))

NOTE_GAP = re.compile(r"\s{3,}")
FLAG = re.compile(r"^--[A-Za-z0-9][\w-]*$")
BARE_WORD = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")
CHOICES = re.compile(r"\{([^{}]+)\}")


class Command:
    """One parsed line from the cheat sheet."""

    def __init__(self, line_no: int, text: str) -> None:
        self.line_no = line_no
        self.text = text
        self.problem: str | None = None

    def fail(self, why: str) -> None:
        self.problem = why


def _split(text: str) -> list[str]:
    """Tokenise a documented command, treating both venv spellings as PYTHON."""
    normalised = text.replace(VENV_PYTHON["win32"], "PYTHON")
    normalised = normalised.replace(VENV_PYTHON["other"], "PYTHON")
    return shlex.split(normalised)


def read_commands(doc: Path) -> list[Command]:
    """Pull the runnable lines out of the cheat sheet."""
    found: list[Command] = []
    for number, raw in enumerate(doc.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = raw.strip()
        if not stripped or stripped.startswith(("#", "=", "-", "[", "|")):
            continue
        text = NOTE_GAP.split(stripped, maxsplit=1)[0].strip()
        if not text:
            continue
        head = text.split()[0]
        file_like = head.endswith((".py", ".bat"))
        if head not in STARTS and not file_like:
            continue  # prose, not a command
        if head in SCRIPTS and text == head:
            continue  # a bare script name is a heading (section 8 lists them)
        try:
            _split(text)
        except ValueError as exc:
            # Looks like a command but will not tokenise: an unbalanced quote.
            broken = Command(number, text)
            broken.fail(f"cannot parse this line ({exc})")
            found.append(broken)
            continue
        found.append(Command(number, text))
    return found


def probe_help(script: str, cache: dict[str, str | None]) -> str | None:
    """`--help` output for a script, or None if it failed. Cached per script."""
    if script in cache:
        return cache[script]
    result = subprocess.run(
        [sys.executable, str(ROOT / script), "--help"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=180,
    )
    text = (result.stdout or "") + (result.stderr or "")
    cache[script] = text if result.returncode == 0 and "usage:" in text.lower() else None
    return cache[script]


def flag_choices(help_text: str) -> tuple[dict[str, set[str]], set[str]]:
    """Choices for each `--flag`, plus the choices that belong to positionals.

    argparse prints them as `--mode {mock,real}` in the usage block, so a group
    only counts for the flag immediately before it - otherwise `--connection`
    would inherit `--mode`'s choices from the same line.
    """
    wanted: dict[str, set[str]] = {}
    for name, group in re.findall(r"(--[A-Za-z0-9][\w-]*)\s+\{([^{}]+)\}", help_text):
        values = {value.strip() for value in group.split(",") if value.strip()}
        wanted.setdefault(name, set()).update(values)

    # Whatever is left over is a positional's choices, e.g. `[{full,abort,all}]`.
    without_flags = re.sub(r"--[A-Za-z0-9][\w-]*\s+\{[^{}]+\}", "", help_text)
    positionals = {
        value.strip()
        for group in CHOICES.findall(without_flags)
        for value in group.split(",")
        if value.strip()
    }
    return wanted, positionals


def check_module(command: Command, tokens: list[str]) -> None:
    """`python -m pip install -r ...` - probe the module and its subcommand."""
    rest = tokens[1:]
    if len(rest) < 3 or rest[0] != "-m":
        command.fail("cannot tell which module this runs")
        return

    module, after = rest[1], rest[2:]
    probe = [module]
    if after and BARE_WORD.fullmatch(after[0]) and "." not in after[0]:
        probe.append(after[0])                      # e.g. pip install

    result = subprocess.run(
        [sys.executable, "-m", *probe, "--help"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=180,
    )
    text = (result.stdout or "") + (result.stderr or "")
    if result.returncode != 0 or "usage:" not in text.lower():
        command.fail(f"`python -m {' '.join(probe)} --help` failed")
        return

    for token in after[len(probe) - 1:]:
        if token.startswith("-") and token not in text:
            command.fail(f"{token} is not in `python -m {' '.join(probe)} --help`")


def check_script(command: Command, script: str, args: list[str], cache: dict[str, str | None]) -> None:
    if not (ROOT / script).exists():
        command.fail(f"{script} does not exist (moved or renamed?)")
        return
    if script not in SCRIPTS:
        command.fail(f"{script} is not in SCRIPTS - add it, saying whether --help is safe")
        return

    if not SCRIPTS[script]:
        flags = [token for token in args if token.startswith("-")]
        if flags:
            command.fail(
                f"{script} has no argument parser, so {flags[0]} cannot be checked - "
                "give it one, or drop the flag from the doc"
            )
        return

    help_text = probe_help(script, cache)
    if help_text is None:
        command.fail(f"`{script} --help` failed")
        return

    choices, positional_choices = flag_choices(help_text)
    index = 0
    while index < len(args):
        token = args[index]
        if FLAG.fullmatch(token):
            if token not in help_text:
                command.fail(f"{token} is not an option of {script}")
                return
            value = args[index + 1] if index + 1 < len(args) else None
            if value is not None and not value.startswith("-"):
                if choices.get(token) and value not in choices[token]:
                    command.fail(
                        f"{token} {value} is not allowed - "
                        f"choices are {','.join(sorted(choices[token]))}"
                    )
                    return
                index += 2
                continue
        elif BARE_WORD.fullmatch(token) and positional_choices and token not in positional_choices:
            command.fail(
                f"'{token}' is not one of the choices "
                f"{','.join(sorted(positional_choices))}"
            )
            return
        index += 1


def check_file(command: Command, name: str) -> None:
    path = ROOT / name
    if not path.exists():
        command.fail(f"{name} does not exist (moved or renamed?)")


def check_command(command: Command, cache: dict[str, str | None]) -> None:
    """Dispatch one parsed command to the right kind of check."""
    tokens = _split(command.text)
    first = tokens[0]

    if first == "bash":
        if len(tokens) > 1 and tokens[1] in LAUNCHERS:
            check_file(command, tokens[1])
        else:
            name = tokens[1] if len(tokens) > 1 else ""
            command.fail(f"`bash {name}` is not a launcher I know")
    elif first in ("PYTHON", "python", "python3"):
        if len(tokens) < 2:
            command.fail("no script after the interpreter")
        elif tokens[1] == "-m":
            check_module(command, tokens)
        else:
            check_script(command, tokens[1], tokens[2:], cache)
    elif first in LAUNCHERS:
        check_file(command, first)
    else:
        command.fail(
            f"nothing knows how to check '{first}' - add it to SCRIPTS or LAUNCHERS"
        )


def run(doc: Path) -> int:
    if not doc.exists():
        print(f"  !! {doc.name} is missing", flush=True)
        return 1

    commands = read_commands(doc)
    cache: dict[str, str | None] = {}
    width = max((len(command.text) for command in commands), default=0)

    for command in commands:
        if not command.problem:  # lines that failed to parse already have a reason
            check_command(command, cache)
        print(f"  [{'FAIL' if command.problem else ' ok '}] {command.text:<{width}}", end="", flush=True)
        print(f"  <- {command.problem}" if command.problem else "", flush=True)

    broken = [command for command in commands if command.problem]
    print(flush=True)
    if broken:
        print(f"  {len(broken)} of {len(commands)} commands no longer work:", flush=True)
        for command in broken:
            print(f"    line {command.line_no}: {command.problem}", flush=True)
        return 1
    print(f"  all {len(commands)} commands in {doc.name} still work.", flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check every command in commands.txt still runs --help."
    )
    parser.add_argument("--doc", type=Path, default=DOC, help="cheat sheet to check")
    args = parser.parse_args(argv)
    return run(args.doc)


if __name__ == "__main__":
    raise SystemExit(main())
