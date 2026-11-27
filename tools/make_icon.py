"""
tools/make_icon.py
==================
Draw the app icon (`assets/drone.ico`) with the standard library only, so the
`.exe` build never depends on Pillow.

    python tools/make_icon.py

The picture is the same idea as the logo in the browser: a green drone ring with
four rotor ticks on a dark rounded square.
"""

from __future__ import annotations

import struct
from pathlib import Path

SIZE = 256
BG = (12, 17, 23)
ACCENT = (55, 211, 155)


def _round_rect_sdf(x: float, y: float, size: float, radius: float) -> float:
    dx = abs(x - size / 2) - (size / 2 - radius)
    dy = abs(y - size / 2) - (size / 2 - radius)
    outside = (max(dx, 0) ** 2 + max(dy, 0) ** 2) ** 0.5
    return outside + min(max(dx, dy), 0) - radius


def _alpha(sdf: float) -> float:
    """1 inside the shape, 0 outside, soft over one pixel."""
    return max(0.0, min(1.0, 0.5 - sdf))


def _blend(base: tuple[float, float, float], colour, alpha: float):
    return tuple(base[i] * (1 - alpha) + colour[i] * alpha for i in range(3))


def make_pixels() -> list[tuple[int, int, int, int]]:
    pixels: list[tuple[int, int, int, int]] = []
    for y in range(SIZE):
        for x in range(SIZE):
            # rounded square backdrop
            shape = _alpha(_round_rect_sdf(x + 0.5, y + 0.5, SIZE, 54))
            colour = (0.0, 0.0, 0.0)
            alpha = shape
            if shape > 0:
                colour = _blend((BG[0], BG[1], BG[2]), (30, 42, 54), 0.0)
            # ring
            distance = ((x - SIZE / 2) ** 2 + (y - SIZE / 2) ** 2) ** 0.5
            ring = _alpha(abs(distance - 66) - 6)
            if ring > 0:
                colour = _blend(colour, ACCENT, ring * shape)
            # centre dot
            dot = _alpha(distance - 17)
            if dot > 0:
                colour = _blend(colour, ACCENT, dot * shape)
            # four rotor ticks
            for cx, cy in ((128, 40), (128, 216), (40, 128), (216, 128)):
                if abs(x - cx) <= 7 and abs(y - cy) <= 17:
                    colour = _blend(colour, ACCENT, shape)
                elif abs(y - cy) <= 7 and abs(x - cx) <= 17:
                    colour = _blend(colour, ACCENT, shape)
            pixels.append(
                (int(colour[0]), int(colour[1]), int(colour[2]), int(alpha * 255))
            )
    return pixels


def write_ico(path: Path, pixels: list[tuple[int, int, int, int]]) -> None:
    # 32-bit BMP: rows bottom-up, BGRA; AND mask marks fully transparent pixels.
    pixels = list(reversed(pixels))
    rows = []
    for y in range(SIZE):
        row = bytearray()
        for x in range(SIZE):
            r, g, b, a = pixels[y * SIZE + x]
            row += bytes((b, g, r, a))
        rows.append(bytes(row))
    pixel_data = b"".join(rows)

    mask_row_bytes = (SIZE + 31) // 32 * 4  # 1 bit per pixel, padded to 4 bytes
    mask = bytearray()
    for y in range(SIZE):
        line = bytearray(mask_row_bytes)
        for x in range(SIZE):
            if pixels[y * SIZE + x][3] == 0:
                line[x // 8] |= 0x80 >> (x % 8)
        mask += line

    header = struct.pack(
        "<IiiHHIIiiII",
        40,          # header size
        SIZE,        # width
        SIZE * 2,    # height includes the AND mask
        1,           # planes
        32,          # bits per pixel
        0,           # no compression
        len(pixel_data) + len(mask),
        0,
        0,
        0,
        0,
    )
    image = header + pixel_data + bytes(mask)

    directory = struct.pack("<BBBBHHII", 0, 0, 0, 0, 1, 32, len(image), 22)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(struct.pack("<HHH", 0, 1, 1) + directory + image)


if __name__ == "__main__":
    target = Path(__file__).resolve().parent.parent / "assets" / "drone.ico"
    write_ico(target, make_pixels())
    print(f"wrote {target} ({target.stat().st_size / 1024:.0f} KB)")
