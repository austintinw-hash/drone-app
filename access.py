"""
access.py
=========
Who may talk to the server, and what they may touch.

The dashboard can start a flight, rewrite `.env` and show every photo ever
saved, so it is not something to leave open to whatever else is on the school
Wi-Fi. Two rules run before any page or API answers:

    this computer    everything, no password. 127.0.0.1 can only be reached by
                     somebody sitting at the keyboard.
    a phone/tablet   the phone lens only, and only with the key.

The key is one random word kept in `.env` as `LENS_TOKEN`. The phone receives
it once, inside the address the terminal prints (`/lens?k=...`); the server
then puts it in an HttpOnly cookie and redirects to plain `/lens`, so the key
never stays in the address bar, never lands in browser history, and cannot be
read by the page's own JavaScript.

Nothing here raises: every path either allows the request or returns a small
self-contained page that says what to do instead.
"""

from __future__ import annotations

import hmac
import threading
import time
from collections import defaultdict, deque
from urllib.parse import urlencode

from flask import Response, redirect, request

# One cookie, one query parameter, one header name.
COOKIE_NAME = "drone_lens"
QUERY_KEY = "k"
HEADER_NAME = "X-Lens-Key"
COOKIE_DAYS = 30

# What a device on the network may use: the lens page and the things it loads.
# Everything else - flights, settings, the gallery, stored photos - stays local.
REMOTE_PATHS = ("/lens", "/favicon.ico", "/trust.crt")
REMOTE_PREFIXES = ("/ui/", "/api/lens/", "/lens-model/")

# Loopback addresses that mean "the computer this is running on".
_LOOPBACK = {"127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost"}

# The lens page asks the phone for a camera, a location and pictures of what the
# model needs. Only this app's own files may run, and nothing may be framed.
#
# 'unsafe-eval' is not laziness: TensorFlow.js and the Teachable Machine library
# both call eval() while they set themselves up (seedrandom does it on import),
# and without it the recogniser refuses to start. 'wasm-unsafe-eval' is for the
# WebAssembly backend. Everything else is locked to this origin.
LENS_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-eval' 'wasm-unsafe-eval'; "
    "style-src 'self'; "
    "img-src 'self' blob: data:; "
    "media-src 'self' blob:; "
    "connect-src 'self' blob: data: https://teachablemachine.withgoogle.com "
    "https://storage.googleapis.com https://www.gstatic.com; "
    "worker-src 'self' blob:; "
    "object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)

_lock = threading.Lock()
_token = ""
_hits: dict[str, deque[float]] = defaultdict(deque)


# --------------------------------------------------------------------- #
#  The key
# --------------------------------------------------------------------- #
def configure(token: str) -> None:
    """Remember the key for this run (called once, when the server starts)."""
    global _token
    _token = (token or "").strip()


def token() -> str:
    return _token


def key_matches(candidate: str | None) -> bool:
    """Constant-time comparison, so the key cannot be guessed by timing."""
    if not _token or not candidate:
        return False
    return hmac.compare_digest(str(candidate).strip(), _token)


# --------------------------------------------------------------------- #
#  Who is asking
# --------------------------------------------------------------------- #
def is_loopback(address: str | None) -> bool:
    return (address or "") in _LOOPBACK


def route_allowed(path: str) -> bool:
    return path in REMOTE_PATHS or path.startswith(REMOTE_PREFIXES)


def guard() -> Response | None:
    """The `before_request` hook. None means 'carry on to the route'."""
    if is_loopback(request.remote_addr):
        return None

    supplied = request.args.get(QUERY_KEY) or request.cookies.get(COOKIE_NAME)
    if supplied is None:
        supplied = request.headers.get(HEADER_NAME)

    if not key_matches(supplied):
        return _refuse()

    if request.args.get(QUERY_KEY):
        return _remember()

    if not route_allowed(request.path):
        return _local_only()
    return None


def _remember() -> Response:
    """Swap the key in the address for a cookie, so it stops being visible."""
    kept = [(name, value) for name, value in request.args.items(multi=True) if name != QUERY_KEY]
    target = request.path + (f"?{urlencode(kept)}" if kept else "")
    response = redirect(target, code=302)
    response.set_cookie(
        COOKIE_NAME,
        _token,
        max_age=COOKIE_DAYS * 24 * 60 * 60,
        httponly=True,          # the page's JavaScript cannot read it
        samesite="Lax",         # other websites cannot make the phone use it
        secure=request.is_secure,
        path="/",
    )
    response.headers["Cache-Control"] = "no-store"
    return response


def _page(title: str, body: str, status: int) -> Response:
    html = (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<title>{title}</title><style>"
        "body{margin:0;min-height:100dvh;display:grid;place-items:center;"
        "background:#0c1117;color:#e6eef7;font:16px/1.5 system-ui,sans-serif;padding:24px}"
        "main{max-width:34rem}a{color:#37d39b}h1{font-size:1.25rem;margin:0 0 10px}"
        "p{margin:0 0 10px;color:#c8d6e5}code{font-family:ui-monospace,monospace;"
        "background:#151e28;padding:2px 6px;border-radius:6px;color:#b9d8ff}"
        "</style></head><body><main>"
        f"<h1>{title}</h1>{body}"
        "</main></body></html>"
    )
    response = Response(html, status=status, mimetype="text/html; charset=utf-8")
    response.headers["Cache-Control"] = "no-store"
    return response


def _refuse() -> Response:
    return _page(
        "This app is locked",
        "<p>The phone lens opens only with the key printed by the app on the "
        "computer. Scan or type that full address - it looks like "
        "<code>/lens?k=...</code>.</p>"
        "<p>The key is kept in <code>.env</code> as <code>LENS_TOKEN</code>, so "
        "you can also read it there.</p>",
        401,
    )


def _local_only() -> Response:
    return _page(
        "That page stays on the computer",
        "<p>Phones on the Wi-Fi can use the <strong>phone lens</strong> and nothing "
        "else. Flying the drone, changing settings and reading stored photos work "
        "only on the computer running the app.</p>"
        "<p><a href=\"/lens\">Open the phone lens</a></p>",
        403,
    )


# --------------------------------------------------------------------- #
#  A small brake for the one endpoint that writes
# --------------------------------------------------------------------- #
def too_many(address: str | None, limit: int = 20, window_s: int = 60) -> bool:
    """True when this device has saved more than `limit` sightings a minute."""
    key = address or "?"
    now = time.monotonic()
    with _lock:
        recent = _hits[key]
        while recent and now - recent[0] > window_s:
            recent.popleft()
        if len(recent) >= limit:
            return True
        recent.append(now)
        return False


# --------------------------------------------------------------------- #
#  Headers
# --------------------------------------------------------------------- #
def security_headers(response: Response, path: str) -> Response:
    """Add the headers that stop a page being reused, framed or sniffed."""
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault(
        "Permissions-Policy", "camera=(self), geolocation=(self), microphone=()"
    )
    if path == "/lens" or path.startswith("/api/lens/"):
        response.headers.setdefault("Content-Security-Policy", LENS_CSP)
    if path.startswith("/api/") or path == "/lens":
        # Sightings, settings and the model link are not for shared caches.
        response.headers["Cache-Control"] = "no-store"
    return response


__all__ = [
    "COOKIE_NAME",
    "HEADER_NAME",
    "QUERY_KEY",
    "configure",
    "guard",
    "is_loopback",
    "key_matches",
    "route_allowed",
    "security_headers",
    "token",
    "too_many",
]
