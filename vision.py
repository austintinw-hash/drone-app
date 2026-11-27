"""
vision.py
=========
Asking Gemini "what plant or animal is in this photo?".

Uses the official `google-genai` SDK with the `gemini-2.5-flash` model and
*structured output*: instead of a paragraph of text we ask for JSON that
matches a schema, so we always get the same four fields back:

    found         - did Gemini actually see a plant or animal?
    category      - "plant", "animal" or "none"
    species_name  - e.g. "Common oak (Quercus robur)"
    description   - one short sentence a human can read

The API key comes from GEMINI_API_KEY in your .env file.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path

from config import Settings

# The JSON shape we want back. Gemini is guaranteed to follow it.
RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "found": {
            "type": "boolean",
            "description": "True only if a plant or animal is clearly visible.",
        },
        "category": {"type": "string", "enum": ["plant", "animal", "none"]},
        "species_name": {
            "type": "string",
            "description": (
                "Common and scientific name, e.g. 'Common oak (Quercus robur)'. "
                "Use 'Not identified' when nothing was found."
            ),
        },
        "description": {
            "type": "string",
            "description": "One short sentence (max 30 words) describing what is visible.",
        },
    },
    "required": ["found", "category", "species_name", "description"],
}

PROMPT = (
    "You are a field biologist looking at a photo taken by a drone. "
    "Identify the most likely plant or animal species in the image. "
    "If the image is a test pattern, a plain landscape, or you genuinely "
    "cannot see a plant or animal, set found to false, category to 'none', "
    "species_name to 'Not identified', and still describe what the picture shows. "
    "Never invent a species you cannot see."
)

# Note: the phone lens does not use Gemini any more. It runs the team's own
# Teachable Machine model in the browser (see lens.py), so there is no prompt
# for a hand-held photo here.

# Model names come and go: Google retires older models for new API keys
# ("This model is no longer available to new users"). So if the model in your
# .env cannot be used, the app quietly steps down this list and remembers the
# first model that answers. You can put any name you like in GEMINI_MODEL.
FALLBACK_MODELS = (
    "gemini-3.8-flash",
    "gemini-flash-latest",
    "gemini-3.6-flash",
    "gemini-3.5-flash",
    "gemini-flash-lite-latest",
    "gemini-3-flash-preview",
)

# Google's servers are sometimes simply busy (503 "high demand") for one model
# while another model is fine. So: wait a moment and retry, then try the next
# name in the list above.
TRANSIENT_RETRIES = 2
TRANSIENT_BACKOFF_S = (3.0, 8.0)


class VisionError(Exception):
    """Raised when Gemini cannot be reached or its answer cannot be read."""


@dataclass
class Sighting:
    """What Gemini saw in one photo."""

    found: bool
    category: str
    species_name: str
    description: str

    @classmethod
    def not_identified(cls, reason: str = "Not identified") -> "Sighting":
        return cls(found=False, category="none", species_name=reason, description=reason)


class PlantAnimalIdentifier:
    """Wraps the Gemini client so the rest of the app makes one simple call."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._client = None
        # The model that actually answered, once we know it.
        self._active_model: str | None = None
        self._model_note_printed = False

    # --------------------------------------------------------------- #
    #  Client setup (done lazily, so importing this file never fails)
    # --------------------------------------------------------------- #
    @property
    def client(self):
        if self._client is None:
            try:
                from google import genai
            except ImportError as exc:
                raise VisionError(
                    "The google-genai package is missing. Run:\n"
                    "    pip install -r requirements.txt"
                ) from exc
            try:
                self._client = genai.Client(api_key=self.settings.gemini_api_key)
            except Exception as exc:  # noqa: BLE001 - e.g. an empty or malformed key
                raise VisionError(
                    "Could not create the Gemini client. Check GEMINI_API_KEY in .env.\n"
                    f"Detail: {exc}"
                ) from exc
        return self._client

    @property
    def active_model(self) -> str:
        """The model in use: the configured one until a fallback is needed."""
        return self._active_model or self.settings.gemini_model

    def _candidate_models(self) -> list[str]:
        """Configured model first, then the fallbacks, without duplicates."""
        models = [self.active_model, *FALLBACK_MODELS]
        seen: list[str] = []
        for model in models:
            if model and model not in seen:
                seen.append(model)
        return seen

    @staticmethod
    def _is_model_error(exc: Exception) -> bool:
        """True when the failure is 'that model name does not work here'."""
        message = str(exc).lower()
        markers = (
            "no longer available",
            "is not found",
            "not_found",
            "not supported",
            "does not exist",
            "unsupported model",
        )
        return any(marker in message for marker in markers)

    def _remember(self, model: str) -> None:
        """Keep the working model, and say so once if it is not the .env one."""
        self._active_model = model
        if model != self.settings.gemini_model and not self._model_note_printed:
            self._model_note_printed = True
            print(
                f"  [gemini] '{self.settings.gemini_model}' is not available for this key, "
                f"using '{model}' instead (put GEMINI_MODEL={model} in .env to make it quiet).",
                flush=True,
            )

    @staticmethod
    def _is_transient(exc: Exception) -> bool:
        """True for 'try again' errors such as 503 high demand or a timeout."""
        message = str(exc).lower()
        markers = (
            "503",
            "unavailable",
            "high demand",
            "429",
            "resource_exhausted",
            "rate limit",
            "deadline exceeded",
            "timed out",
            "timeout",
            "500 internal",
        )
        return any(marker in message for marker in markers)

    @staticmethod
    def _is_network_error(exc: Exception) -> bool:
        """True when the computer could not reach Google at all (DNS/Wi-Fi/VPN)."""
        message = str(exc).lower()
        markers = (
            "getaddrinfo failed",
            "name or service not known",
            "connection reset",
            "connection aborted",
            "server disconnected",
            "max retries exceeded",
            "network is unreachable",
            "temporary failure in name resolution",
        )
        return any(marker in message for marker in markers)

    @staticmethod
    def _is_daily_quota(exc: Exception) -> bool:
        """True when this model's free-tier allowance for today is used up.

        Google's free tier allows a small number of requests per day *per model*,
        so the fix is to use a different model rather than to wait a few seconds.
        """
        message = str(exc).lower()
        return "perday" in message or "per day" in message or "per-day" in message

    def _generate(self, model: str, contents, config=None):
        """Call Gemini, waiting out busy servers and stepping down dead models.

        Order of attempts: the model you configured, then each fallback model.
        A busy server (503) is retried a couple of times before moving on, so a
        temporary Google hiccup does not abort the mission.
        """
        candidates = [model, *(c for c in self._candidate_models() if c != model)]
        problems: list[str] = []

        for candidate in candidates:
            if candidate != candidates[0]:
                print(f"  [gemini] trying model {candidate} ...", flush=True)
            for attempt in range(TRANSIENT_RETRIES):
                try:
                    response = self.client.models.generate_content(
                        model=candidate, contents=contents, config=config
                    )
                    self._remember(candidate)
                    return response
                except Exception as exc:  # noqa: BLE001 - sorted out below
                    # No internet is not about the model name: retry the same one
                    # a couple of times, then explain the real problem.
                    if self._is_network_error(exc):
                        if attempt < TRANSIENT_RETRIES - 1:
                            wait = TRANSIENT_BACKOFF_S[min(attempt, len(TRANSIENT_BACKOFF_S) - 1)]
                            print(
                                "  [gemini] no connection to Google; "
                                f"retrying in {wait:.0f}s ...",
                                flush=True,
                            )
                            time.sleep(wait)
                            continue
                        raise VisionError(self.friendly_error(exc)) from exc
                    # Today's free-tier allowance for this model is gone. Waiting
                    # a few seconds cannot help, so jump straight to the next model.
                    if self._is_daily_quota(exc):
                        print(
                            f"  [gemini] {candidate} has used up its free-tier quota "
                            "for today; switching model ...",
                            flush=True,
                        )
                        problems.append(
                            f"{candidate}: daily free-tier quota used up (resets at "
                            "midnight Pacific time)"
                        )
                        break
                    if self._is_transient(exc) and attempt < TRANSIENT_RETRIES - 1:
                        wait = TRANSIENT_BACKOFF_S[min(attempt, len(TRANSIENT_BACKOFF_S) - 1)]
                        print(
                            f"  [gemini] {candidate} is busy right now (temporary); "
                            f"retrying in {wait:.0f}s ...",
                            flush=True,
                        )
                        time.sleep(wait)
                        continue
                    # A bad key or a broken request will not get better by
                    # trying other model names, so report it straight away.
                    if not self._is_model_error(exc) and not self._is_transient(exc):
                        raise VisionError(self.friendly_error(exc)) from exc
                    problems.append(f"{candidate}: {exc}")
                    break

        raise VisionError(
            "Gemini could not answer with any of these models: "
            f"{', '.join(candidates)}\n"
            "If they are all 'not available', set GEMINI_MODEL in .env to a model your "
            "key can use (https://ai.google.dev/gemini-api/docs/models).\n"
            "If they all ran out of free-tier quota, the daily allowance is used up "
            "(20 requests per day per model on the free plan) - it resets at midnight "
            "Pacific time, or add billing to your Google AI Studio project for a much "
            "higher limit (see https://ai.dev/rate-limit).\n"
            "If they are all 'high demand', just wait a minute and run again.\n"
            + "\n".join(problems)
        )

    # --------------------------------------------------------------- #
    #  The one method the mission uses
    # --------------------------------------------------------------- #
    def identify(
        self,
        photo_path: Path,
        mime_type: str = "image/png",
        prompt: str | None = None,
    ) -> Sighting:
        """Send one photo to Gemini and read back a structured answer.

        This is a normal (blocking) call because Gemini is synchronous; main.py
        runs it in a thread so the drone's async flight code is not blocked.
        """
        print(f"  [gemini] identifying {Path(photo_path).name} ...", flush=True)
        return self.identify_bytes(Path(photo_path).read_bytes(), mime_type, prompt=prompt)

    def identify_bytes(
        self,
        image_bytes: bytes,
        mime_type: str = "image/png",
        prompt: str | None = None,
    ) -> Sighting:
        """Same as `identify`, but for an image that is already in memory.

        Handy for tests and for any caller that already holds the bytes; nothing
        is written to disk unless the photo is being kept.
        """
        from google.genai import types

        response = self._generate(
            self.active_model,
            contents=[
                prompt or PROMPT,
                types.Part.from_bytes(data=image_bytes, mime_type=mime_type),
            ],
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_json_schema=RESPONSE_SCHEMA,
            ),
        )
        return self._parse(response)

    # --------------------------------------------------------------- #
    #  A cheap check used by `python main.py --check`
    # --------------------------------------------------------------- #
    def ping(self) -> str:
        """Send a ten-token text prompt and report which model answered."""
        from google.genai import types

        self._generate(
            self.active_model,
            contents="Reply with exactly one word: OK",
            config=types.GenerateContentConfig(max_output_tokens=10),
        )
        return self.active_model

    @staticmethod
    def _parse(response) -> Sighting:
        """Turn the model's JSON answer into a Sighting."""
        # The SDK usually gives a ready-made object in `.parsed`.
        parsed = getattr(response, "parsed", None)
        data: dict | None = None
        if isinstance(parsed, dict):
            data = parsed
        elif parsed is not None and hasattr(parsed, "model_dump"):
            data = parsed.model_dump()
        if data is None:
            text = (getattr(response, "text", "") or "").strip()
            text = text.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
            try:
                data = json.loads(text)
            except json.JSONDecodeError as exc:
                raise VisionError(
                    f"Gemini replied with something that is not JSON, so the species "
                    f"could not be read. Raw reply: {text[:300]!r}"
                ) from exc

        return Sighting(
            found=bool(data.get("found", False)),
            category=str(data.get("category", "none")),
            species_name=str(data.get("species_name") or "Not identified").strip(),
            description=str(data.get("description") or "").strip(),
        )

    def friendly_error(self, exc: Exception) -> str:
        """Translate the most common Gemini errors into advice."""
        message = str(exc)
        lower = message.lower()
        if self._is_network_error(exc):
            return (
                "Could not reach Google's Gemini servers. This is a network problem, "
                "not a bad API key: check the Wi-Fi/Ethernet cable, any VPN or school "
                "firewall, and that the clock on this computer is correct, then run "
                f"again.\nDetail: {message}"
            )
        if "api key" in lower or "401" in lower or "unauthenticated" in lower or "permission" in lower:
            return (
                "Gemini rejected the API key. Get a fresh key from "
                "https://aistudio.google.com/apikey , paste it into GEMINI_API_KEY "
                f"in .env and try again.\nDetail: {message}"
            )
        if self._is_model_error(exc):
            return (
                f"The model '{self.active_model}' is not available for this key, and no "
                "fallback model worked either. Set GEMINI_MODEL in .env to a model your "
                f"key can use (see https://ai.google.dev/gemini-api/docs/models).\n"
                f"Detail: {message}"
            )
        if self._is_daily_quota(exc):
            return (
                "The free-tier quota for this model is used up for today (Google's "
                "free plan allows about 20 requests per day per model). Nothing is "
                "wrong with the key or the code: wait for the quota to reset at "
                "midnight Pacific time, use a different model in GEMINI_MODEL, or "
                f"enable billing on the AI Studio project.\nDetail: {message}"
            )
        if "quota" in lower or "429" in lower or "rate" in lower:
            return (
                "Gemini rate limit or free-tier quota reached. Wait a minute and retry, "
                f"or slow the mission down.\nDetail: {message}"
            )
        return f"Gemini call failed: {message}"

    def close(self) -> None:
        if self._client is not None:
            try:
                self._client.close()
            except Exception:  # noqa: BLE001 - closing must never crash the mission
                pass
            self._client = None
