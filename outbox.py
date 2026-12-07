"""
outbox.py
=========
Sightings that were found while the internet was away.

The phone lens writes the photo, then a small record in `pending_sightings/`,
and only then tries Supabase. If the upload goes through the record is deleted;
if it does not, the record stays and is retried - immediately on the next save,
and every half minute by the web app's retry thread. Nothing is lost.

Duplicate protection: the local photo file name (`..._lens.jpg`) is unique, and
a retry first asks Supabase whether a row with that `photo_file` already
exists. A reply that never arrived therefore finds the first row and does not
add a second one, and the photo that attempt uploaded is reused instead of
being sent again.

The queue is plain JSON next to the app, so it can be read (and backed up) by a
person. It never leaves this computer except as the rows it uploads.
"""

from __future__ import annotations

import json
import threading
import uuid
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from config import Settings
from drone import Position
from paths import APP_DIR
from storage import SightingStore, SupabaseSetupError
from vision import Sighting

# One small JSON file per sighting, beside the app: it survives a crash in the
# middle of an upload, and deleting the app's temp files cannot lose it.
PENDING_DIR = APP_DIR / "pending_sightings"

# Only one flush at a time: the Save button and the retry thread must not both
# decide a row is missing and insert it twice.
_lock = threading.Lock()


def pending_count() -> int:
    """How many sightings are still waiting to reach Supabase."""
    return sum(1 for _ in PENDING_DIR.glob("*.json"))


def is_pending(sighting_id: str) -> bool:
    """True while this sighting is still waiting to upload."""
    return (PENDING_DIR / f"{sighting_id}.json").is_file()


def stage(
    sighting: Sighting,
    position: Position,
    photo_path: Path,
    mime_type: str,
    waypoint_name: str,
) -> str:
    """Write the record before the upload is attempted, so nothing can be lost.

    Returns the record's id, which is also its file name, for `is_pending`.
    """
    now = datetime.now(timezone.utc)
    record = {
        # Starts with the time, so the queue is oldest-first, and ends with a
        # random part, so two phones saving together cannot share a name.
        "id": f"{now:%Y%m%d%H%M%S%f}-{uuid.uuid4().hex[:8]}",
        "captured_at": now.isoformat(),
        "sighting": asdict(sighting),
        "position": asdict(position),
        "photo_path": str(Path(photo_path).resolve()),
        "mime_type": mime_type,
        "waypoint_name": waypoint_name,
    }
    PENDING_DIR.mkdir(parents=True, exist_ok=True)
    target = PENDING_DIR / f"{record['id']}.json"
    partial = target.with_suffix(".part")
    partial.write_text(json.dumps(record, indent=2), encoding="utf-8")
    partial.replace(target)  # never leave a half-written record behind
    return record["id"]


def flush(settings: Settings, wait: bool = True) -> dict:
    """Try every waiting sighting once; report what happened.

    `wait=False` is for a save request: if the retry thread already holds the
    queue, answer at once and let it do the work rather than making the phone
    wait. A failure on one record does not stop the others, so one bad row
    cannot hold up the rest.

    Nothing is sent in dry run: the queue belongs to real saves and is left for
    when the app is switched back to normal.
    """
    if settings.dry_run:
        return {"sent": 0, "left": pending_count(), "errors": []}

    if wait:
        _lock.acquire()
    elif not _lock.acquire(blocking=False):
        # The retry thread is already on the queue; do not make the phone wait.
        return {"sent": 0, "left": pending_count(), "errors": []}

    try:
        records = sorted(PENDING_DIR.glob("*.json"))
        if not records:
            return {"sent": 0, "left": 0, "errors": []}

        try:
            store = SightingStore(settings)
        except Exception as exc:  # noqa: BLE001 - missing package, bad key, ...
            return {"sent": 0, "left": len(records), "errors": [str(exc)]}

        sent = 0
        errors: list[str] = []
        for path in records:
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
                photo = Path(record["photo_path"])
                if not photo.is_file():
                    raise FileNotFoundError(f"the photo for this sighting is gone: {photo}")
                waypoint = record.get("waypoint_name") or "Phone lens"
                if store.row_for_photo(photo.name):
                    # The first attempt was written and only its answer was
                    # lost, so there is nothing to send - stop waiting.
                    print(
                        f"  [supabase] '{photo.name}' is already saved; "
                        "keeping one row",
                        flush=True,
                    )
                else:
                    try:
                        photo_url = store.upload_photo(
                            photo, record.get("mime_type") or "image/jpeg", waypoint
                        )
                    except SupabaseSetupError:
                        # The photo may be up from that first attempt already;
                        # sending it again is an update, which the bucket's
                        # insert-only policy refuses.
                        photo_url = store.stored_photo_url(photo, waypoint)
                        if not photo_url:
                            raise
                    store.save_sighting(
                        sighting=Sighting(**record["sighting"]),
                        photo_url=photo_url,
                        position=Position(**record["position"]),
                        photo_path=photo,
                        waypoint_name=waypoint,
                        captured_at=record.get("captured_at"),
                        # A race could still write it between the check and here.
                        dedupe_by_photo_file=True,
                    )
            except Exception as exc:  # noqa: BLE001 - keep the record and retry
                errors.append(f"{path.stem}: {exc}")
                continue
            try:
                path.unlink()
            except OSError as exc:
                # The row is in Supabase; the next retry will recognise it by
                # its photo file and only remove this record.
                errors.append(f"{path.stem}: saved, but the waiting file stayed: {exc}")
                continue
            sent += 1
    finally:
        _lock.release()

    return {"sent": sent, "left": pending_count(), "errors": errors}


__all__ = [
    "PENDING_DIR",
    "flush",
    "is_pending",
    "pending_count",
    "stage",
]
