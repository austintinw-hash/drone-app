"""
lens.py
=======
The phone-camera half of the app: hold your phone up to a plant, and the page
tells you what it is.

The identifying is done by a **Teachable Machine** image model that the team
trains in the browser at teachablemachine.withgoogle.com - not by Gemini. The
model runs *on the phone* (TensorFlow.js in the page), which has three good
consequences:

    no API key       nothing to pay for, no daily limit, so a whole class can
                     use it at once
    instant answers  the phone already has the picture; no upload, no waiting
    works offline    the model files are kept beside the app and served from
                     here, so the phone needs no internet once they are there

That leaves this module three jobs:

    keep the link     remember which model the team published (TM_MODEL_URL in
                      .env), and check it really exists before saving it
    check photos      a sighting that gets kept still has to be a real image of
                      a sensible size, so the same checks as before apply
    file sightings    a label the phone worked out can be stored in Supabase,
                      beside the ones the drone found, with its GPS position

The label itself always comes from the model, so this file never invents a name.
"""

from __future__ import annotations

import datetime as _datetime
import json
import os
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from config import Settings, set_env_value
from drone import Position
import outbox
from paths import LENS_MODELS
from storage import SightingStore
from vision import Sighting

# A phone frame resized in the page is ~150 KB. 8 MB leaves room for an
# unprocessed photo if the browser could not resize it.
MAX_IMAGE_BYTES = 8 * 1024 * 1024

# Where Teachable Machine publishes models. A link looks like
#   https://teachablemachine.withgoogle.com/models/AbCdEf123/
# and the files inside it are model.json, metadata.json and weights.bin.
MODEL_HOST = "https://teachablemachine.withgoogle.com/models/"
MODEL_ID = re.compile(r"^[A-Za-z0-9_-]{6,64}$")

# Words that make a label a plant rather than an animal. Only used to fill in
# the "category" column in Supabase - the label on screen is the model's own.
PLANT_WORDS = (
    "dandelion",
    "daisy",
    "sunflower",
    "rose",
    "maple",
    "tree",
    "flower",
    "plant",
    "grass",
    "fern",
    "moss",
    "lichen",
    "leaf",
    "leaves",
    "clover",
    "oak",
    "fern",
    "fir",
    "pine",
    "cedar",
    "spruce",
    "hemlock",
    "alder",
    "birch",
    "willow",
    "conifer",
    "evergreen",
)
# Labels a model uses for "none of my classes".
EMPTY_WORDS = ("other", "nothing", "none", "background", "unknown", "not a")

# The page loads the model from this app, not from Google, so the lens keeps
# working when the phone - or the whole field trip - has no internet. The files
# are copied here the first time a link is used.
MODEL_CACHE_DIR = LENS_MODELS
MAX_WEIGHTS_BYTES = 64 * 1024 * 1024

PROBE_TIMEOUT_S = 25


class LensError(Exception):
    """Something the person at the phone should read, with an HTTP status."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


def sniff_mime(data: bytes) -> str | None:
    """Work out the real image type from the bytes, not from the filename."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    # HEIC/HEIF: boxes start with a size, then 'ftyp' and a brand. iPhones
    # upload these when the browser hands over a photo untouched.
    if data[4:8] == b"ftyp" and data[8:12] in (
        b"heic",
        b"heix",
        b"hevc",
        b"heim",
        b"heis",
        b"mif1",
        b"msf1",
    ):
        return "image/heic"
    return None


def decode_image(data: bytes) -> tuple[bytes, str]:
    """Check an upload is a real image and say which type it is."""
    if not data:
        raise LensError("The photo arrived empty. Take another one.")
    if len(data) > MAX_IMAGE_BYTES:
        raise LensError(
            f"That photo is {len(data) / 1024 / 1024:.1f} MB, which is too big. "
            "Take it again - the page normally shrinks photos to about 150 KB."
        )
    mime_type = sniff_mime(data)
    if mime_type is None:
        raise LensError("That does not look like a photo (PNG, JPEG, WebP or HEIC).")
    return data, mime_type


# --------------------------------------------------------------------- #
#  The model link
# --------------------------------------------------------------------- #
def normalise_model_url(text: str) -> str:
    """Turn whatever the team pasted into the folder-style base URL.

    Accepts the link Teachable Machine shows you, with or without a trailing
    slash, with model.json on the end, or just the model id.
    """
    value = (text or "").strip().strip('"').strip("'")
    if not value:
        raise LensError(
            "Paste the model link first. In Teachable Machine press "
            "'Export the model', choose 'Upload my model', and copy the link "
            "it gives you - it looks like "
            f"{MODEL_HOST}AbCdEf123/"
        )
    if MODEL_ID.match(value):
        value = MODEL_HOST + value + "/"

    parsed = urllib.parse.urlparse(value)
    if parsed.scheme not in ("http", "https"):
        raise LensError(
            "That is not a link. It should start with https:// and look like "
            f"{MODEL_HOST}AbCdEf123/"
        )
    if "teachablemachine.withgoogle.com" not in parsed.netloc:
        raise LensError(
            "That link is not a Teachable Machine model. It has to be on "
            "teachablemachine.withgoogle.com - the other Teachable Machine "
            "addresses are the builder, not a published model."
        )
    path = parsed.path.rstrip("/")
    for tail in ("/model.json", "/metadata.json"):
        if path.endswith(tail):
            path = path[: -len(tail)]
    model_id = path.rsplit("/", 1)[-1]
    if not MODEL_ID.match(model_id):
        raise LensError(
            "That link has no model id in it. Copy the whole link Teachable "
            "Machine shows, which ends in the id and a slash."
        )
    return f"{MODEL_HOST}{model_id}/"


def split_model_urls(text: str) -> list[str]:
    """Every model link in one setting, separated by commas or new lines.

    The lens can run two models at once - one trained on the birds by the pond,
    one on the rest - so `TM_MODEL_URL` holds both links and the page gives the
    same picture to each. Duplicates are dropped, so pasting the same link twice
    costs nothing.
    """
    urls: list[str] = []
    for piece in (text or "").replace(";", ",").split(","):
        for link in piece.splitlines():
            if not link.strip():
                continue
            url = normalise_model_url(link)
            if url not in urls:
                urls.append(url)
    if not urls:
        normalise_model_url("")  # raises the "paste the link first" message
    return urls


def _fetch(url: str, limit: int = 2 * 1024 * 1024) -> bytes:
    """GET a URL, optionally stopping after `limit` bytes."""
    request = urllib.request.Request(url, headers={"User-Agent": "DroneApp/1.0"})
    with urllib.request.urlopen(request, timeout=PROBE_TIMEOUT_S) as response:
        return response.read(limit)


def probe_model(url: str) -> dict:
    """Check a published model really exists and read what it can recognise.

    Runs on the computer, not the phone, so a wrong link is caught while the
    team is still looking at the laptop instead of in the school field.
    """
    base = url.rstrip("/") + "/"
    try:
        raw = _fetch(base + "metadata.json", 256 * 1024)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise LensError(
                "That model link is not published (404). In Teachable Machine use "
                "'Export the model' -> 'Upload my model' and paste the link it "
                "shows, not the address of the training page.",
                status=404,
            ) from exc
        raise LensError(f"Google would not hand over the model ({exc}).", status=502) from exc
    except Exception as exc:  # noqa: BLE001 - no internet, DNS, timeout
        raise LensError(
            f"Could not reach Teachable Machine: {exc}. Is this computer online?",
            status=502,
        ) from exc

    try:
        metadata = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LensError(
            "That link answered, but not with a model description. Check it is the "
            "link from 'Upload my model'.",
            status=502,
        ) from exc

    labels = [str(label) for label in metadata.get("labels") or []]
    if not labels:
        raise LensError(
            "That model has no classes yet. Train it (add the picture folders), "
            "then export it again.",
            status=400,
        )

    # model.json tells us the weights file it needs; asking for it now means the
    # phone will not be the first to find out it is missing.
    try:
        topology = json.loads(_fetch(base + "model.json").decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise LensError(
            "The model has a class list but no network file (model.json). Export "
            "it again from Teachable Machine.",
            status=502,
        ) from exc

    # weightsManifest looks like [{"paths": ["weights.bin"], "weights": [...]}]
    weights = [
        path
        for group in topology.get("weightsManifest") or []
        for path in group.get("paths") or []
    ]
    if not weights:
        raise LensError(
            "The model's weights are missing, so it cannot recognise anything. "
            "Export it again from Teachable Machine.",
            status=502,
        )
    try:
        _fetch(base + weights[0], 4096)
    except Exception as exc:  # noqa: BLE001
        raise LensError(
            f"The model's weights file ({weights[0]}) is not there: {exc}",
            status=502,
        ) from exc

    return {
        "model_url": base,
        "labels": labels,
        "class_count": len(labels),
        "image_size": metadata.get("imageSize") or 224,
        "trainer": metadata.get("tmVersion") or "",
    }


# --------------------------------------------------------------------- #
#  The model files, kept beside the app
# --------------------------------------------------------------------- #
def model_id(url: str) -> str:
    """The short id in a Teachable Machine link, 'AbCdEf123'."""
    return normalise_model_url(url).rstrip("/").rsplit("/", 1)[-1]


def local_model_dir(url: str) -> Path:
    return MODEL_CACHE_DIR / model_id(url)


def _clean_model_file(name: str) -> str:
    """The plain file name a weights path points at, or '' if it is unsafe.

    Teachable Machine writes weights paths as "./model.weights.bin"; the page
    (and this app) only ever need the file's own name.
    """
    cleaned = str(name or "").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned or "/" in cleaned or "\\" in cleaned or cleaned in {".", ".."}:
        return ""
    return cleaned


def _weight_files(topology: dict) -> list[str]:
    """Every weights file a model.json names."""
    return [
        str(path)
        for group in topology.get("weightsManifest") or []
        for path in group.get("paths") or []
    ]


def download_model(url: str) -> None:
    """Copy one published model beside the app, all of it.

    Teachable Machine serves three kinds of file: metadata.json (the class
    names), model.json (the network) and weights.bin (what it learned).
    Keeping all three is what lets the phone recognise with no internet.
    """
    base = normalise_model_url(url)
    folder = local_model_dir(base)
    try:
        metadata = _fetch(base + "metadata.json", 512 * 1024)
        topology_raw = _fetch(base + "model.json", 2 * 1024 * 1024)
    except Exception as exc:  # noqa: BLE001 - offline, DNS, timeout, 404
        raise LensError(
            f"Could not download the model from Google: {exc}. Check this "
            "computer's internet connection, then try the link again.",
            status=502,
        ) from exc

    try:
        topology = json.loads(topology_raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LensError(
            "The model's network file is not readable. Export it again from "
            "Teachable Machine.",
            status=502,
        ) from exc

    weights = _weight_files(topology)
    if not weights:
        raise LensError(
            "The model's weights are missing, so it cannot recognise anything. "
            "Export it again from Teachable Machine.",
            status=502,
        )

    files = {"metadata.json": metadata, "model.json": topology_raw}
    for name in weights:
        keep_as = _clean_model_file(name)
        if not keep_as:
            raise LensError(
                f"The model asks for a file this app will not keep ({name}). "
                "Export it again from Teachable Machine.",
                status=502,
            )
        try:
            data = _fetch(base + name, MAX_WEIGHTS_BYTES)
        except Exception as exc:  # noqa: BLE001
            raise LensError(
                f"The model's weights file ({name}) could not be downloaded: {exc}",
                status=502,
            ) from exc
        if len(data) >= MAX_WEIGHTS_BYTES:
            raise LensError(
                f"The model's weights file ({name}) is too big to keep (over "
                f"{MAX_WEIGHTS_BYTES // 1024 // 1024} MB).",
                status=502,
            )
        files[keep_as] = data

    try:
        folder.mkdir(parents=True, exist_ok=True)
        for name, data in files.items():
            target = folder / name
            partial = target.with_name(target.name + ".part")
            partial.write_bytes(data)
            partial.replace(target)  # never leave a half-written model behind
    except OSError as exc:
        raise LensError(
            f"The model works, but it could not be kept in {folder}: {exc}",
            status=500,
        ) from exc


def cached_model(url: str) -> dict | None:
    """The copy of a model on this computer, or None if it is not all there."""
    base = normalise_model_url(url)
    folder = local_model_dir(base)
    try:
        metadata = json.loads((folder / "metadata.json").read_text(encoding="utf-8"))
        topology = json.loads((folder / "model.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None

    labels = [str(label) for label in metadata.get("labels") or [] if str(label)]
    kept = [_clean_model_file(name) for name in _weight_files(topology)]
    if not labels or not kept or not all(kept):
        return None
    if not all((folder / name).is_file() for name in kept):
        return None
    return {
        "model_url": base,
        # The page fetches model.json and metadata.json from here, on this app.
        "load_url": f"/lens-model/{model_id(base)}/",
        "labels": labels,
        "class_count": len(labels),
        "image_size": metadata.get("imageSize") or 224,
        "trainer": metadata.get("tmVersion") or "",
        "cached": True,
    }


def cache_model(url: str, refresh: bool = False) -> dict:
    """The local copy, fetching it the first time (or when asked to refresh)."""
    if not refresh:
        cached = cached_model(url)
        if cached is not None:
            return cached
    download_model(url)
    cached = cached_model(url)
    if cached is None:
        raise LensError(
            "The model was downloaded but cannot be read back. Delete the "
            "lens_models folder, then paste the link again.",
            status=500,
        )
    return cached


def model_file(model_id_text: str, name: str) -> Path | None:
    """One model file for the lens page - or None, never outside the folder."""
    clean = _clean_model_file(name or "")
    if not MODEL_ID.match(model_id_text or "") or not clean:
        return None
    folder = (MODEL_CACHE_DIR / model_id_text).resolve()
    target = (folder / clean).resolve()
    if folder not in target.parents or not target.is_file():
        return None
    return target


def _combined(models: list[dict]) -> dict:
    """What the page needs when several models answer together.

    The class list is the union of theirs, in order, so a class both models know
    (Other, say) is counted and shown once.
    """
    labels: list[str] = []
    for details in models:
        for label in details.get("labels") or []:
            if label not in labels:
                labels.append(label)
    return {
        "model_url": ",".join(details["model_url"] for details in models),
        "models": models,
        "labels": labels,
        "class_count": len(labels),
        "image_size": models[0].get("image_size") or 224,
        "trainer": models[0].get("trainer") or "",
    }


def category_for_label(label: str) -> str:
    """plant / animal / none - only for the database column, not for the screen."""
    text = (label or "").strip().lower()
    if not text or any(word in text for word in EMPTY_WORDS):
        return "none"
    if any(word in text for word in PLANT_WORDS):
        return "plant"
    return "animal"


# --------------------------------------------------------------------- #
#  The lens
# --------------------------------------------------------------------- #
class Lens:
    """Remembers the model link and files the sightings the phone sends."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._checked: dict[str, dict] = {}

    # --------------------------------------------------------------- #
    #  What the page needs to know
    # --------------------------------------------------------------- #
    def info(self, settings: Settings) -> dict:
        """The models the phone should load, and how to explain their absence."""
        raw = (getattr(settings, "tm_model_url", "") or "").strip()
        payload: dict = {
            "model_url": "",
            "models": [],
            "labels": [],
            "ready": False,
            "max_image_mb": round(MAX_IMAGE_BYTES / 1024 / 1024, 1),
            "dry_run": settings.dry_run,
        }
        if not raw:
            payload["error"] = (
                "No Teachable Machine model yet. Train one, then paste its link on "
                "this page (or put TM_MODEL_URL in .env)."
            )
            return payload
        try:
            urls = split_model_urls(raw)
        except LensError as exc:
            payload["model_url"] = raw
            payload["error"] = exc.message
            return payload

        models: list[dict] = []
        for url in urls:
            try:
                models.append(self._local_model(url))
            except LensError as exc:
                payload["model_url"] = url
                payload["models"] = models
                payload["error"] = exc.message if len(urls) == 1 else f"{url}: {exc.message}"
                return payload

        payload.update(_combined(models))
        payload["ready"] = True
        return payload

    def _cached_probe(self, url: str) -> dict:
        """Probe a model once per server run; repeat mistakes cost no time."""
        key = normalise_model_url(url)
        if key not in self._checked:
            self._checked[key] = probe_model(key)
        return self._checked[key]

    # --------------------------------------------------------------- #
    #  Saving a link
    # --------------------------------------------------------------- #
    def _local_model(self, url: str) -> dict:
        """Use the copy on disk; fetch it from Google only the first time.

        Once a model is here the page never waits for Google, which is what
        makes the lens work on a field trip with no signal. Pasting the link
        again replaces the copy, so a re-trained model is picked up.
        """
        cached = cached_model(url)
        if cached is not None:
            return cached
        self._cached_probe(url)  # a wrong or unpublished link is caught first
        return cache_model(url)

    def set_model(self, text: str) -> dict:
        """Check the link (or links) pasted on the page, then remember them."""
        urls = split_model_urls(text)
        checked = [probe_model(url) for url in urls]
        # refresh=True: pasting the link is also how a re-trained model replaces
        # the copy already on this computer.
        models = [cache_model(url, refresh=True) for url in urls]
        for url, details in zip(urls, checked):
            self._checked[url] = details
        try:
            set_env_value("TM_MODEL_URL", ",".join(urls))
        except OSError as exc:
            raise LensError(f"The model works, but .env could not be written: {exc}", 500) from exc
        return _combined(models)

    # --------------------------------------------------------------- #
    #  Keeping a sighting
    # --------------------------------------------------------------- #
    def save(
        self,
        settings: Settings,
        data: bytes,
        sighting: dict,
        latitude: float | None = None,
        longitude: float | None = None,
        altitude_m: float | None = None,
    ) -> dict:
        """Write the photo next to the app and file a row in Supabase.

        If Supabase cannot be reached the row waits in `pending_sightings/`
        (see outbox.py) and is retried until it gets through, so a field trip
        with no signal loses nothing. Mirrors what a drone mission does, so a
        phone sighting shows up in the Sightings tab beside the aerial ones.
        """
        data, mime_type = decode_image(data)

        label = str(sighting.get("label") or sighting.get("species_name") or "").strip()
        if not label:
            raise LensError("No label was sent with that photo, so there is nothing to save.")
        try:
            confidence = float(sighting.get("confidence") or 0.0)
        except (TypeError, ValueError):
            confidence = 0.0
        confidence = min(1.0, max(0.0, confidence))
        category = str(sighting.get("category") or category_for_label(label))
        if category not in {"plant", "animal", "none"}:
            category = category_for_label(label)

        if not settings.dry_run and (latitude is None or longitude is None):
            raise LensError(
                "The page did not send a GPS position. Allow location for this page "
                "in your browser, or save with dry run switched on.",
                status=400,
            )

        suffix = {
            "image/png": ".png",
            "image/jpeg": ".jpg",
            "image/webp": ".webp",
            "image/gif": ".gif",
            "image/heic": ".heic",
        }.get(mime_type, ".jpg")

        folder = Path(settings.photo_dir)
        folder.mkdir(parents=True, exist_ok=True)
        now = _datetime.datetime.now()
        target = folder / f"{now:%Y%m%d_%H%M%S}_lens{suffix}"
        counter = 1
        while target.exists():  # two taps in the same second
            target = folder / f"{now:%Y%m%d_%H%M%S}_lens_{counter}{suffix}"
            counter += 1
        target.write_bytes(data)

        found = Sighting(
            found=category != "none",
            category=category,
            species_name=label,
            description=f"{label} ({confidence:.0%} sure, from the team's own model)",
        )
        position = Position(
            latitude_deg=float(latitude or 0.0),
            longitude_deg=float(longitude or 0.0),
            absolute_altitude_m=float(altitude_m or 0.0),
            relative_altitude_m=0.0,
        )
        if settings.dry_run:
            store = SightingStore(settings)
            photo_url = store.upload_photo(target, mime_type, "Phone lens")
            row = store.save_sighting(
                sighting=found,
                photo_url=photo_url,
                position=position,
                photo_path=target,
                waypoint_name="Phone lens",
            )
            return {
                "ok": True,
                "queued": False,
                "pending": outbox.pending_count(),
                "photo_file": target.name,
                "photo_url": photo_url,
                "dry_run": True,
                "row": row,
            }

        # Write the record first: if Supabase is unreachable, or the app is
        # closed during the upload, the sighting is still on this computer and
        # goes up by itself later.
        try:
            record_id = outbox.stage(found, position, target, mime_type, "Phone lens")
        except OSError as exc:
            raise LensError(
                f"The photo was kept, but the waiting list could not be written: {exc}\n"
                f"Photo: {target}",
                status=500,
            ) from exc

        outbox.flush(settings, wait=False)
        return {
            "ok": True,
            "queued": outbox.is_pending(record_id),
            "pending": outbox.pending_count(),
            "photo_file": target.name,
            "photo_url": None,
            "dry_run": False,
            "row": None,
        }


# One lens for the whole server.
lens = Lens()


__all__ = [
    "MAX_IMAGE_BYTES",
    "Lens",
    "LensError",
    "category_for_label",
    "decode_image",
    "lens",
    "cache_model",
    "cached_model",
    "download_model",
    "model_file",
    "normalise_model_url",
    "probe_model",
    "sniff_mime",
]
