"""A pretend camera, used by `tools/sitl_flight_test.py`.

The app takes its photos by running whatever is in ``CAMERA_CAPTURE_COMMAND``,
so this file is written to look exactly like a real one: it gets a destination
path and it must put an image there. No simulator camera exists, so it copies
the first photo in ``sample_photos/`` (or draws a test image when that folder is
empty).

    python tools/sitl_camera.py <output file>

You do not need this for a real drone: use ``rpicam-still``, ``gphoto2`` or
whatever the camera needs. It exists purely so the flight test can prove the
photo step runs *while flying*.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from camera import _draw_test_scene, _png_bytes  # noqa: E402
from paths import SAMPLE_PHOTOS  # noqa: E402

WANTED = {".png", ".jpg", ".jpeg", ".webp"}


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("usage: sitl_camera.py <output file>", file=sys.stderr)
        return 2

    target = Path(argv[1])
    target.parent.mkdir(parents=True, exist_ok=True)

    samples: list[Path] = []
    if SAMPLE_PHOTOS.is_dir():
        samples = sorted(
            path for path in SAMPLE_PHOTOS.iterdir() if path.suffix.lower() in WANTED
        )
    if samples:
        shutil.copyfile(samples[0], target)
        print(f"  [camera command] copied {samples[0].name} to {target.name}")
        return 0

    width, height = 320, 240
    target.write_bytes(
        _png_bytes(
            width, height, lambda x, y: _draw_test_scene(x, y, width, height, seed=3)
        )
    )
    print(f"  [camera command] drew {target.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
