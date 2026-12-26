"""
Signed "Add this song instead" links for the nightly Song of the Day email.

A link carries everything needed to describe one replacement, signed with a secret
that only the cron server and the web endpoint know, so nobody can make up a link
for another song or playlist. Standard library only: this file is also bundled into
the web endpoint (see replace_service/).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Any, Dict, Optional

LINK_LIFETIME_DAYS = 7
SIGNATURE_BYTES = 16


class InvalidToken(Exception):
    """The token is malformed, has a bad signature, or has expired."""


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _signature(payload: str, secret: str) -> bytes:
    digest = hmac.new(secret.encode("utf-8"), payload.encode("ascii"), hashlib.sha256)
    return digest.digest()[:SIGNATURE_BYTES]


def make_token(
    secret: str,
    profile: str,
    day: str,
    track_id: str,
    track_name: str,
    artist: str,
    already_on_playlist: bool = False,
    now: Optional[float] = None,
) -> str:
    """
    Build a signed token asking for `track_id` to replace the song auto-added on `day`.

    `day` (YYYY-MM-DD) identifies the playlist slot, not the song in it, so a later
    click on another song from the same email replaces the earlier replacement.
    """
    expires = int((time.time() if now is None else now) + LINK_LIFETIME_DAYS * 86400)
    data = {"p": profile, "d": day, "t": track_id,
            "n": track_name[:80], "a": artist[:60], "x": expires}
    if already_on_playlist:
        data["u"] = 1
    payload = _b64encode(
        json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    return payload + "." + _b64encode(_signature(payload, secret))


def read_token(token: str, secret: str, now: Optional[float] = None) -> Dict[str, Any]:
    """Verify a token and return its fields. Raises InvalidToken."""
    try:
        payload, signature = token.split(".")
        valid = hmac.compare_digest(_b64decode(signature), _signature(payload, secret))
        data = json.loads(_b64decode(payload).decode("utf-8")) if valid else None
    except (ValueError, UnicodeError):
        raise InvalidToken("malformed")
    if data is None:
        raise InvalidToken("bad signature")
    if data["x"] < (time.time() if now is None else now):
        raise InvalidToken("expired")
    return {
        "profile": data["p"],
        "date": data["d"],
        "track_id": data["t"],
        "track_name": data["n"],
        "artist": data["a"],
        "already_on_playlist": bool(data.get("u")),
    }
