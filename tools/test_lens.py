"""
Checks the phone lens without needing a real Teachable Machine model.

The model itself runs in the phone's browser, where this test cannot reach, so
the tests cover the parts that are ours - and one thing that is easy to get
wrong: a link the team pasted must be rejected *before* it reaches the phone.

Proven here:

    * the page, its styles, its script and the recognition library are served
    * a model link is normalised (id, folder, model.json, all the same)
    * wrong links are refused with a sentence a person can read
    * a published model's class list is read and shown
    * an image that is not an image, or is too big, is refused
    * "Save to survey" writes the photo, and in dry run never touches the cloud
    * a retry finds the row it already wrote, and the photo it already uploaded
    * the old Gemini endpoint is gone, so the page cannot fall back to it

    .venv\\Scripts\\python.exe tools/test_lens.py
    .venv\\Scripts\\python.exe tools/test_lens.py --online   (also probes a
                                                            real published model)

Exit code: 0 = everything held, 1 = something did not.
"""

from __future__ import annotations

import argparse
import base64
from datetime import datetime, timezone
import json
import pathlib
import sys
import tempfile
from types import SimpleNamespace

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import lens as lens_module  # noqa: E402
import outbox as outbox_module  # noqa: E402
import webapp  # noqa: E402
from config import Settings  # noqa: E402

# A real 1x1 PNG: small, valid, and enough for the size/type checks.
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)

MODEL = "https://teachablemachine.withgoogle.com/models/AbCdEf123/"
LABELS = ["American robin", "Dandelion", "Rose", "Squirrel", "Human", "Other"]

failures: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    print(f"  [{' ok ' if condition else 'FAIL'}] {name}" + (f"  <- {detail}" if not condition else ""))
    if not condition:
        failures.append(f"{name}: {detail}")


def fake_probe(url: str) -> dict:
    """Stands in for asking Google whether a model exists."""
    return {
        "model_url": url,
        "labels": LABELS,
        "class_count": len(LABELS),
        "image_size": 224,
        "trainer": "test",
    }


def fake_fetch(url: str, limit: int = 2 * 1024 * 1024) -> bytes:
    """The files a published model serves, without the network."""
    if url.endswith("/metadata.json"):
        return json.dumps({"labels": LABELS, "imageSize": 224, "tmVersion": "test"}).encode()
    if url.endswith("/model.json"):
        # The real files use "./model.weights.bin", so the test does too.
        return json.dumps(
            {"weightsManifest": [{"paths": ["./model.weights.bin"], "weights": []}]}
        ).encode()
    if url.endswith("model.weights.bin"):
        return b"\x00" * 128
    raise AssertionError(f"unexpected fetch: {url}")


class FakeSupabase:
    """Only the two chains save_sighting uses, enough to prove dedupe."""

    def __init__(self) -> None:
        self.rows: list[dict] = []
        self.inserts = 0
        self._mode = ""

    def table(self, name):
        return self

    def select(self, columns):
        self._mode = "select"
        return self

    def insert(self, row):
        self._mode = "insert"
        self._payload = row
        return self

    def eq(self, column, value):
        self._where = (column, value)
        return self

    def limit(self, number):
        return self

    def execute(self):
        if self._mode == "insert":
            self.inserts += 1
            saved = {"id": len(self.rows) + 1, **self._payload}
            self.rows.append(saved)
            return SimpleNamespace(data=[saved])
        column, value = self._where
        return SimpleNamespace(data=[row for row in self.rows if row.get(column) == value][:1])


def make_client(settings: Settings):
    """A Flask client with a fresh lens and our settings, but no network."""
    fresh = lens_module.Lens()
    webapp.lens = fresh
    webapp._fresh_settings = lambda: settings
    return webapp.app.test_client(), fresh


def data_url(raw: bytes) -> str:
    return "data:image/png;base64," + base64.b64encode(raw).decode()


def test_links() -> None:
    """The link handling is pure string work, so it gets its own section."""
    print("model links")
    same = [
        "AbCdEf123",
        MODEL,
        MODEL + "model.json",
        MODEL + "metadata.json",
        "  " + MODEL + "  ",
        "https://teachablemachine.withgoogle.com/models/AbCdEf123",
    ]
    for text in same:
        try:
            got = lens_module.normalise_model_url(text)
        except lens_module.LensError as exc:
            got = f"refused: {exc.message}"
        check(f"{text.strip()[:46]!r} -> the model folder", got == MODEL, got)

    wrong = {
        "": "Paste the model link",
        "hello": "not a link",
        "https://example.com/models/AbCdEf123/": "not a Teachable Machine model",
        "https://teachablemachine.withgoogle.com/train/image": "no model id",
        "ftp://teachablemachine.withgoogle.com/models/AbCdEf123/": "not a link",
    }
    for text, expected in wrong.items():
        try:
            lens_module.normalise_model_url(text)
            message = "accepted, which is wrong"
        except lens_module.LensError as exc:
            message = exc.message
        check(f"{text[:44]!r} is refused", expected in message, message)

    print("labels to database categories")
    check("Dandelion is a plant", lens_module.category_for_label("Dandelion") == "plant")
    check("Maple tree is a plant", lens_module.category_for_label("Maple tree") == "plant")
    check("Bigleaf maple is a plant", lens_module.category_for_label("Bigleaf maple") == "plant")
    check("Douglas fir is a plant", lens_module.category_for_label("Douglas fir") == "plant")
    check("American crow is an animal", lens_module.category_for_label("American crow") == "animal")
    check("Blue jay is an animal", lens_module.category_for_label("Blue jay") == "animal")
    check("Squirrel is an animal", lens_module.category_for_label("Squirrel") == "animal")
    check("Human is an animal", lens_module.category_for_label("Human") == "animal")
    check("Other is none", lens_module.category_for_label("Other") == "none")
    check("an empty label is none", lens_module.category_for_label("") == "none")


def test_duplicate_protection() -> None:
    """A retry after an answer that never arrived must not add a second row."""
    print("a retry cannot insert the same sighting twice")
    from drone import Position
    from storage import SightingStore
    from vision import Sighting

    settings = Settings(
        gemini_api_key="test-key",
        supabase_url="https://example.supabase.co",
        supabase_key="test-key",
        photo_dir=tempfile.gettempdir(),
        dry_run=False,
    )
    store = SightingStore(settings)
    fake = FakeSupabase()
    store._client = fake
    store._bucket_checked = True

    sighting = Sighting(
        found=True, category="plant", species_name="Rose", description="a rose"
    )
    position = Position(
        latitude_deg=47.0, longitude_deg=8.0, absolute_altitude_m=400.0, relative_altitude_m=0.0
    )
    photo = pathlib.Path(tempfile.gettempdir()) / "20260101_120000_lens.png"
    row = dict(
        sighting=sighting,
        photo_url="https://example.supabase.co/photo.png",
        position=position,
        photo_path=photo,
        waypoint_name="Phone lens",
        dedupe_by_photo_file=True,
    )

    first = store.save_sighting(**row)
    second = store.save_sighting(**row)
    check("the first save inserts one row", fake.inserts == 1, str(fake.inserts))
    check("a retry inserts nothing", fake.inserts == 1, str(fake.inserts))
    check("and gets the row already there", second.get("id") == first.get("id"), str(second))


def test_stored_photo() -> None:
    """A retry must reuse a photo that is already up, not upload it again."""
    print("a retry reuses the photo already in the bucket")
    from storage import SightingStore

    settings = Settings(
        gemini_api_key="test-key",
        supabase_url="https://example.supabase.co",
        supabase_key="test-key",
        photo_dir=tempfile.gettempdir(),
        dry_run=False,
    )
    store = SightingStore(settings)
    folder = pathlib.Path(tempfile.gettempdir())

    class Bucket:
        def list(self, path=None):
            if path != "mission/phone-lens":
                return []
            return [{"name": "20260101_120000_lens.png"}, {"name": "other.png"}]

        def get_public_url(self, name):
            return f"https://example.supabase.co/storage/v1/object/public/drone-photos/{name}"

    class Storage:
        def from_(self, bucket):
            return Bucket()

    store._client = SimpleNamespace(storage=Storage())
    url = store.stored_photo_url(folder / "20260101_120000_lens.png", "Phone lens")
    check(
        "the photo already in the bucket is found",
        str(url).endswith("/mission/phone-lens/20260101_120000_lens.png"),
        str(url),
    )
    missing = store.stored_photo_url(folder / "20260101_120001_lens.png", "Phone lens")
    check("a photo that is not there is not invented", missing is None, str(missing))


def test_offline() -> int:
    print("phone lens page")
    # Two things are replaced below; put the real ones back afterwards, or the
    # --online checks would be talking to the stand-in and "prove" nothing.
    real_probe, real_set_env = lens_module.probe_model, lens_module.set_env_value
    real_fetch, real_cache = lens_module._fetch, lens_module.MODEL_CACHE_DIR
    real_outbox_store, real_pending = outbox_module.SightingStore, outbox_module.PENDING_DIR

    try:
        return _offline_body()
    finally:
        lens_module.probe_model, lens_module.set_env_value = real_probe, real_set_env
        lens_module._fetch, lens_module.MODEL_CACHE_DIR = real_fetch, real_cache
        outbox_module.SightingStore, outbox_module.PENDING_DIR = real_outbox_store, real_pending


def _offline_body() -> int:
    with tempfile.TemporaryDirectory() as workspace:
        photo_dir = pathlib.Path(workspace) / "photos"
        photo_dir.mkdir()
        lens_module.MODEL_CACHE_DIR = pathlib.Path(workspace) / "lens_models"
        lens_module._fetch = fake_fetch
        outbox_module.PENDING_DIR = pathlib.Path(workspace) / "pending_sightings"
        settings = Settings(
            gemini_api_key="test-key",
            supabase_url="https://example.supabase.co",
            supabase_key="test-key",
            photo_dir=str(photo_dir),
            dry_run=True,
        )
        client, fresh = make_client(settings)

        page = client.get("/lens")
        body = page.get_data(as_text=True)
        check("/lens is served", page.status_code == 200, str(page.status_code))
        check("it loads the recogniser", "/ui/vendor/tf.min.js" in body)
        check("it loads the Teachable Machine library", "teachablemachine-image.min.js" in body)
        check("it has the model setup box", "model-url" in body)
        check("it has a camera picker", 'id="camera"' in body, "no select#camera")
        check("it has a pause button", 'id="pause-button"' in body, "no pause button")
        check(
            "pause is a button, not a checkbox",
            'type="checkbox" id="pause"' not in body,
            "an old checkbox is still in the page",
        )
        check(
            "the certificate hint stays hidden until https is on",
            'id="trust-link"' in body and 'id="secure-hint"' in body and "secure-hint hidden" in body,
            "the hint is not hidden by default",
        )
        check(
            "the removed http-only button is gone",
            "secure-button" not in body,
            "the old button is still in the page",
        )
        check(
            "the picker is hidden until more than one camera is known",
            'class="camera-row hidden"' in body,
            "the row is not hidden by default",
        )
        check("Gemini is gone from the page", "Gemini" not in body)

        for asset, floor in (
            ("/ui/lens.js", 2000),
            ("/ui/lens.css", 2000),
            ("/ui/vendor/tf.min.js", 100_000),
            ("/ui/vendor/teachablemachine-image.min.js", 50_000),
        ):
            response = client.get(asset)
            size = len(response.get_data())
            check(
                f"{asset} is served ({size // 1024} KB)",
                response.status_code == 200 and size > floor,
                f"{response.status_code}, {size} bytes",
            )
        check("the dashboard links to the lens", "/lens" in client.get("/").get_data(as_text=True))

        script = client.get("/ui/lens.js").get_data(as_text=True)
        styles = client.get("/ui/lens.css").get_data(as_text=True)
        check("a weak frame does not vote", "CONFIDENCE_FLOOR" in script)
        check(
            "a ./ weights path is a plain file name",
            lens_module._clean_model_file("./model.weights.bin") == "model.weights.bin",
            lens_module._clean_model_file("./model.weights.bin"),
        )
        check(
            "a weights path outside the folder is still refused",
            lens_module._clean_model_file("../secret.bin") == "",
        )
        check("the name needs a majority of frames", "VOTE_NEEDED" in script)
        check("the page loads the server's copy of the model", "one.load_url || one.model_url" in script)
        check("the page can ask which cameras exist", "enumerateDevices" in script)
        check("it can switch to one by id", "deviceId: { exact: wanted }" in script)
        check("one camera means no picker", "inputs.length < 2" in script)
        check("the choice is remembered", "drone-camera" in script)
        check("pause leaves the video running", "The video keeps running" in script)
        check(
            "an http page explains where the camera went",
            "the browser withholds live " in script,
            "no explanation of the http camera",
        )
        dashboard = client.get("/").get_data(as_text=True)
        dashboard_script = client.get("/ui/app.js").get_data(as_text=True)
        check("the map has a place search", 'id="map-search"' in dashboard, "no search box")
        check(
            "the search calls a geocoder a page may read",
            "photon.komoot.io" in dashboard_script,
            "no CORS-friendly geocoder",
        )
        check("resuming works from the same button", "setPaused(!state.paused)" in script)
        check("the picker is styled", ".camera-row" in styles)

        print("with no model yet")
        info = client.get("/api/lens/info").get_json()
        check("info says it is not ready", info.get("ready") is False, str(info))
        check("info explains what to do", "Teachable Machine" in (info.get("error") or ""), str(info))
        check("info carries the size limit", info.get("max_image_mb") == 8, str(info.get("max_image_mb")))

        print("connecting a model")
        lens_module.probe_model = fake_probe
        saved: dict[str, str] = {}
        lens_module.set_env_value = lambda name, value: saved.__setitem__(name, value)

        response = client.post("/api/lens/model", json={"url": ""})
        check("an empty link is refused", response.status_code == 400, str(response.status_code))

        response = client.post("/api/lens/model", json={"url": "AbCdEf123"})
        answer = response.get_json() or {}
        check("a good link is accepted", response.status_code == 200, str(response.status_code))
        check("the class list comes back", answer.get("labels") == LABELS, str(answer.get("labels")))
        check("the model folder is normalised", answer.get("model_url") == MODEL)
        check("the link is remembered in .env", saved.get("TM_MODEL_URL") == MODEL, str(saved))

        print("two models at the same time")
        second = "https://teachablemachine.withgoogle.com/models/Zz9Yy8Xx7/"
        response = client.post("/api/lens/model", json={"url": f"{MODEL}, {second}"})
        answer = response.get_json() or {}
        check("two links at once are accepted", response.status_code == 200, str(response.status_code))
        check(
            "both models are kept",
            [one.get("model_url") for one in answer.get("models") or []] == [MODEL, second],
            str(answer.get("models")),
        )
        check(
            "a class both models know is listed once",
            answer.get("class_count") == len(LABELS),
            str(answer.get("class_count")),
        )
        check(
            "both links are remembered together",
            saved.get("TM_MODEL_URL") == f"{MODEL},{second}",
            str(saved.get("TM_MODEL_URL")),
        )
        check("no photo was needed to do that", not list(photo_dir.iterdir()))

        print("the model files are served by this app")
        check(
            "both models have a local address",
            [one.get("load_url") for one in answer.get("models") or []
             ] == ["/lens-model/AbCdEf123/", "/lens-model/Zz9Yy8Xx7/"],
            str([one.get("load_url") for one in answer.get("models") or []]),
        )
        served = client.get("/lens-model/AbCdEf123/metadata.json")
        served_body = served.get_data()
        check("the page can load the class names", served.status_code == 200, str(served.status_code))
        check("and they are the model's own", b"American robin" in served_body)
        served.close()  # Windows keeps a served file locked until the response ends
        weights = client.get("/lens-model/AbCdEf123/model.weights.bin")
        weights_body = weights.get_data()
        check(
            "the weights are served too",
            weights.status_code == 200 and len(weights_body) == 128,
            f"{weights.status_code}, {len(weights_body)} bytes",
        )
        weights.close()
        check(
            "an unknown file in a model folder is refused",
            client.get("/lens-model/AbCdEf123/secret.txt").status_code == 404,
        )
        check(
            "a path outside the model folder is refused",
            client.get("/lens-model/AbCdEf123/..%2F..%2Fsecret.txt").status_code == 404,
        )
        check(
            "a made-up model id is refused",
            client.get("/lens-model/not-a-model/model.json").status_code == 404,
        )

        fresh.info_patched = True
        settings.tm_model_url = MODEL
        info = client.get("/api/lens/info").get_json()
        check("info is ready now", info.get("ready") is True, str(info))
        check("info names the classes", info.get("labels") == LABELS, str(info.get("labels")))
        check("info gives the model folder", info.get("model_url") == MODEL)

        print("with no internet at all")
        # The files are already on disk, so neither Google nor the probe may be
        # needed: a new Lens and a dead network must still answer ready.
        lens_module.probe_model = lambda url: (_ for _ in ()).throw(
            lens_module.LensError("No internet.", 502)
        )
        lens_module._fetch = lambda url, limit=0: (_ for _ in ()).throw(OSError("offline"))
        offline = lens_module.Lens()
        webapp.lens = offline
        info = client.get("/api/lens/info").get_json() or {}
        check("the copy on disk is enough", info.get("ready") is True, str(info.get("error")))
        check(
            "and still points the page at this app",
            (info.get("models") or [{}])[0].get("load_url") == "/lens-model/AbCdEf123/",
            str(info.get("models")),
        )
        offline_weights = client.get("/lens-model/AbCdEf123/model.weights.bin")
        check("the files still load with no internet", offline_weights.status_code == 200)
        offline_weights.close()

        print("the page does not call Gemini any more")
        response = client.post("/api/lens", json={"image": data_url(PNG)})
        check(
            "POST /api/lens is gone",
            response.status_code in (404, 405),
            str(response.status_code),
        )

        print("refusing rubbish")
        for label, payload in (
            ("no photo at all", {}),
            ("an empty photo", {"image": ""}),
            ("text pretending to be a photo", {"image": "data:image/png;base64,aGVsbG8="}),
            ("a PDF", {"image": "data:image/png;base64," + base64.b64encode(b"%PDF-1.7 x").decode()}),
        ):
            response = client.post("/api/lens/save", json={**payload, "sighting": {"label": "Rose"}})
            answer = response.get_json() or {}
            check(
                f"{label} is refused",
                response.status_code == 400 and bool(answer.get("error")),
                f"{response.status_code} {answer.get('error')!r}",
            )

        oversized = PNG + b"\x00" * (lens_module.MAX_IMAGE_BYTES + 1)
        response = client.post(
            "/api/lens/save", json={"image": data_url(oversized), "sighting": {"label": "Rose"}}
        )
        check(
            "an oversized photo is refused",
            response.status_code in (400, 413),
            str(response.status_code),
        )

        response = client.post("/api/lens/save", json={"image": data_url(PNG), "sighting": {}})
        check(
            "a photo with no label is refused",
            response.status_code == 400
            and "label" in (response.get_json() or {}).get("error", "").lower(),
            f"{response.status_code} {(response.get_json() or {}).get('error')!r}",
        )

        heic = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00" + b"\x00" * 32
        check("an iPhone HEIC is recognised", lens_module.sniff_mime(heic) == "image/heic")

        print("saving a sighting")
        response = client.post(
            "/api/lens/save",
            json={
                "image": data_url(PNG),
                "sighting": {"label": "Dandelion", "confidence": 0.93},
                "position": {"latitude": 47.397742, "longitude": 8.545594, "altitude_m": 12.5},
            },
        )
        saved_photo = response.get_json() or {}
        check("a sighting can be saved", response.status_code == 200, str(response.status_code))
        check(
            "it reports the file it kept",
            str(saved_photo.get("photo_file", "")).endswith("_lens.png"),
            str(saved_photo.get("photo_file")),
        )
        check("and admits a dry run", saved_photo.get("dry_run") is True)
        kept = photo_dir / str(saved_photo.get("photo_file"))
        check("the photo is on disk", kept.is_file())
        check("with the original bytes", kept.is_file() and kept.read_bytes() == PNG)

        response = client.post(
            "/api/lens/save", json={"image": data_url(PNG), "sighting": {"label": "Human"}}
        )
        check(
            "saving without a location works in dry run",
            response.status_code == 200,
            str(response.status_code),
        )

        live = Settings(
            gemini_api_key="test-key",
            supabase_url="https://example.supabase.co",
            supabase_key="test-key",
            photo_dir=str(photo_dir),
            dry_run=False,
        )
        client, _ = make_client(live)
        response = client.post(
            "/api/lens/save", json={"image": data_url(PNG), "sighting": {"label": "Human"}}
        )
        check(
            "a real save without a location is refused, clearly",
            response.status_code == 400
            and "location" in (response.get_json() or {}).get("error", "").lower(),
            f"{response.status_code} {(response.get_json() or {}).get('error')!r}",
        )

        print("a sighting saved with no internet")
        real_store = outbox_module.SightingStore

        class OfflineStore:
            def __init__(self, settings):
                raise RuntimeError("no internet")

        outbox_module.SightingStore = OfflineStore
        response = client.post(
            "/api/lens/save",
            json={
                "image": data_url(PNG),
                "sighting": {"label": "Rose", "confidence": 0.8},
                "position": {"latitude": 47.4, "longitude": 8.5, "altitude_m": 1.0},
            },
        )
        waiting = response.get_json() or {}
        check("the photo is accepted anyway", response.status_code == 200, str(response.status_code))
        check("the page is told it is waiting", waiting.get("queued") is True, str(waiting))
        check("one sighting is waiting", waiting.get("pending") == 1, str(waiting.get("pending")))
        check(
            "the photo is still on this computer",
            (photo_dir / str(waiting.get("photo_file"))).is_file(),
            str(waiting.get("photo_file")),
        )

        class OnlineStore:
            rows: list[dict] = []

            def __init__(self, settings):
                pass

            def row_for_photo(self, filename):
                return None

            def upload_photo(self, photo, mime_type, waypoint_name):
                return "https://example.supabase.co/photo.png"

            def save_sighting(self, **row):
                OnlineStore.rows.append(row)
                return {"id": 1, "species_name": row["sighting"].species_name}

        outbox_module.SightingStore = OnlineStore
        result = outbox_module.flush(live)
        check("it uploads when the connection returns", result["sent"] == 1, str(result))
        check("the waiting list is empty", outbox_module.pending_count() == 0, str(result))
        check("the row reaches Supabase once", len(OnlineStore.rows) == 1, str(OnlineStore.rows))
        check(
            "it keeps the time the sighting was found",
            bool(OnlineStore.rows and OnlineStore.rows[0].get("captured_at")),
            str(OnlineStore.rows),
        )

        print("a retry after a reply that never arrived")
        from drone import Position
        from vision import Sighting

        staged = outbox_module.stage(
            Sighting(
                found=True,
                category="plant",
                species_name="Dandelion",
                description="a dandelion",
            ),
            Position(
                latitude_deg=47.4,
                longitude_deg=8.5,
                absolute_altitude_m=1.0,
                relative_altitude_m=0.0,
            ),
            kept,
            "image/png",
            "Phone lens",
        )

        class AlreadySavedStore:
            uploads = 0
            saves = 0

            def __init__(self, settings):
                pass

            def row_for_photo(self, filename):
                return {"id": 7, "photo_file": filename}

            def upload_photo(self, *args):
                AlreadySavedStore.uploads += 1
                return "https://example.supabase.co/photo.png"

            def save_sighting(self, **row):
                AlreadySavedStore.saves += 1
                return {}

        outbox_module.SightingStore = AlreadySavedStore
        result = outbox_module.flush(live)
        check("the retry sees the row is already saved", result["sent"] == 1, str(result))
        check(
            "so it does not upload the photo again",
            AlreadySavedStore.uploads == 0,
            str(AlreadySavedStore.uploads),
        )
        check(
            "and does not insert a second row",
            AlreadySavedStore.saves == 0,
            str(AlreadySavedStore.saves),
        )
        check(
            "the waiting record is cleared",
            outbox_module.pending_count() == 0 and not outbox_module.is_pending(staged),
            str(outbox_module.pending_count()),
        )
        outbox_module.SightingStore = real_store

    return 0


def test_online() -> int:
    """Ask Google about a real published model. Needs the internet."""
    print("a real published model (this uses the network)")
    try:
        details = lens_module.probe_model(
            "https://teachablemachine.withgoogle.com/models/2CzhCbqQq/"
        )
    except lens_module.LensError as exc:
        check("a real model can be read", False, exc.message)
        return 0
    check("a real model can be read", details["class_count"] >= 1, str(details))
    check("its classes have names", all(details["labels"]), str(details["labels"][:3]))
    check("its image size is 224", details["image_size"] == 224, str(details["image_size"]))

    try:
        lens_module.probe_model("https://teachablemachine.withgoogle.com/models/zzzzzzzzzz/")
        check("a model that is not published is a clear 404", False, "it was accepted")
    except lens_module.LensError as exc:
        check("a model that is not published is a clear 404", exc.status == 404, str(exc.status))
        check("and says what to do instead", "Upload my model" in exc.message, exc.message)
    return 0


def test_access() -> None:
    """Who may open the app: this computer, or a phone with the key."""
    print("who may open the app")
    import access  # imported here so the path setup above has already run

    check(
        "the model files are part of the lens a phone may use",
        access.route_allowed("/lens-model/AbCdEf123/model.json"),
        "a phone would be locked out of the model",
    )

    access.configure("test-key-123")
    remote = {"REMOTE_ADDR": "192.168.1.50"}
    settings = Settings(
        gemini_api_key="test-key",
        supabase_url="https://example.supabase.co",
        supabase_key="test-key",
        photo_dir=tempfile.gettempdir(),
        dry_run=True,
    )
    client, _ = make_client(settings)

    response = client.get("/lens", environ_base=remote)
    check("a phone with no key is refused", response.status_code == 401, str(response.status_code))

    response = client.get("/lens?k=not-the-key", environ_base=remote)
    check("a wrong key is refused", response.status_code == 401, str(response.status_code))

    response = client.get("/lens?k=test-key-123", environ_base=remote)
    cookie = response.headers.get("Set-Cookie", "")
    check(
        "the right key is swapped for a cookie",
        response.status_code == 302 and response.headers.get("Location") == "/lens",
        f"{response.status_code} {response.headers.get('Location')}",
    )
    check("the key is not left in the address", "k=test-key-123" not in cookie)
    check("the cookie is HttpOnly", "HttpOnly" in cookie, cookie[:90])

    response = client.get("/lens", environ_base=remote)
    body = response.get_data(as_text=True)
    check("then the lens opens", response.status_code == 200, str(response.status_code))
    check("it loads no remote script", "unpkg.com" not in body)
    check(
        "a policy limits what the page may load",
        "teachablemachine.withgoogle.com" in response.headers.get("Content-Security-Policy", ""),
        response.headers.get("Content-Security-Policy", "(none)"),
    )
    check("it cannot be framed", response.headers.get("X-Frame-Options") == "DENY")
    check("it is never cached", response.headers.get("Cache-Control") == "no-store")
    check(
        "the browser is told the type, not guessed",
        response.headers.get("X-Content-Type-Options") == "nosniff",
    )

    response = client.get("/api/lens/info", environ_base=remote)
    check("the phone may ask about the model", response.status_code == 200, str(response.status_code))

    print("what a phone still cannot reach")
    for method, path in (
        ("get", "/"),
        ("get", "/api/settings"),
        ("get", "/api/sightings"),
        ("get", "/api/photo?name=x.png"),
        ("get", "/api/state"),
        ("post", "/api/mission/start"),
    ):
        response = getattr(client, method)(path, environ_base=remote, json={})
        check(
            f"{path} is not exposed to the phone",
            response.status_code == 403,
            str(response.status_code),
        )

    local = webapp.app.test_client()
    check("the dashboard still opens on the computer", local.get("/").status_code == 200)
    check("and its API answers", local.get("/api/settings").status_code == 200)

    bursts = [access.too_many("10.0.0.9", limit=3, window_s=60) for _ in range(4)]
    check("saving is rate limited", bursts == [False, False, False, True], str(bursts))


def test_phone_https() -> None:
    """Plain http stays the default; --https adds the phone's live-camera lane."""
    print("plain http")
    import subprocess

    import access  # imported here so the path setup above has already run

    access.configure("test-key-123")
    settings = Settings(
        gemini_api_key="test-key",
        supabase_url="https://example.supabase.co",
        supabase_key="test-key",
        photo_dir=tempfile.gettempdir(),
        dry_run=True,
    )
    client, _ = make_client(settings)

    # /trust.crt exists now, but only has something to give after a run with
    # --https; the block below checks both halves of that.
    info = client.get("/api/lens/info").get_json() or {}
    check(
        "plain http advertises nothing to install",
        "trust_url" not in info and "https_url" not in info,
        str(sorted(info)),
    )
    check(
        "info knows the page is not a live-camera page",
        info.get("live_camera") is False,
        str(info.get("live_camera")),
    )

    remote = {"REMOTE_ADDR": "192.168.1.50"}
    response = client.get("/lens?k=test-key-123", environ_base=remote)
    check(
        "a phone's keyed address is kept on http",
        response.status_code == 302,
        str(response.status_code),
    )
    check(
        "it redirects to plain /lens, never to https",
        response.headers.get("Location") == "/lens",
        response.headers.get("Location") or "no location",
    )
    check(
        "then the lens opens on http",
        client.get("/lens", environ_base=remote).status_code == 200,
        "the keyed redirect did not stick",
    )

    for path in ("/ui/lens.js", "/ui/app.js"):
        page_text = client.get(path).get_data(as_text=True)
        check(
            path + " hardcodes no certificate path",
            "drone-survey-ca" not in page_text and "/trust.crt" not in page_text,
            "a certificate path is baked into the page",
        )

    help_text = subprocess.run(
        [sys.executable, str(pathlib.Path(__file__).resolve().parents[1] / "webapp.py"), "--help"],
        capture_output=True,
        text=True,
        timeout=180,
    ).stdout
    check("--https is offered for the phone", "--https" in help_text, "not in the options")
    check(
        "and says it opens the phone lens too",
        "turns on --lan" in " ".join(help_text.split()),
        "the --https help does not promise the phone lens",
    )

    print("one switch is enough")
    # --https used to listen on this computer only, where a phone could never
    # reach it. Ask the server what address it would bind, without binding it.
    real_run = webapp.app.run
    real_https = webapp._start_https
    real_token = webapp._access_token
    real_outbox = webapp._start_outbox
    bound: dict = {}

    def fake_run(**options):
        bound.update(options)

    webapp.app.run = fake_run
    webapp._start_https = lambda args, port, host: 0
    webapp._access_token = lambda: ""
    webapp._start_outbox = lambda: None
    try:
        webapp.main(["--https", "--no-browser", "--port", "8171"])
        check(
            "--https alone opens the phone lens",
            bound.get("host") == "0.0.0.0",
            str(bound.get("host")),
        )
        bound.clear()
        webapp.main(["--no-browser", "--port", "8172"])
        check(
            "without it the app stays on this computer",
            bound.get("host") == "127.0.0.1",
            str(bound.get("host")),
        )
    finally:
        webapp.app.run = real_run
        webapp._start_https = real_https
        webapp._access_token = real_token
        webapp._start_outbox = real_outbox
        # main() configured the app for its own run; put the test key back so
        # the phone checks below still have a key that works.
        access.configure("test-key-123")

    print("the secure page for the phone")
    import certificate  # imported here so the path setup above has already run

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as vault:
        folder = pathlib.Path(vault)
        kept = (
            certificate.CERT_DIR,
            certificate.CA_CERT,
            certificate.CA_KEY,
            certificate.LEAF_CERT,
            certificate.LEAF_KEY,
        )
        certificate.CERT_DIR = folder
        certificate.CA_CERT = folder / "ca.pem"
        certificate.CA_KEY = folder / "ca-key.pem"
        certificate.LEAF_CERT = folder / "phone-lens.pem"
        certificate.LEAF_KEY = folder / "phone-lens-key.pem"
        try:
            leaf, key = certificate.ensure()
            check("a server certificate is made", leaf.is_file() and key.is_file())
            authority = certificate.trust_certificate().read_text(encoding="utf-8")
            check(
                "the authority is public, its key is not",
                "BEGIN CERTIFICATE" in authority and "PRIVATE KEY" not in authority,
                "the file to install carries a key",
            )
            check(
                "the authority's key stays in its own file",
                "PRIVATE KEY" in certificate.CA_KEY.read_text(encoding="utf-8"),
            )

            from cryptography import x509

            server = certificate._read_cert(leaf)
            wanted = certificate.local_addresses() + ["127.0.0.1"]
            check(
                "it names this computer's addresses",
                certificate._covers(server, wanted),
                str(wanted),
            )
            san = server.extensions.get_extension_for_class(
                x509.SubjectAlternativeName
            ).value
            check(
                "it names localhost too",
                "localhost" in san.get_values_for_type(x509.DNSName),
                str(san.get_values_for_type(x509.DNSName)),
            )
            check(
                "the authority signed it",
                certificate._issued_by(server, certificate._read_cert(certificate.CA_CERT)),
            )
            days = (server.not_valid_after_utc - datetime.now(timezone.utc)).days
            check("it lasts about a year", 300 < days <= 398, f"{days} days")
            check(
                "the fingerprint is readable",
                certificate.fingerprint().count(":") == 31,
                certificate.fingerprint()[:20],
            )
            again, _ = certificate.ensure()
            check("a second start keeps the same certificate", again.read_bytes() == leaf.read_bytes())

            client, _ = make_client(settings)
            response = client.get("/trust.crt")
            body = response.get_data(as_text=True)
            check(
                "the certificate can be downloaded",
                response.status_code == 200,
                str(response.status_code),
            )
            check(
                "it is offered as a certificate file",
                "x-x509-ca-cert" in response.headers.get("Content-Type", ""),
                response.headers.get("Content-Type", ""),
            )
            check("no key travels with it", "PRIVATE KEY" not in body)
            check(
                "a phone still needs its key for it",
                client.get("/trust.crt", environ_base=remote).status_code == 401,
            )
        finally:
            (
                certificate.CERT_DIR,
                certificate.CA_CERT,
                certificate.CA_KEY,
                certificate.LEAF_CERT,
                certificate.LEAF_KEY,
            ) = kept

    print("asking for https")
    client, _ = make_client(settings)
    phone = {"X-Lens-Key": "test-key-123"}
    webapp._HTTPS["port"] = 0
    info = client.get("/api/lens/info", environ_base=remote, headers=phone).get_json() or {}
    check("plain http means no secure link", "https_url" not in info, str(sorted(info)))
    webapp._HTTPS["port"] = 8443
    try:
        info = (
            client.get("/api/lens/info", environ_base=remote, headers=phone).get_json() or {}
        )
        check(
            "the phone is told the secure address",
            str(info.get("https_url", "")).startswith("https://") and "/lens?k=" in str(info.get("https_url")),
            str(info.get("https_url")),
        )
        check(
            "and where to install the certificate",
            str(info.get("trust_url", "")).startswith("/trust.crt?k="),
            str(info.get("trust_url")),
        )
        check("http is still not a live camera", info.get("live_camera") is False)
        secure = client.get("/api/lens/info", base_url="https://localhost").get_json() or {}
        check(
            "https is a live camera page",
            secure.get("live_camera") is True,
            str(secure.get("live_camera")),
        )
        check("the https page does not repeat the link", "https_url" not in secure, str(sorted(secure)))
    finally:
        webapp._HTTPS["port"] = 0



def run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Check the phone lens without a model.")
    parser.add_argument(
        "--online", action="store_true", help="also probe a real published model (needs internet)"
    )
    args = parser.parse_args(argv)

    test_links()
    test_duplicate_protection()
    test_stored_photo()
    test_offline()
    test_access()
    test_phone_https()
    if args.online:
        test_online()

    print()
    if failures:
        print(f"  {len(failures)} of the lens checks failed:")
        for failure in failures:
            print(f"    {failure}")
        return 1
    print("  the phone lens works: page, model link, refusals, saving.")
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
