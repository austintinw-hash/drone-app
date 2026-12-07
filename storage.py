"""
storage.py
==========
The cloud half of the mission:

    1. upload each photo into the Supabase Storage bucket "drone-photos"
    2. save one row per photo into the Supabase table "sightings"

Both are done with the official `supabase` Python client, using the URL and key
from your .env file.

If Supabase is not set up yet, this module tells you exactly what to fix
(bucket missing? table missing? permissions?) instead of throwing a wall of
JSON at you.
"""

from __future__ import annotations

from pathlib import Path

from config import Settings
from drone import Position
from vision import Sighting


class SupabaseSetupError(Exception):
    """Supabase answered, but this project is not ready yet."""


class SightingStore:
    """Uploads photos and writes sighting rows."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._client = None
        self._bucket_checked = False

    # --------------------------------------------------------------- #
    #  Client
    # --------------------------------------------------------------- #
    @property
    def client(self):
        if self._client is None:
            try:
                from supabase import create_client
            except ImportError as exc:
                raise SupabaseSetupError(
                    "The supabase package is missing. Run:\n"
                    "    pip install -r requirements.txt"
                ) from exc
            try:
                self._client = create_client(
                    self.settings.supabase_url, self.settings.supabase_key
                )
            except Exception as exc:  # noqa: BLE001 - usually a bad URL or key
                raise SupabaseSetupError(
                    self._paused_hint(exc)
                    or (
                        "Could not create the Supabase client. Check SUPABASE_URL and "
                        f"SUPABASE_KEY in .env.\nDetail: {exc}"
                    )
                ) from exc
        return self._client

    # --------------------------------------------------------------- #
    #  Health checks (used by `python main.py --check`)
    # --------------------------------------------------------------- #
    def check_bucket(self) -> None:
        """Make sure the storage bucket exists and is reachable.

        Note: `get_bucket()` is an admin-only call, so a publishable key gets a
        misleading "Bucket not found" even when the bucket is fine. Listing the
        root folder is allowed, so that is what we use instead - it returns an
        empty list for an empty bucket and a real error only if it is missing.
        """
        try:
            self.client.storage.from_(self.settings.supabase_bucket).list(path="")
        except Exception as exc:  # noqa: BLE001
            raise SupabaseSetupError(self._bucket_hint(exc)) from exc
        self._bucket_checked = True

    def check_table(self) -> None:
        """Make sure the sightings table exists and is reachable."""
        try:
            self.client.table(self.settings.supabase_table).select("id").limit(1).execute()
        except Exception as exc:  # noqa: BLE001
            raise SupabaseSetupError(self._table_hint(exc)) from exc

    def list_sightings(self, limit: int = 60) -> list[dict]:
        """Read the newest sighting rows, for the gallery in the web app."""
        try:
            response = (
                self.client.table(self.settings.supabase_table)
                .select("*")
                .order("captured_at", desc=True)
                .limit(limit)
                .execute()
            )
        except Exception as exc:  # noqa: BLE001
            raise SupabaseSetupError(self._table_hint(exc)) from exc
        return list(getattr(response, "data", None) or [])

    # --------------------------------------------------------------- #
    #  Uploading
    # --------------------------------------------------------------- #
    def upload_photo(self, photo_path: Path, mime_type: str, waypoint_name: str) -> str:
        """Upload one photo and return the public URL to put in the database."""
        object_name = self._object_name(Path(photo_path).name, waypoint_name)
        photo = Path(photo_path)

        if self.settings.dry_run:
            pretend = f"{self.settings.supabase_url}/storage/v1/object/public/{self.settings.supabase_bucket}/{object_name}"
            print(f"  [dry run] would upload {photo.name} -> {object_name}", flush=True)
            return pretend

        if not self._bucket_checked:
            self.check_bucket()

        try:
            self.client.storage.from_(self.settings.supabase_bucket).upload(
                path=object_name,
                file=photo.read_bytes(),
                file_options={
                    "content-type": mime_type or "image/png",
                    # upsert lets you re-run a mission with the same timestamps
                    "upsert": "true",
                },
            )
        except Exception as exc:  # noqa: BLE001
            raise SupabaseSetupError(self._upload_hint(exc)) from exc

        public_url = self._public_url(object_name)
        print(f"  [supabase] uploaded {photo.name} ({photo.stat().st_size / 1024:.0f} KB)", flush=True)
        return public_url

    def stored_photo_url(self, photo_path: Path, waypoint_name: str) -> str | None:
        """The URL of this photo if it is already in the bucket, else None.

        A retry can find the photo an earlier attempt uploaded, whose answer
        never arrived. Uploading it again would be an update, and the bucket's
        policy only allows an insert, so ask instead of sending it twice.
        """
        object_name = self._object_name(Path(photo_path).name, waypoint_name)
        folder, _, filename = object_name.rpartition("/")
        try:
            entries = self.client.storage.from_(self.settings.supabase_bucket).list(
                path=folder
            )
        except Exception:  # noqa: BLE001 - not stored, or no network yet
            return None
        names = {str(entry.get("name")) for entry in entries or []}
        return self._public_url(object_name) if filename in names else None

    # --------------------------------------------------------------- #
    #  Saving the sighting row
    # --------------------------------------------------------------- #
    def save_sighting(
        self,
        sighting: Sighting,
        photo_url: str,
        position: Position,
        photo_path: Path,
        waypoint_name: str,
        captured_at: str | None = None,
        dedupe_by_photo_file: bool = False,
    ) -> dict:
        """Insert one row describing what was seen, and where.

        `dedupe_by_photo_file` is for a retry from the waiting list. The local
        photo name is unique, so a row that was already written (even if its
        answer never arrived) is found instead of being inserted again.
        """
        row = {
            "species_name": sighting.species_name,
            "description": sighting.description,
            "category": sighting.category,
            "photo_url": photo_url,
            "latitude": round(position.latitude_deg, 7),
            "longitude": round(position.longitude_deg, 7),
            "altitude_m": round(position.absolute_altitude_m, 2),
            "waypoint_name": waypoint_name,
            "photo_file": Path(photo_path).name,
        }
        if captured_at:
            # A sighting uploaded later still belongs at the time it was found.
            row["captured_at"] = captured_at

        if self.settings.dry_run:
            print(f"  [dry run] would insert into '{self.settings.supabase_table}': {row}", flush=True)
            return row

        if dedupe_by_photo_file:
            existing = self.row_for_photo(Path(photo_path).name)
            if existing:
                print(
                    f"  [supabase] '{sighting.species_name}' is already saved; "
                    "keeping one row",
                    flush=True,
                )
                return existing

        try:
            response = self.client.table(self.settings.supabase_table).insert(row).execute()
        except Exception as exc:  # noqa: BLE001
            raise SupabaseSetupError(self._table_hint(exc)) from exc

        saved = response.data[0] if getattr(response, "data", None) else row
        print(
            f"  [supabase] saved row for '{sighting.species_name}' at "
            f"{row['latitude']:.5f}, {row['longitude']:.5f}",
            flush=True,
        )
        return saved

    def row_for_photo(self, filename: str) -> dict | None:
        """The row already stored for this local photo, if there is one.

        The waiting list asks this before a retry, so a sighting whose row was
        written but whose answer never arrived is finished, not sent again.
        """
        try:
            response = (
                self.client.table(self.settings.supabase_table)
                .select("id, photo_file")
                .eq("photo_file", filename)
                .limit(1)
                .execute()
            )
        except Exception as exc:  # noqa: BLE001
            raise SupabaseSetupError(self._table_hint(exc)) from exc
        rows = list(getattr(response, "data", None) or [])
        return rows[0] if rows else None

    # --------------------------------------------------------------- #
    #  Helpers
    # --------------------------------------------------------------- #
    def _public_url(self, object_name: str) -> str:
        """The address a browser can open for one stored photo."""
        public_url = self.client.storage.from_(self.settings.supabase_bucket).get_public_url(
            object_name
        )
        # supabase-py sometimes wraps the URL in quotes or a list-like string.
        if isinstance(public_url, list):
            public_url = public_url[0] if public_url else ""
        return str(public_url).strip().strip('"')

    @staticmethod
    def _object_name(filename: str, waypoint_name: str) -> str:
        """Where the file lives inside the bucket, e.g. 'mission/wp-01_home.png'."""
        safe_name = "".join(
            character if character.isalnum() or character in "-_" else "-"
            for character in waypoint_name.lower()
        ).strip("-")
        return f"mission/{safe_name or 'waypoint'}/{filename}"

    def _paused_hint(self, exc: Exception) -> str | None:
        """A paused project answers nothing at all - say which thing that is.

        Supabase takes the hostname out of DNS while a Free-plan project sleeps,
        so the client sees `getaddrinfo failed`, which looks exactly like having
        no internet. It is neither a bad key nor a missing bucket.
        """
        message = str(exc)
        lowered = message.lower()
        asleep = (
            "getaddrinfo" in lowered
            or "name or service not known" in lowered
            or "nodename nor servname" in lowered
            or "temporary failure in name resolution" in lowered
            or "paused" in lowered
        )
        if not asleep:
            return None
        return (
            f"Supabase is not answering at {self.settings.supabase_url} - the "
            "project is PAUSED (or that address is wrong).\n"
            "A Free-plan project pauses after about a week without use, and its "
            "address stops resolving until it is resumed. No data is lost.\n"
            "Fix it in the browser:\n"
            "  1. open https://supabase.com/dashboard\n"
            "  2. pick the organisation, then the paused project\n"
            "  3. press Resume project and confirm\n"
            "  4. wait a couple of minutes, then run: python main.py --check\n"
            f"Detail: {message}"
        )

    def _bucket_hint(self, exc: Exception) -> str:
        message = str(exc)
        paused = self._paused_hint(exc)
        if paused:
            return paused
        return (
            f"The Supabase storage bucket '{self.settings.supabase_bucket}' is not "
            "reachable. Two ways to fix it:\n"
            "  1. the one-click way: run supabase_setup.sql in the SQL editor\n"
            "     (its last query reports whether the bucket was really created)\n"
            "  2. by hand: Storage -> New bucket, name it exactly "
            + self.settings.supabase_bucket
            + ", tick 'Public'\n"
            "If you already ran the SQL, check whether an earlier statement "
            "failed (the editor shows errors in red) and run the whole file again.\n"
            f"Detail: {message}"
        )

    def _table_hint(self, exc: Exception) -> str:
        message = str(exc)
        lowered = message.lower()
        paused = self._paused_hint(exc)
        if paused:
            return paused
        if "permission denied" in lowered or "42501" in lowered:
            return (
                f"The publishable key is not allowed to use the table "
                f"'{self.settings.supabase_table}' yet: the table exists, but the "
                "GRANT statements never ran.\n"
                "Open supabase_setup.sql, copy the WHOLE file into the Supabase SQL "
                "editor and press Run - it grants the access and then prints a check "
                "table where every line should say 'ok'.\n"
                f"Detail: {message}"
            )
        if "row-level security" in lowered or "policy" in lowered:
            return (
                f"The Supabase table '{self.settings.supabase_table}' exists but is "
                "blocked by Row Level Security. Run supabase_setup.sql in the "
                "Supabase SQL editor to add the demo policies (it allows the public "
                f"publishable key to insert and read).\nDetail: {message}"
            )
        if "does not exist" in lowered or "42p01" in lowered or "pgrst205" in lowered:
            return (
                f"There is no table named '{self.settings.supabase_table}' in your "
                "Supabase project yet. Paste supabase_setup.sql into Supabase -> SQL "
                f"Editor and press Run.\nDetail: {message}"
            )
        return f"Supabase rejected the request: {message}"

    def _upload_hint(self, exc: Exception) -> str:
        message = str(exc)
        lowered = message.lower()
        paused = self._paused_hint(exc)
        if paused:
            return paused
        if "bucket not found" in lowered or "not_found" in lowered:
            return self._bucket_hint(exc)
        if "row-level security" in lowered or "policy" in lowered or "unauthorized" in lowered:
            return (
                f"Supabase refused the upload into '{self.settings.supabase_bucket}'. "
                "Run supabase_setup.sql to add the storage policies, or upload through "
                "the dashboard once to check the bucket is public.\n"
                f"Detail: {message}"
            )
        if "invalid" in lowered and "key" in lowered:
            return (
                "Supabase rejected SUPABASE_KEY in .env. Copy the publishable key "
                f"again from Project Settings -> API keys.\nDetail: {message}"
            )
        return f"Upload failed: {message}"
