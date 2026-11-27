"""
tools/augment_pictures.py
=========================
Spin the training photos so Teachable Machine sees each subject from every side.

    python tools/augment_pictures.py                # every class, 0/90/180/270
    python tools/augment_pictures.py --zip          # also pictures-rotated.zip
    python tools/augment_pictures.py --force        # redo copies already there
    python tools/augment_pictures.py --angles 0,90,180

Why: a phone held sideways, or a plant photographed from the other side, is the
same class but a different picture. Four rotations teach the subject instead of
the camera angle.

The copies go in `pictures/_rotated/<class>/` - a folder the fetcher and the
zip maker both ignore, because they skip anything starting with `_`. Re-running
this is therefore safe: photos already turned are left alone unless --force.

Each copy is re-saved at --max-edge pixels (default 448) because the model only
ever sees 224x224. That keeps `pictures-rotated.zip` small enough to upload to
Teachable Machine in one go.
"""

from __future__ import annotations

import argparse
import sys
import zipfile
from pathlib import Path

try:
    from PIL import Image
except ImportError:  # pragma: no cover - only when Pillow is missing
    print("This tool needs Pillow:  pip install pillow")
    raise SystemExit(1)

ROOT = Path(__file__).resolve().parents[1]
PICTURES = ROOT / "pictures"
PHOTO_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}
DEFAULT_ANGLES = "0,90,180,270"


def class_folders(root: Path) -> list[Path]:
    """One folder per class, ignoring the ones this tool and the fetcher make."""
    return sorted(
        path
        for path in root.iterdir()
        if path.is_dir() and not path.name.startswith(("_", "."))
    )


def photos_in(folder: Path) -> list[Path]:
    return sorted(
        path for path in folder.iterdir() if path.is_file() and path.suffix.lower() in PHOTO_SUFFIXES
    )


def copy_name(photo: Path, angle: int) -> str:
    """`012_robin.jpg` at 90 degrees becomes `012_robin_r090.jpg`."""
    return f"{photo.stem}_r{angle:03d}.jpg"


def turn(photo: Path, out_dir: Path, angles: list[int], max_edge: int, quality: int, force: bool) -> tuple[int, int]:
    """Write every rotation of one photo. Returns (written, already there)."""
    try:
        with Image.open(photo) as original:
            image = original.convert("RGB")
    except Exception as exc:  # a broken file is fetch_pictures.py's problem
        print(f"   ! skipped {photo.name}: {exc}")
        return 0, 0

    written = skipped = 0
    for angle in angles:
        target = out_dir / copy_name(photo, angle)
        if target.exists() and not force:
            skipped += 1
            continue
        # PIL turns anticlockwise, so -angle is the clockwise turn a sideways
        # phone makes.
        turned = image if angle == 0 else image.rotate(-angle, expand=True)
        if max_edge and max(turned.size) > max_edge:
            turned = turned.copy()
            turned.thumbnail((max_edge, max_edge), Image.LANCZOS)
        turned.save(target, "JPEG", quality=quality, optimize=True, progressive=True)
        written += 1
    return written, skipped


def make_zip(source: Path, target: Path) -> Path:
    """Zip `_rotated/` with one folder per class at the top, as TM expects."""
    folders = class_folders(source)
    if not folders:
        raise SystemExit(f"There are no class folders in {source}.")
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for folder in folders:
            for photo in photos_in(folder):
                archive.write(photo, f"{folder.name}/{photo.name}")
    return target


def parse_angles(text: str) -> list[int]:
    angles: list[int] = []
    for chunk in text.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        try:
            angle = int(chunk)
        except ValueError:
            raise SystemExit(f"--angles wants whole degrees, not {chunk!r}.")
        if not 0 <= angle < 360:
            raise SystemExit(f"--angles has to be between 0 and 359, not {angle}.")
        if angle not in angles:
            angles.append(angle)
    if not angles:
        raise SystemExit("--angles needs at least one number, for example 0,90,180,270.")
    return angles


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Write rotated copies of every class folder, ready to upload to Teachable Machine."
        )
    )
    parser.add_argument(
        "--source",
        type=Path,
        default=PICTURES,
        metavar="DIR",
        help="the class folders to read (default: pictures)",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=PICTURES / "_rotated",
        metavar="DIR",
        help="where the turned copies go (default: pictures/_rotated)",
    )
    parser.add_argument(
        "--angles",
        default=DEFAULT_ANGLES,
        metavar="LIST",
        help=f"which rotations to write (default: {DEFAULT_ANGLES})",
    )
    parser.add_argument(
        "--max-edge",
        type=int,
        default=448,
        metavar="PIXELS",
        help="shrink copies to at most this many pixels (default 448; 0 keeps them)",
    )
    parser.add_argument(
        "--quality",
        type=int,
        default=88,
        metavar="1-100",
        help="JPEG quality for the copies (default 88)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="redo copies that already exist",
    )
    parser.add_argument(
        "--zip",
        action="store_true",
        help="also write pictures-rotated.zip for the Teachable Machine upload",
    )
    args = parser.parse_args(argv)

    source = Path(args.source)
    out = Path(args.out)
    if not source.is_dir():
        print(f"No folder at {source}. Run tools/fetch_pictures.py first.")
        return 1
    folders = class_folders(source)
    if not folders:
        print(f"{source} has no class folders. Run tools/fetch_pictures.py first.")
        return 1

    angles = parse_angles(args.angles)
    total_photos = total_copies = total_skipped = 0
    print(f"Turning {len(angles)} angles ({', '.join(str(a) for a in angles)}) into {out}")
    for folder in folders:
        photos = photos_in(folder)
        if not photos:
            print(f"   {folder.name}: empty")
            continue
        target_dir = out / folder.name
        target_dir.mkdir(parents=True, exist_ok=True)
        written = skipped = 0
        for photo in photos:
            more, already = turn(photo, target_dir, angles, args.max_edge, args.quality, args.force)
            written += more
            skipped += already
        note = f", {skipped} already there" if skipped else ""
        print(f"   {folder.name}: {len(photos)} photos -> {written} copies{note}")
        total_photos += len(photos)
        total_copies += written
        total_skipped += skipped

    size = sum(path.stat().st_size for path in out.rglob("*.jpg"))
    print(
        f"\n{total_copies} copies from {total_photos} photos, "
        f"{size / 1_048_576:.0f} MB in {out}"
    )
    if args.zip:
        print(f"Wrote {make_zip(out, ROOT / 'pictures-rotated.zip')}")
    else:
        print("Run with --zip when you are ready to upload to Teachable Machine.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
