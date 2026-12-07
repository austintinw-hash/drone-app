"""
camera.py
=========
Getting a photo file for every stop on the route.

Three ways to get a picture, all behind one method, ``capture()``:

    MockCamera    - draws a synthetic test image (pure Python, no camera, no
                    extra libraries) OR reuses real photos you drop into
                    `sample_photos/`. Perfect with DRONE_MODE=mock.
    CommandCamera - runs a command from your .env that saves a photo, e.g.
                    gphoto2 for a DSLR or rpicam-still for a Raspberry Pi
                    camera. This is the bridge to real hardware.

Every capture returns a Photo object with a path on disk, so the rest of the
app works with an ordinary file.
"""

from __future__ import annotations

import math
import os
import shlex
import shutil
import struct
import subprocess
import zlib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from config import Settings
from paths import SAMPLE_PHOTOS


class CameraError(Exception):
    """Raised when no photo could be produced."""


@dataclass
class Photo:
    """A single captured image."""

    path: Path
    captured_at: datetime
    waypoint_name: str

    @property
    def mime_type(self) -> str:
        """MIME type Gemini and Supabase need to know about."""
        suffix = self.path.suffix.lower()
        return {
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".webp": "image/webp",
        }.get(suffix, "image/png")

    def size_kb(self) -> float:
        return self.path.stat().st_size / 1024.0


# ===================================================================== #
#  A tiny PNG writer, so mock photos need no extra libraries
# ===================================================================== #
def _png_bytes(width: int, height: int, pixel) -> bytes:
    """Encode an RGB image as PNG using only the standard library.

    `pixel(x, y)` must return a `(r, g, b)` tuple for each coordinate.
    """
    raw = bytearray()
    for y in range(height):
        raw.append(0)  # PNG "filter type 0" = no filtering
        for x in range(width):
            raw.extend(pixel(x, y))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)  # 8-bit truecolour
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(bytes(raw), 6))
        + chunk(b"IEND", b"")
    )


def _draw_test_scene(x: int, y: int, width: int, height: int, seed: int) -> tuple[int, int, int]:
    """A simple pretend aerial view: sky, field, a stalk of grass, a flower.

    `seed` changes the colours and the plant position, so every photo is
    visibly different (handy when testing).
    """
    horizon = int(height * 0.55)
    # A pretend plant/animal blob in the lower half of the picture.
    plant_x = width // 2 + (seed * 13) % 60 - 30
    plant_base_y = height - 30

    if y < horizon:  # sky
        shade = y / horizon
        return (int(110 + 80 * shade), int(160 + 60 * shade), 235)
    # ground: green, darker as it comes closer
    depth = (y - horizon) / max(1, height - horizon)
    green = int(120 + 70 * depth) + (seed * 7) % 20
    red = int(60 + 30 * depth)

    # stem of the plant
    stem_x = plant_x + int(8 * math.sin((y - horizon) * 0.25))
    if abs(x - stem_x) <= 1 and plant_base_y - 55 < y < plant_base_y:
        return (40, 110, 40)
    # leaves: two soft blobs either side of the stem
    for side in (-1, 1):
        leaf_cx, leaf_cy = plant_x + side * 12, plant_base_y - 34
        if ((x - leaf_cx) ** 2) * 1.0 + ((y - leaf_cy) ** 2) * 3.0 < 110:
            return (30 + (seed * 5) % 40, 150, 60)
    # a small flower head on top, colour varies per waypoint
    if (x - plant_x) ** 2 + (y - (plant_base_y - 62)) ** 2 < 49:
        return (200, 90 + (seed * 23) % 120, 160)
    # a light patch of soil, so the image is not a flat colour
    if (x - (plant_x + 70)) ** 2 + (y - (plant_base_y + 5)) ** 2 < 400:
        return (150, 120, 90)
    return (red, min(green, 235), int(60 + 20 * depth))


class MockCamera:
    """Produces test photos: your own files if available, else drawn in Python.

    Drop real photos (bird, flower, tree ...) into ``sample_photos/`` and mock
    mode will use those instead of the drawn ones. That is the easiest way to
    see the Gemini identification step do something interesting.
    """

    def __init__(self, settings: Settings, output_dir: Path, sample_dir: Path | None = None) -> None:
        self.settings = settings
        self.output_dir = output_dir
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.sample_dir = sample_dir or SAMPLE_PHOTOS
        self._counter = 0

    def _sample_photos(self) -> list[Path]:
        if not self.sample_dir.is_dir():
            return []
        wanted = {".png", ".jpg", ".jpeg", ".webp"}
        return sorted(
            path for path in self.sample_dir.iterdir() if path.suffix.lower() in wanted
        )

    async def capture(self, index: int, waypoint_name: str) -> Photo:
        now = datetime.now()
        samples = self._sample_photos()

        if samples:
            source = samples[index % len(samples)]
            target = self.output_dir / f"{now:%Y%m%d_%H%M%S}_wp{index + 1:02d}{source.suffix.lower()}"
            shutil.copyfile(source, target)
            print(f"  [camera] copied sample photo {source.name} -> {target.name}", flush=True)
        else:
            target = self.output_dir / f"{now:%Y%m%d_%H%M%S}_wp{index + 1:02d}.png"
            width, height = 320, 240
            target.write_bytes(
                _png_bytes(
                    width,
                    height,
                    lambda x, y: _draw_test_scene(x, y, width, height, seed=index + 1),
                )
            )
            print(f"  [camera] drew test photo {target.name} (add real images to "
                  f"{self.sample_dir}/ for real identifications)", flush=True)

        self._counter += 1
        return Photo(path=target, captured_at=now, waypoint_name=waypoint_name)


class CommandCamera:
    """Real hardware: take a photo by running a command from your .env file.

    Set ``CAMERA_CAPTURE_COMMAND`` in .env with ``{output}`` where the file
    should be written, for example:

        # Raspberry Pi camera
        CAMERA_CAPTURE_COMMAND=rpicam-still --nopreview -o {output} --timeout 1500
        # Nikon/Canon DSLR through gphoto2
        CAMERA_CAPTURE_COMMAND=gphoto2 --capture-image-and-download --force-overwrite --filename {output}

    After the command finishes, this class waits for the file to appear and
    hands it to the rest of the app exactly like the mock camera does.
    """

    def __init__(self, settings: Settings, output_dir: Path, command: str, timeout_s: float = 30.0) -> None:
        if "{output}" not in command:
            raise CameraError(
                "CAMERA_CAPTURE_COMMAND must contain {output}, e.g. "
                "'rpicam-still -o {output}'."
            )
        self.settings = settings
        self.output_dir = output_dir
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.command = command
        self.timeout_s = timeout_s

    async def capture(self, index: int, waypoint_name: str) -> Photo:
        import asyncio

        now = datetime.now()
        target = self.output_dir / f"{now:%Y%m%d_%H%M%S}_wp{index + 1:02d}.jpg"
        # The path is pasted into a shell command, so it has to survive spaces:
        # "C:\Users\Me\My Photos\photo.jpg" is a very normal place to put
        # photos, and an unquoted path there silently writes nothing at all.
        # Quote the path unless the command already quoted {output} itself.
        quoted = f'"{target}"' if os.name == "nt" else shlex.quote(str(target))
        command = (
            self.command.replace('"{output}"', quoted)
            .replace("'{output}'", quoted)
            .replace("{output}", quoted)
        )
        print(f"  [camera] running: {command}", flush=True)
        completed = await asyncio.get_running_loop().run_in_executor(
            None,
            lambda: subprocess.run(  # noqa: S603 - the user's own configured command
                command, shell=True, capture_output=True, text=True, timeout=self.timeout_s
            ),
        )
        if completed.returncode != 0:
            raise CameraError(
                f"Camera command failed (exit {completed.returncode}):\n"
                f"{completed.stderr.strip() or completed.stdout.strip()}"
            )
        if not target.exists():
            raise CameraError(
                f"The camera command ran, but no file appeared at {target}. "
                "Check that {output} is used as the destination in the command."
            )
        return Photo(path=target, captured_at=now, waypoint_name=waypoint_name)


def create_camera(settings: Settings):
    """Pick a camera: mock drawing, or a real camera command when configured."""
    output_dir = Path(settings.photo_dir)

    if settings.is_mock:
        return MockCamera(settings, output_dir)

    command = os.getenv("CAMERA_CAPTURE_COMMAND", "").strip()
    if not command:
        raise CameraError(
            "Real drone mode needs a way to take photos.\n"
            "For the PX4 simulator, add this to your .env file:\n"
            "    CAMERA_CAPTURE_COMMAND=.venv\\Scripts\\python.exe tools\\sitl_camera.py {output}\n"
            "For real hardware use rpicam-still, gphoto2, or your camera's\n"
            "command, with {output} as the destination; or set DRONE_MODE=mock\n"
            "to test without hardware."
        )
    return CommandCamera(settings, output_dir, command)
