"""
tools/fetch_pictures.py
=======================
Build the training set for a Teachable Machine image project.

Teachable Machine learns from folders: one folder per class, all the pictures
of that thing inside it. This script fills those folders with photos taken from
Wikimedia Commons, which is the one big photo library where every file says who
made it and what licence it is under - so a school project can use them and
still credit the photographers.

    python tools/fetch_pictures.py                  # every class, 80 photos each
    python tools/fetch_pictures.py --per-class 120  # more photos per class
    python tools/fetch_pictures.py --only "Mallard Duck"  # just top one class up
    python tools/fetch_pictures.py --zip            # also make pictures.zip
    python tools/fetch_pictures.py --clean          # forget the old list first
    python tools/fetch_pictures.py --classes mine.json  # a different class list

What it produces::

    pictures/
        American Crow/       001_american-crow_...jpg
        Mallard Duck/        ...
        ...
        CREDITS.md           every photo: who took it, licence, source page
        manifest.json        the same, machine readable, so re-runs skip work

A picture is only kept if it looks like a photograph of the whole thing:

  * Commons says it is a JPEG (drawings, maps and SVG diagrams are dropped);
  * it is at least MIN_WIDTH x MIN_HEIGHT (so it is not a thumbnail);
  * its title does not contain a word like "map", "range", "skeleton",
    "drawing" or "nest" - those are the usual rubbish that floods a search;
  * the download really is a JPEG (checked from the bytes, not the name);
  * the same photo is not already used by another class.

The classes themselves live in `pictures_classes.json`: one entry per folder
with its name, the Commons categories and searches to use, and the patterns
that refuse the wrong subject. A model about other species means editing that
file - or passing `--classes other.json` - and not this script.

Only the *thumbnail* is downloaded (iiurlwidth), sized by Commons' own
resizer, so no image library is needed here and the zip stays small enough to
upload to Teachable Machine in one go.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import csv
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from picture_rules import Rules, category_verdict, title_conflict, title_verdict

ROOT = Path(__file__).resolve().parents[1]
PICTURES = ROOT / "pictures"
MANIFEST = PICTURES / "manifest.json"
CREDITS = PICTURES / "CREDITS.md"
# Photos tools/check_pictures.py has thrown out (a hawk in the squirrel folder,
# a seed catalogue in the rose folder). Never download these again.
REJECTED = PICTURES / "rejected.json"

API = "https://commons.wikimedia.org/w/api.php"

# Wikimedia asks every automated client to say who it is.
USER_AGENT = (
    "DroneSurveyPictureFetcher/1.0 "
    "(school robotics project; contact: the project owner) Python-urllib"
)

# The width Commons should resize each photo to. Teachable Machine trains at
# 224x224, so 640 leaves plenty of detail without making a 60 MB zip.
THUMB_WIDTH = 640
MIN_WIDTH = 500
MIN_HEIGHT = 350

# Words that mean "this search result is not a photo of the living thing".
# Kept as whole words so "Maple" is not caught by "map".
BORING = re.compile(
    r"\b("
    r"map|maps|range|ranges|distribution|locator|diagram|chart|graph|drawing|"
    r"drawings|illustration|illustrations|sketch|engraving|lithograph|"
    r"painting|watercolour|watercolor|plate|stamp|stamps|coin|coins|logo|"
    r"sign|signs|poster|posters|book|cover|text|page|skeleton|skull|bones|"
    r"egg|eggs|nest|nests|nestling|taxidermy|specimen|specimens|herbarium|"
    r"seeds|pollen|microscope|x-ray|silhouette|icon|symbol|render|statue|"
    r"sculpture|drawing|graphic|clipart|cartoon|meme|screenshot|"
    r"catalogue|catalog|price\s*list|nursery|bulletin|journal|magazine|"
    r"advertisement|label|seed\s*packet"
    r")\b",
    re.IGNORECASE,
)


@dataclass
class ClassSpec:
    """One Teachable Machine class: the folder name and how to find photos."""

    name: str
    # Commons categories, searched first - they are curated by volunteers.
    categories: list[str] = field(default_factory=list)
    # Free-text searches, used when the categories are not enough.
    searches: list[str] = field(default_factory=list)
    # What a photo of this class is filed under on Commons, as a regex (see
    # picture_rules.py). Empty means "no opinion", which accepts more photos.
    expected: str = ""
    # A regex that must not appear in a candidate's filename.
    avoid: str = ""
    # True for a catch-all class ("Other"): refuse photos of living things.
    reject_living: bool = False


# The class list is data, not code: giving the app a different Teachable Machine
# means editing pictures_classes.json, not this script.
CLASSES_FILE = ROOT / "pictures_classes.json"


def _strings(value: object) -> list[str]:
    """A JSON list of strings, with blanks and non-strings dropped."""
    if not isinstance(value, list):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


def load_specs(path: Path) -> list[ClassSpec]:
    """Read the class list: folder name, categories, searches, what to refuse."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError:
        raise SystemExit(
            f"No class list at {path}. It ships with the project as "
            "pictures_classes.json - restore it, or pass --classes another-file.json."
        )
    except json.JSONDecodeError as exc:
        raise SystemExit(f"{path.name} is not valid JSON: {exc}")

    entries = data.get("classes") if isinstance(data, dict) else data
    if not isinstance(entries, list) or not entries:
        raise SystemExit(
            f'{path.name} needs a "classes" list with at least one class in it.'
        )

    specs: list[ClassSpec] = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise SystemExit(
                f'{path.name}: every class needs to be an object with a "name".'
            )
        name = str(entry.get("name") or "").strip()
        if not name:
            raise SystemExit(f'{path.name}: a class has no "name".')
        specs.append(
            ClassSpec(
                name=name,
                categories=_strings(entry.get("categories")),
                searches=_strings(entry.get("searches")),
                expected=str(entry.get("expected") or "").strip(),
                avoid=str(entry.get("avoid") or "").strip(),
                reject_living=bool(entry.get("reject_living")),
            )
        )

    seen: set[str] = set()
    for spec in specs:
        key = spec.name.casefold()
        if key in seen:
            raise SystemExit(
                f'{path.name}: "{spec.name}" appears twice; each class needs its '
                "own folder name."
            )
        seen.add(key)
    return specs


def rules_for(specs: list[ClassSpec]) -> Rules:
    """The photo rules for exactly these classes.

    A class the list gives no 'expected' or 'avoid' for falls back to the built-in
    patterns in picture_rules.py, so the original set stays as strict as it was.
    """
    return Rules(
        expected={spec.name: spec.expected for spec in specs if spec.expected},
        avoid={spec.name: spec.avoid for spec in specs if spec.avoid},
        reject_living=frozenset(spec.name for spec in specs if spec.reject_living),
    )


# Files older than this are dropped from a class when it is larger than asked
# for, so re-running with a smaller --per-class still behaves.
SAFE_EXT = ".jpg"


# --------------------------------------------------------------------------- #
#  Talking to Commons
# --------------------------------------------------------------------------- #
def get(url: str, retries: int = 3) -> bytes:
    """Fetch a URL, waiting a moment and retrying when Commons is busy."""
    last: Exception | None = None
    for attempt in range(retries):
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return response.read()
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last = exc
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"Could not fetch {url}: {last}")


def api(params: dict) -> dict:
    """One call to the Commons API."""
    query = urllib.parse.urlencode({**params, "format": "json", "formatversion": "2"})
    return json.loads(get(f"{API}?{query}").decode("utf-8"))


def photo_fields() -> dict:
    """The bits of file information this script needs."""
    return {
        "prop": "imageinfo",
        "iiprop": "url|mime|size|extmetadata|sha1",
        "iiurlwidth": str(THUMB_WIDTH),
        "iiextmetadatafilter": "LicenseShortName|Artist|LicenseUrl|ImageDescription",
    }


# Commons returns 429 when asked too fast. A run that gets throttled must say so
# out loud: "0 usable photos found" reads like "there are no photos of roses".
THROTTLED = 0


def _quiet_failure(where: str, exc: Exception) -> None:
    """Remember that Commons refused, and mention it once."""
    global THROTTLED
    THROTTLED += 1
    if THROTTLED == 1:
        print(f"\n   ! Commons refused {where}: {exc}")
        print("   ! That is throttling, not an empty category. Wait a minute and retry.")


def from_category(category: str, limit: int) -> list[dict]:
    """Files filed directly in a Commons category, following the pages.

    One request only ever returns the first page (50 files), no matter what
    icon gcmlimit asks for. A big category like Category:Rosa needs the
    continuation token, otherwise a top-up keeps seeing the same 50 photos it
    already has and reports "0 usable photos found".
    """
    found: list[dict] = []
    more: str = ""
    while len(found) < limit:
        params = {
            "action": "query",
            "generator": "categorymembers",
            "gcmtitle": f"Category:{category}",
            "gcmtype": "file",
            "gcmlimit": "50",
            **photo_fields(),
        }
        if more:
            params["gcmcontinue"] = more
        try:
            data = api(params)
        except Exception as exc:  # a missing category is fine; throttling is not
            _quiet_failure(f"Category:{category}", exc)
            break
        found += data.get("query", {}).get("pages", [])
        more = (data.get("continue") or {}).get("gcmcontinue", "")
        if not more:
            break
        time.sleep(0.4)  # be a good guest
    return found[:limit]


def from_search(term: str, limit: int) -> list[dict]:
    """Full-text search restricted to photos in the file namespace."""
    try:
        data = api(
            {
                "action": "query",
                "generator": "search",
                "gsrsearch": f"{term} filetype:bitmap",
                "gsrnamespace": "6",
                "gsrlimit": str(min(limit, 50)),
                **photo_fields(),
            }
        )
    except Exception as exc:
        _quiet_failure(repr(term), exc)
        return []
    return data.get("query", {}).get("pages", [])




# --------------------------------------------------------------------------- #
#  Judging one result
# --------------------------------------------------------------------------- #
def strip_html(value: str | None) -> str:
    """Credit fields arrive as HTML ('<a href=...>Jane Doe</a>'). Keep the name."""
    text = re.sub(r"<[^>]+>", "", value or "")
    return re.sub(r"\s+", " ", text).strip()


def slug(text: str, limit: int = 40) -> str:
    clean = re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-").lower()
    return clean[:limit] or "photo"


def usable(page: dict) -> dict | None:
    """Turn one API page into a download job, or None if it is not suitable."""
    title = page.get("title", "")
    info = (page.get("imageinfo") or [{}])[0]
    mime = info.get("mime", "")
    width = info.get("width") or 0
    height = info.get("height") or 0
    thumb = info.get("thumburl")
    if not thumb or not title:
        return None
    if mime != "image/jpeg":  # keep photographs only
        return None
    if width < MIN_WIDTH or height < MIN_HEIGHT:
        return None
    # Extreme panoramas and tall strips do not look like anything at 224x224.
    if height and not 0.4 <= width / height <= 2.6:
        return None
    if BORING.search(title) or title_verdict(title):
        return None

    meta = info.get("extmetadata") or {}
    return {
        "title": title,
        "thumb": thumb,
        "page": info.get("descriptionurl", ""),
        "sha1": info.get("sha1", ""),
        "artist": strip_html((meta.get("Artist") or {}).get("value")) or "unknown",
        "license": strip_html((meta.get("LicenseShortName") or {}).get("value")) or "unknown",
        "license_url": (meta.get("LicenseUrl") or {}).get("value", ""),
    }


# --------------------------------------------------------------------------- #
#  The set being built
# --------------------------------------------------------------------------- #
def load_manifest() -> dict:
    if MANIFEST.exists():
        try:
            return json.loads(MANIFEST.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    return {"classes": {}}


def count_images(folder: Path) -> int:
    return len([p for p in folder.glob(f"*{SAFE_EXT}") if p.is_file()])


def rejected_titles() -> set[str]:
    """Titles a previous check threw out, so a top-up cannot undo that work."""
    if not REJECTED.exists():
        return set()
    try:
        return {entry["title"] for entry in json.loads(REJECTED.read_text(encoding="utf-8"))}
    except (json.JSONDecodeError, KeyError, TypeError):
        return set()


def have_titles(manifest: dict) -> set[str]:
    """Every photo already in the set, so no picture lands in two classes."""
    return {
        entry["title"]
        for files in manifest.get("classes", {}).values()
        for entry in files
        if entry.get("title")
    } | rejected_titles()


def reconcile(folder: Path, kept: list[dict]) -> None:
    """Keep the manifest in step with the folder on disk.

    A run that is closed halfway (Ctrl-C, a dropped connection) leaves photos in
    the folder that the manifest has never heard of. They still count, and they
    still get a line in CREDITS.md - just with the credit marked unknown, which
    is the signal to look them up by hand.
    """
    kept[:] = [entry for entry in kept if (folder / entry["file"]).exists()]
    known = {entry["file"] for entry in kept}
    for photo in sorted(folder.glob(f"*{SAFE_EXT}")):
        if photo.name in known:
            continue
        kept.append(
            {
                "file": photo.name,
                "title": photo.name,
                "page": "",
                "artist": "unknown (find it in the Commons file history)",
                "license": "unknown",
                "license_url": "",
                "bytes": photo.stat().st_size,
                "added": time.strftime("%Y-%m-%d", time.localtime(photo.stat().st_mtime)),
            }
        )


def find_on_commons(stem: str) -> str | None:
    """Find the Commons file a downloaded photo came from.

    The filename is a slug of the Commons title (`045_sunflower-head.jpg` came
    from `File:Sunflower head.jpg`), which is enough to search for. The search
    results are then checked against that slug, so a similar-sounding file is not
    accepted as the answer - a wrong credit is worse than an honest "unknown".
    """
    try:
        data = api(
            {
                "action": "query",
                "list": "search",
                "srsearch": stem.replace("-", " "),
                "srnamespace": "6",
                "srlimit": "20",
            }
        )
    except Exception as exc:
        _quiet_failure(f"search for {stem!r}", exc)
        return None
    for hit in data.get("query", {}).get("search", []):
        title = hit.get("title", "")
        if slug(title.removeprefix("File:")) == stem:
            return title
    return None


def imageinfo_for(titles: list[str]) -> dict[str, dict]:
    """The credit fields for a batch of file titles, 50 per request."""
    found: dict[str, dict] = {}
    for start in range(0, len(titles), 50):
        batch = [title for title in titles[start : start + 50] if title.startswith("File:")]
        if not batch:
            continue
        try:
            data = api({"action": "query", "titles": "|".join(batch), **photo_fields()})
        except Exception as exc:
            _quiet_failure("credits lookup", exc)
            continue
        for page in data.get("query", {}).get("pages", []):
            info = (page.get("imageinfo") or [{}])[0]
            meta = info.get("extmetadata") or {}

            def field(key: str) -> str:
                return strip_html((meta.get(key) or {}).get("value"))

            found[page.get("title", "")] = {
                "page": info.get("descriptionurl", ""),
                "artist": field("Artist") or "unknown",
                "license": field("LicenseShortName") or "unknown",
                "license_url": field("LicenseUrl"),
            }
        time.sleep(0.3)  # be a good guest
    return found


def refresh_credits() -> int:
    """Rebuild CREDITS.md from the folders on disk, repairing what it can.

    A photo can reach pictures/ without the manifest knowing it - a run closed
    halfway, or a folder copied in by hand. It still gets uploaded to Teachable
    Machine, so it still needs a credit line. Each such photo is looked up on
    Commons by the slug in its filename; only if that fails is it written down as
    unknown, which is the signal to fix it by hand before publishing.
    """
    manifest = load_manifest()
    classes = manifest.setdefault("classes", {})
    repaired = 0
    still_unknown: list[str] = []
    folders = sorted(
        p for p in PICTURES.iterdir() if p.is_dir() and not p.name.startswith(("_", "."))
    )

    # A class whose folder has been renamed or removed must not keep a section in
    # CREDITS.md, or the file credits photos that are no longer in the set.
    for name in [name for name in classes if name not in {p.name for p in folders}]:
        del classes[name]

    for folder in folders:
        kept = classes.setdefault(folder.name, [])
        keep = list(kept)
        reconcile(folder, keep)
        lost = [entry for entry in keep if not str(entry.get("title", "")).startswith("File:")]
        if lost:
            titles = {}
            for entry in lost:
                stem = re.sub(r"^\d+_", "", Path(entry["file"]).stem)
                title = find_on_commons(stem)
                if title:
                    titles[entry["file"]] = title
                else:
                    still_unknown.append(f"{folder.name}/{entry['file']}")
            details = imageinfo_for(sorted(set(titles.values())))
            for entry in lost:
                title = titles.get(entry["file"])
                if not title or title not in details:
                    if not title:
                        continue  # already counted as unknown
                    still_unknown.append(f"{folder.name}/{entry['file']}")
                    continue
                entry.update(
                    {
                        "title": title,
                        "page": details[title]["page"],
                        "artist": details[title]["artist"],
                        "license": details[title]["license"],
                        "license_url": details[title]["license_url"],
                    }
                )
                repaired += 1
        classes[folder.name] = keep
        print(f"   {folder.name}: {count_images(folder)} photos, {len(lost)} need a credit")

    MANIFEST.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    write_credits(manifest)
    print(f"\nrepaired {repaired} credit lines")
    if still_unknown:
        print(f"{len(still_unknown)} could not be looked up and are marked unknown:")
        for name in still_unknown:
            print(f"   {name}")
        print("Add their photographer and licence to pictures/CREDITS.md by hand.")
    print("pictures/CREDITS.md and pictures/credits.csv rewritten")
    return 0


def fetch_categories_for(titles: list[str]) -> dict[str, list[str]] | None:
    """Commons categories for a batch of file titles, 50 per request.

    None means "Commons would not answer", which is not the same as "these files
    have no categories" - the caller has to tell them apart, or it downloads
    unverified photos.
    """
    found: dict[str, list[str]] = {}
    for start in range(0, len(titles), 50):
        batch = [title for title in titles[start : start + 50] if title.startswith("File:")]
        if not batch:
            continue
        data = None
        for attempt in range(3):
            try:
                data = api(
                    {
                        "action": "query",
                        "prop": "categories",
                        "cllimit": "60",
                        "clshow": "!hidden",
                        "titles": "|".join(batch),
                    }
                )
                break
            except Exception as exc:
                _quiet_failure("the category list", exc)
                time.sleep(3.0 * (attempt + 1))
        if data is None:
            return None
        for page in data.get("query", {}).get("pages", []):
            found[page.get("title", "")] = [
                item["title"].removeprefix("Category:")
                for item in page.get("categories", [])
            ]
        time.sleep(0.4)
    return found


def agree_with_class(
    spec: ClassSpec, jobs: list[dict], rules: Rules | None = None
) -> list[dict] | None:
    """Keep only the candidates whose Commons filing agrees with the class.

    This is the difference between a squirrel folder and a squirrel folder that
    also holds every frame of a red-tailed hawk someone photographed on the
    same walk. Doing it here means the bad photo is never downloaded at all.
    """
    if not jobs:
        return jobs
    categories = fetch_categories_for([job["title"] for job in jobs])
    if categories is None:
        return None  # unverified photos are worse than a shorter class
    kept: list[dict] = []
    for job in jobs:
        verdict = category_verdict(spec.name, categories.get(job["title"], []), rules)
        verdict = verdict or title_conflict(spec.name, job["title"], rules)
        if verdict is None:
            kept.append(job)
        else:
            print(f"   - skipped {Path(job['title']).name[:46]}: {verdict}")
    return kept


def download(job: dict) -> tuple[dict, bytes | None]:
    """Fetch one thumbnail. Returns the job and its bytes (None on failure)."""
    try:
        data = get(job["thumb"])
    except Exception:
        return job, None
    if not data.startswith(b"\xff\xd8\xff") or len(data) < 6000:
        return job, None  # not really a JPEG, or a broken stub
    return job, data


def build(
    specs: list[ClassSpec],
    per_class: int,
    clean: bool,
    rules: Rules | None = None,
) -> None:
    manifest = load_manifest() if not clean else {"classes": {}}
    seen = have_titles(manifest)

    for spec in specs:
        folder = PICTURES / spec.name
        folder.mkdir(parents=True, exist_ok=True)
        kept: list[dict] = manifest["classes"].setdefault(spec.name, [])
        # Drop entries whose file vanished and adopt photos an interrupted run
        # left behind, so the count on screen matches the folder.
        reconcile(folder, kept)
        need = per_class - len(kept)
        print(f"\n{spec.name}: {len(kept)} now, want {per_class}")
        if need <= 0:
            print("   already full")
            continue

        # Gather candidates: categories first (curated), then searches.
        candidates: list[dict] = []
        for category in spec.categories:
            # Ask for more than the class needs: categories are also where the
            # photos already in the set live, and rejected ones stay out.
            candidates += from_category(category, 200)
            if len(candidates) >= need * 4:
                break
        if len(candidates) < need * 3:
            for term in spec.searches:
                candidates += from_search(term, 50)
                if len(candidates) >= need * 4:
                    break

        jobs: list[dict] = []
        for page in candidates:
            job = usable(page)
            if job is None or job["title"] in seen or title_conflict(spec.name, job["title"], rules):
                continue
            if job["sha1"] in {entry.get("sha1") for entry in kept}:
                continue
            seen.add(job["title"])
            jobs.append(job)
            # Gather more than needed: the category check below will throw some
            # away. Every job handed to the pool is downloaded even after the
            # class is full, so this stays modest.
            if len(jobs) >= need * 2 + 12:
                break

        checked = agree_with_class(spec, jobs, rules)
        if checked is None:
            print(
                "   ! Commons would not say what these photos are, and an unchecked\n"
                "     photo is how a hawk ends up in the squirrel folder. Nothing\n"
                "     added to this class - run again in a minute."
            )
            continue
        jobs = checked[: need + 4]
        print(f"   {len(jobs)} usable photos found, taking up to {need}")
        added = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            for job, data in pool.map(download, jobs):
                if added >= need:
                    continue
                if data is None:
                    continue
                index = len(kept) + 1
                # "File:Eastern grey squirrel (48055831052).jpg" -> "eastern-grey-squirrel"
                stem = re.sub(r"^file:", "", Path(job["title"]).stem, flags=re.IGNORECASE)
                name = f"{index:03d}_{slug(stem)}{SAFE_EXT}"
                target = folder / name
                if target.exists():
                    continue
                target.write_bytes(data)
                kept.append(
                    {
                        "file": name,
                        "title": job["title"],
                        "page": job["page"],
                        "artist": job["artist"],
                        "license": job["license"],
                        "license_url": job["license_url"],
                        "bytes": len(data),
                        "added": time.strftime("%Y-%m-%d"),
                    }
                )
                added += 1
                print(f"   + {name}  ({len(data) // 1024} KB)", flush=True)
                # Saved as we go: closing the window mid-class keeps the credits
                # for everything already downloaded.
                MANIFEST.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        print(f"   {spec.name}: {len(kept)} photos")
        MANIFEST.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        write_credits(manifest)


def write_credits(manifest: dict) -> None:
    """A file that names every photographer, grouped by class."""
    lines = [
        "# Where the training photos came from",
        "",
        "Every photo in these folders was downloaded from Wikimedia Commons by",
        "`tools/fetch_pictures.py`. Each one is listed below with its photographer",
        "and licence, because most of them are CC BY or CC BY-SA, which require",
        "credit when the pictures are shared or the model is published.",
        "",
        "If you add your own photos, add them to the table too - and to the class",
        "folder whose name they belong in.",
        "",
    ]
    total = 0
    for name, files in manifest.get("classes", {}).items():
        if not files:
            continue
        total += len(files)
        lines += [f"## {name} ({len(files)} photos)", ""]
        lines += ["| file | photo | photographer | licence |", "| --- | --- | --- | --- |"]
        for entry in files:
            title = entry["title"].removeprefix("File:")
            photo = f"[{title}]({entry['page']})" if entry.get("page") else title
            lines.append(
                f"| `{entry['file']}` | {photo} | {entry['artist']} | {entry['license']} |"
            )
        lines.append("")
    lines += [f"Total: {total} photos.", ""]
    CREDITS.write_text("\n".join(lines), encoding="utf-8")

    # The same thing as a spreadsheet, in case someone wants to sort it.
    with (PICTURES / "credits.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["class", "file", "commons title", "page", "photographer", "licence"])
        for name, files in manifest.get("classes", {}).items():
            for entry in files:
                writer.writerow(
                    [
                        name,
                        entry["file"],
                        entry["title"],
                        entry.get("page", ""),
                        entry.get("artist", ""),
                        entry.get("license", ""),
                    ]
                )


def shrink_all(max_edge: int = 448, quality: int = 85) -> None:
    """Re-save every photo at most `max_edge` pixels wide.

    Teachable Machine trains at 224x224, so 448 is twice the size the model ever
    sees: no detail lost, but the set drops from ~130 MB to well under 50 MB,
    which is what makes one zip upload possible instead of several.
    """
    try:
        from PIL import Image
    except ImportError:
        print("Shrinking needs Pillow:  pip install pillow")
        return

    before = sum(p.stat().st_size for p in PICTURES.rglob("*.jpg"))
    changed = 0
    for photo in sorted(PICTURES.rglob("*.jpg")):
        if any(part.startswith("_") for part in photo.parts):
            continue
        try:
            with Image.open(photo) as image:
                # Already small enough: leave it alone rather than compress it twice.
                if max(image.size) <= max_edge:
                    continue
                image = image.convert("RGB")
                image.thumbnail((max_edge, max_edge), Image.LANCZOS)
                image.save(photo, "JPEG", quality=quality, optimize=True, progressive=True)
            changed += 1
        except Exception as exc:  # a broken file is check_pictures.py's problem
            print(f"   skipped {photo.name}: {exc}")
    after = sum(p.stat().st_size for p in PICTURES.rglob("*.jpg"))
    print(
        f"Re-saved {changed} photos at {max_edge}px: "
        f"{before / 1024 / 1024:.0f} MB -> {after / 1024 / 1024:.0f} MB"
    )


def make_zip(target: Path | None = None) -> Path:
    """Zip the class folders for uploading to Teachable Machine.

    Only the folders go in, at the top level of the zip, with no wrapper
    directory and no notes files - Teachable Machine reads one folder as one
    class.
    """
    import zipfile

    target = target or (ROOT / "pictures.zip")
    folders = sorted(
        p for p in PICTURES.iterdir() if p.is_dir() and not p.name.startswith(("_", "."))
    )
    if not folders:
        raise SystemExit("There are no class folders in pictures/ yet.")
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for folder in folders:
            for photo in sorted(folder.iterdir()):
                if photo.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}:
                    archive.write(photo, f"{folder.name}/{photo.name}")
    return target


def report() -> None:
    """Say what is in pictures/ right now."""
    manifest = load_manifest()
    print("\nClass                photos  newest")
    print("-------------------  ------  ----------")
    total = 0
    for folder in sorted(
        p for p in PICTURES.iterdir() if p.is_dir() and not p.name.startswith(("_", "."))
    ):
        files = manifest.get("classes", {}).get(folder.name, [])
        newest = max((entry.get("added", "") for entry in files), default="")
        count = count_images(folder)
        total += count
        print(f"{folder.name:<19}  {count:>6}  {newest}")
    print(f"{'TOTAL':<19}  {total:>6}")
    # Only the source photos: _rotated/ is 28,800 spun copies and _upload/ is
    # the small set for Teachable Machine, both made by augment_pictures.py.
    size = sum(
        p.stat().st_size
        for p in PICTURES.rglob("*.jpg")
        if not any(part.startswith("_") for part in p.relative_to(PICTURES).parts)
    )
    print(f"\n{total} photos, {size / 1024 / 1024:.1f} MB on disk")


def main(argv: list[str] | None = None) -> int:
    # Commons titles are not all Latin script: printing one on a cp1252
    # console used to kill a whole run with UnicodeEncodeError. Let the
    # console take whatever a title holds, standing in for the rest.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass
    parser = argparse.ArgumentParser(
        description=(
            "Download openly licensed photos into pictures/<class>/ folders, "
            "ready to upload to Teachable Machine."
        )
    )
    parser.add_argument(
        "--per-class",
        type=int,
        default=80,
        help="how many photos each class should end up with (default 80)",
    )
    parser.add_argument(
        "--only",
        action="append",
        metavar="CLASS",
        help="only do this class (repeat for more)",
    )
    parser.add_argument(
        "--classes",
        type=Path,
        default=CLASSES_FILE,
        metavar="FILE",
        help=(
            "the class list to build (default: pictures_classes.json); point it at "
            "another file for a different Teachable Machine"
        ),
    )
    parser.add_argument(
        "--zip",
        action="store_true",
        help="also write pictures.zip for the Teachable Machine upload",
    )
    parser.add_argument(
        "--clean",
        action="store_true",
        help="ignore the old manifest and start the folders again",
    )
    parser.add_argument(
        "--report",
        action="store_true",
        help="only print what is already in pictures/",
    )
    parser.add_argument(
        "--credits",
        action="store_true",
        help=(
            "rebuild pictures/CREDITS.md from the folders on disk, looking up "
            "any photo whose photographer and licence were lost"
        ),
    )
    parser.add_argument(
        "--shrink",
        type=int,
        nargs="?",
        const=448,
        metavar="PIXELS",
        help=(
            "re-save every photo at most this wide (default 448) so the zip "
            "uploads easily; needs pip install pillow"
        ),
    )
    args = parser.parse_args(argv)

    PICTURES.mkdir(parents=True, exist_ok=True)
    if args.shrink:
        shrink_all(args.shrink)
        manifest = load_manifest()
        for name, files in manifest.get("classes", {}).items():
            for entry in files:
                path = PICTURES / name / entry["file"]
                if path.exists():
                    entry["bytes"] = path.stat().st_size
        MANIFEST.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        write_credits(manifest)
        report()
        return 0
    if args.report:
        report()
        return 0
    if args.credits:
        return refresh_credits()

    specs = load_specs(args.classes)
    rules = rules_for(specs)
    if args.only:
        wanted = {name.strip().casefold() for name in args.only}
        chosen = [spec for spec in specs if spec.name.casefold() in wanted]
        if not chosen:
            names = ", ".join(spec.name for spec in specs)
            print(f"No class called that. Try one of: {names}")
            return 1
        specs = chosen

    build(specs, args.per_class, args.clean, rules)
    write_credits(load_manifest())
    report()
    if args.zip:
        print(f"\nWrote {make_zip()}")
    else:
        print("\nRun with --zip when you are ready to upload to Teachable Machine.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
