#!/usr/bin/env python3
"""
Song of the Day - Automatic daily playlist curation.

Maintains a "Songs of the Day" playlist where the song count matches the day of year:
- After Jan 1 → 1 song
- After Jan 3 → 3 songs
- After Dec 31 → 365 songs

Manual additions count toward the target. Deleted songs get replaced automatically.
Sends a nightly email report (if configured).

Usage:
    song_of_the_day.py --poll              # Record listening history (run every 1-5 min)
    song_of_the_day.py --finalize          # Nightly: ensure correct song count
    song_of_the_day.py --status            # Show playlist status and targets
    song_of_the_day.py --dry-run           # Test finalize without adding
    song_of_the_day.py --process-replacements  # Carry out clicks from the nightly email

Polling:
    The --poll mode captures listening from two sources:
    1. Recently played history (official Spotify API)
    2. Currently playing track (catches Spotify Jams, etc.)
    
    For best coverage (especially with Jams), run every 1-5 minutes via cron:
        * * * * * /path/to/python /path/to/song_of_the_day.py --poll -q

Configuration:
    Edit ~/.spotify-tools/config.json to customize playlist name, timezone, etc.
    Key settings:
    - day_boundary_hour: When a new day starts (default 4am, for night owls)
    - year_start_date: First day of playlist year (inferred from playlist name)
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import random
import smtplib
import ssl
import sys
import traceback
from datetime import datetime, date, timedelta
from email.mime.image import MIMEImage
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import time

import pytz
import requests

from spotipy.exceptions import SpotifyException
from spotipy.oauth2 import SpotifyOauthError

from nightly_email import ADD_ICON_CID, build_nightly_email
from replace_links import make_token
from spotify_auth import (
    DEFAULT_BASE_DIR,
    get_spotify_client,
    get_state_dir,
    get_cache_path,
    get_current_user_display,
    set_profile,
    get_profile,
)


def _is_invalid_grant(exc: Exception) -> bool:
    """
    True if the exception is an expired or revoked Spotify refresh token.

    As of 2026-07-20, Spotify refresh tokens expire after six months. When a
    refresh token is expired or revoked, the token endpoint returns HTTP 400 with
    {"error": "invalid_grant"}, which spotipy raises as a SpotifyOauthError with
    .error == "invalid_grant".

    This is NOT transient. Per Spotify's guidance, do not retry — the stored token
    must be discarded and the user sent through the sign-in flow again.
    """
    if not isinstance(exc, SpotifyOauthError):
        return False
    if getattr(exc, "error", None) == "invalid_grant":
        return True
    # Fallback: older/other spotipy paths fold the code into the message string.
    return "invalid_grant" in str(exc)


def _is_transient(exc: Exception) -> bool:
    """Check if an exception looks transient (worth retrying)."""
    # An expired/revoked refresh token is permanent until re-auth — never retry.
    if _is_invalid_grant(exc):
        return False
    if isinstance(exc, (requests.exceptions.Timeout,
                        requests.exceptions.ConnectionError,
                        requests.exceptions.ReadTimeout,
                        SpotifyOauthError)):
        return True
    # SpotifyException with 5xx or 429 status
    if isinstance(exc, SpotifyException) and exc.http_status in (429, 500, 502, 503, 504):
        return True
    # Spurious 401 ("Access token missing") / 403 ("Insufficient client scope")
    # happen during Spotify API incidents even with a valid, fully-scoped token
    # (seen 2026-07-21, the day after refresh-token expiry enforcement began).
    # A real scope problem persists and still surfaces via the poll failure
    # streak email.
    if isinstance(exc, SpotifyException) and exc.http_status in (401, 403):
        return True
    return False


# Exception types caught for retry / graceful handling in cron modes
TRANSIENT_ERRORS = (
    requests.exceptions.Timeout,
    requests.exceptions.ConnectionError,
    requests.exceptions.ReadTimeout,
    SpotifyOauthError,
    SpotifyException,
)


def retry_on_timeout(func, retries: int = 3, delay: float = 2.0):
    """
    Retry a function on transient network errors (timeouts, connection errors,
    Spotify OAuth 503/unavailable during token refresh, server 5xx).
    
    Logs each retry attempt to retry-log.json, which helps date an incident.
    
    Returns the function result, or raises the last exception if all retries fail.
    """
    last_exception = None
    for attempt in range(retries):
        try:
            return func()
        except TRANSIENT_ERRORS as e:
            if not _is_transient(e):
                raise  # Non-transient SpotifyException (e.g. 404), don't retry
            last_exception = e
            try:
                record_retry(e, attempt, retries)
            except Exception:
                pass  # Don't let logging failure break retry logic
            if attempt < retries - 1:
                time.sleep(delay * (attempt + 1))  # Exponential backoff
                continue
            raise
    raise last_exception


# =============================================================================
# Configuration
# =============================================================================

DEFAULT_CONFIG = {
    "playlist_name": "Dave Songs of the Day 2026",
    "playlist_id": None,  # Populated on first run after lookup
    "timezone": "America/New_York",
    "cooldown_entries": 90,  # Songs can't repeat until 90 others added (0 = no cooldown)
    "min_duration_ms": 50_000,  # 50 seconds minimum
    "selection_mode": "strongly_weighted_random",  # "strongly_weighted_random", "weighted_random", or "most_played"
    # Prefer songs liked today: if True, songs added to Liked Songs today are
    # considered first before falling back to listening history
    "prefer_liked_songs": True,
    # Day boundary: hour at which new day starts (for night owls who stay up past midnight)
    # E.g., 4 means the script considers it "yesterday" until 4am
    "day_boundary_hour": 4,
    # "Add this song instead" icons in the nightly email. They only appear once the
    # web endpoint is set up (see replace_service/).
    "replace_links": True,
    # Year start date: first day of the playlist year (inferred from playlist name if not set)
    # Format: "YYYY-MM-DD" e.g. "2026-01-01"
    "year_start_date": None,
    # Email settings (optional - notifications disabled if not configured)
    "email_enabled": False,
    "email_to": None,  # Recipient address
    "email_from": None,  # Sender address
    "smtp_host": "smtp.gmail.com",
    "smtp_port": 587,
    "smtp_user": None,  # Often same as email_from
    "smtp_pass": None,  # App password for Gmail, or regular password
}


def get_config_path() -> Path:
    """Return path to config file."""
    return get_state_dir() / "config.json"


def load_config() -> Dict[str, Any]:
    """Load config from file, creating with defaults if missing."""
    config_path = get_config_path()
    
    if config_path.exists():
        with open(config_path, "r", encoding="utf-8") as f:
            config = json.load(f)
        # Merge with defaults for any missing keys
        for key, value in DEFAULT_CONFIG.items():
            if key not in config:
                config[key] = value
        return config
    else:
        # Create default config
        save_config(DEFAULT_CONFIG)
        return DEFAULT_CONFIG.copy()


def save_config(config: Dict[str, Any]) -> None:
    """Save config to file."""
    config_path = get_config_path()
    config_path.parent.mkdir(parents=True, exist_ok=True)
    with open(config_path, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=2)


# =============================================================================
# Target Song Count Calculation
# =============================================================================

import re


def get_year_start_date(config: Dict[str, Any]) -> date:
    """
    Get the date that corresponds to day 1 of the playlist.
    
    Priority:
    1. Explicit year_start_date in config
    2. Year parsed from playlist name (e.g., "Songs of the Day 2026" → Jan 1, 2026)
    3. Current year
    """
    # Check for explicit config
    if config.get("year_start_date"):
        return date.fromisoformat(config["year_start_date"])
    
    # Try to infer from playlist name (look for 4-digit year starting with 20)
    playlist_name = config.get("playlist_name", "")
    match = re.search(r'\b(20\d{2})\b', playlist_name)
    if match:
        year = int(match.group(1))
        return date(year, 1, 1)
    
    # Default to current year
    tz = pytz.timezone(config.get("timezone", "America/New_York"))
    return date(datetime.now(tz).year, 1, 1)


def get_rolled_over_config(config: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """
    Return the config for the new year's playlist, or None if no rollover is due.
    
    A rollover is due once the effective date is past the year in the playlist
    name, so a late-night run before day_boundary_hour on Jan 1 still belongs to
    the old year. Names without a year never roll over, nor do names whose year
    isn't the playlist year (year_start_date is set to some other year).
    """
    match = re.search(r'\b(20\d{2})\b', config.get("playlist_name") or "")
    if not match:
        return None
    
    name_year = int(match.group(1))
    current_year = get_effective_date(config).year
    if name_year >= current_year or get_year_start_date(config).year != name_year:
        return None
    
    name = config["playlist_name"]
    return dict(
        config,
        playlist_name=f"{name[:match.start()]}{current_year}{name[match.end():]}",
        playlist_id=None,
        year_start_date=None,
    )


def get_effective_date(config: Dict[str, Any]) -> date:
    """
    Get the "effective date" for playlist targeting.
    
    If running before day_boundary_hour (default 4am), considers it
    still "yesterday" for targeting purposes. This handles night owls
    who stay up past midnight.
    """
    return effective_date_of(datetime.now(pytz.UTC), config)


def effective_date_of(moment: datetime, config: Dict[str, Any]) -> date:
    """
    Get the day a timezone-aware moment belongs to, respecting day_boundary_hour.
    
    With the default 4am boundary, 3:59am on Jan 2 still belongs to Jan 1.
    """
    local = moment.astimezone(pytz.timezone(config["timezone"]))
    if local.hour < config.get("day_boundary_hour", 4):
        return local.date() - timedelta(days=1)
    return local.date()


def get_target_song_count(config: Dict[str, Any]) -> int:
    """
    Calculate target number of songs based on day of year.
    
    Returns the number of songs the playlist should have after the
    effective date. E.g., after Jan 3 → 3 songs.
    """
    effective_date = get_effective_date(config)
    year_start = get_year_start_date(config)
    
    # Calculate days since year start (1-indexed)
    # Jan 1 = day 1 → 1 song
    # Jan 2 = day 2 → 2 songs
    # etc.
    days_elapsed = (effective_date - year_start).days + 1
    
    return max(0, days_elapsed)


# =============================================================================
# Email Notifications
# =============================================================================

def send_email(
    config: Dict[str, Any],
    subject: str,
    body: str,
    html_body: Optional[str] = None,
    from_name: Optional[str] = None,
    inline_images: Optional[Dict[str, bytes]] = None,
) -> bool:
    """
    Send an email notification.
    
    Args:
        from_name: Display name for the sender (e.g., "Song of the Day")
        inline_images: PNG data by content ID, for <img src="cid:..."> in html_body
    
    Returns True on success, False on failure (logs error but doesn't raise).
    """
    if not config.get("email_enabled"):
        return False
    
    required = ["email_to", "email_from", "smtp_host", "smtp_user", "smtp_pass"]
    missing = [k for k in required if not config.get(k)]
    if missing:
        print(f"  Email not configured (missing: {', '.join(missing)})", file=sys.stderr)
        return False
    
    try:
        from email.utils import formataddr
        
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        
        # Set From with optional display name
        if from_name:
            msg["From"] = formataddr((from_name, config["email_from"]))
        else:
            msg["From"] = config["email_from"]
        
        msg["To"] = config["email_to"]
        
        # Plain text version
        msg.attach(MIMEText(body, "plain"))
        
        # HTML version (optional)
        if html_body:
            html_part = MIMEText(html_body, "html")
            if inline_images:
                related = MIMEMultipart("related")
                related.attach(html_part)
                for cid, data in inline_images.items():
                    image = MIMEImage(data, "png")
                    image.add_header("Content-ID", f"<{cid}>")
                    image.add_header("Content-Disposition", "inline", filename=f"{cid}.png")
                    related.attach(image)
                html_part = related
            msg.attach(html_part)
        
        # Connect and send
        context = ssl.create_default_context()
        with smtplib.SMTP(config["smtp_host"], config.get("smtp_port", 587)) as server:
            server.starttls(context=context)
            server.login(config["smtp_user"], config["smtp_pass"])
            server.sendmail(config["email_from"], config["email_to"], msg.as_string())
        
        return True
    
    except Exception as e:
        print(f"  Failed to send email: {e}", file=sys.stderr)
        return False


def send_failure_email(config: Dict[str, Any], error: str, context: str = "") -> None:
    """Send an email notification about a script failure."""
    tz = pytz.timezone(config.get("timezone", "America/New_York"))
    now = datetime.now(tz)
    
    subject = f"🚨 Song of the Day Failed — {now.strftime('%Y-%m-%d')}"
    
    body = f"""Song of the Day script failed at {now.strftime('%Y-%m-%d %H:%M %Z')}

Context: {context or 'Unknown'}

Error:
{error}

Please check the logs and fix the issue.
"""

    send_email(config, subject, body)


# Poll runs every minute from cron, so a Spotify-side outage would send an
# email per cycle. Instead, count consecutive failures and email once the
# streak reaches ~15 minutes, then remind every ~6 hours while it persists.
POLL_STREAK_EMAIL_AT = 15
POLL_STREAK_EMAIL_REPEAT = 360


def get_poll_streak_path() -> Path:
    """Return path to the consecutive poll-failure streak file."""
    return get_state_dir() / "poll-failure-streak.json"


def record_poll_failure(error: Exception) -> Dict[str, Any]:
    """Increment the consecutive poll-failure streak. Returns streak state."""
    path = get_poll_streak_path()
    streak: Dict[str, Any] = {}
    try:
        if path.exists():
            with open(path, "r", encoding="utf-8") as f:
                streak = json.load(f)
    except Exception:
        streak = {}
    streak["count"] = int(streak.get("count") or 0) + 1
    if not streak.get("first_failure"):
        streak["first_failure"] = datetime.now().astimezone().isoformat(timespec="seconds")
    streak["last_error"] = f"{type(error).__name__}: {error}"
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(streak, f, indent=2)
    except Exception:
        pass
    return streak


def clear_poll_failure_streak() -> None:
    """Remove the streak file after a successful poll."""
    try:
        path = get_poll_streak_path()
        if path.exists():
            path.unlink()
    except Exception:
        pass


def maybe_send_poll_streak_email(config: Dict[str, Any], streak: Dict[str, Any]) -> None:
    """Email about a persistent poll-failure streak at escalation thresholds."""
    count = streak.get("count", 0)
    past_threshold = count - POLL_STREAK_EMAIL_AT
    if past_threshold != 0 and not (past_threshold > 0 and past_threshold % POLL_STREAK_EMAIL_REPEAT == 0):
        return
    error = (
        f"{streak.get('last_error', 'unknown')}\n\n"
        f"Polling has failed {count} times in a row "
        f"(since {streak.get('first_failure', 'unknown')}).\n"
        "Spurious 401/403 or 429/5xx errors are usually a Spotify-side incident "
        "and resolve on their own; the script keeps retrying every minute and "
        "will email again if the outage persists."
    )
    send_failure_email(config, error, context=f"--poll ({count} consecutive failures)")


# =============================================================================
# Re-authorization (expired refresh token / invalid_grant)
# =============================================================================

def get_reauth_sentinel_path() -> Path:
    """Return path to the sentinel marking an outstanding re-authorization."""
    return get_state_dir() / "reauth-required.json"


def clear_reauth_sentinel() -> None:
    """Remove the re-auth sentinel, if present."""
    sentinel = get_reauth_sentinel_path()
    try:
        if sentinel.exists():
            sentinel.unlink()
    except Exception:
        pass


def reauth_pending() -> bool:
    """
    True if a re-authorization is outstanding and not yet resolved.

    The sentinel is written when a token refresh fails with invalid_grant. It is
    cleared automatically once a fresh token cache (newer than the sentinel) is in
    place — e.g. after running --reauth locally and copying .cache to the server.
    """
    sentinel = get_reauth_sentinel_path()
    if not sentinel.exists():
        return False
    cache_path = get_cache_path()
    try:
        if cache_path.exists() and cache_path.stat().st_mtime > sentinel.stat().st_mtime:
            # A newer token was supplied after the sentinel — re-auth resolved.
            clear_reauth_sentinel()
            return False
    except OSError:
        pass
    return True


def send_reauth_email(config: Dict[str, Any], message: str, context: str = "") -> None:
    """Send an email asking the user to sign in to Spotify again."""
    tz = pytz.timezone(config.get("timezone", "America/New_York"))
    now = datetime.now(tz)

    subject = f"🔑 Song of the Day — Spotify re-authorization required ({now.strftime('%Y-%m-%d')})"
    body = f"""Spotify re-authorization is required as of {now.strftime('%Y-%m-%d %H:%M %Z')}

Context: {context or 'Unknown'}

{message}
"""
    send_email(config, subject, body, from_name="Song of the Day")


def handle_invalid_grant(config: Dict[str, Any], context: str = "") -> None:
    """
    Handle an expired/revoked Spotify refresh token (invalid_grant).

    Spotify refresh tokens expire after six months (effective 2026-07-20), so this
    recurs roughly twice a year. Per Spotify's guidance we do NOT retry: the stored
    token is discarded and the user must sign in again. Emails at most once per
    outstanding re-auth (guarded by the sentinel) so the per-minute poll cron does
    not spam notifications.
    """
    cache_path = get_cache_path()

    # Discard the expired token so it is never reused or retried.
    try:
        if cache_path.exists():
            cache_path.unlink()
    except Exception:
        pass

    sentinel = get_reauth_sentinel_path()
    already_notified = sentinel.exists()
    try:
        sentinel.write_text(
            json.dumps({
                "detected_at": datetime.utcnow().isoformat() + "Z",
                "context": context,
            }),
            encoding="utf-8",
        )
    except Exception:
        pass

    message = (
        "Spotify reports that the saved login has expired (invalid_grant).\n\n"
        "As of 2026-07-20 Spotify refresh tokens expire after six months, so this "
        "will recur roughly twice a year.\n\n"
        "The expired token has been discarded. To restore service:\n"
        "  1. On a machine with a browser, run:  song_of_the_day.py --reauth\n"
        "  2. Copy the resulting .cache (e.g. ~/.spotify-tools/.cache, or the\n"
        "     profile's directory) to the server.\n\n"
        "Polling and nightly finalize are paused until a fresh token is in place."
    )
    print(f"\n⚠ Spotify re-authorization required.\n{message}", file=sys.stderr)

    if not already_notified:
        send_reauth_email(config, message, context=context)


def do_reauth(config: Dict[str, Any], verbose: bool = True) -> int:
    """
    Discard the saved token and run the Spotify sign-in flow again.

    Run this locally (it opens a browser). Afterwards, copy the refreshed .cache to
    any headless server that shares this profile.
    """
    cache_path = get_cache_path()
    try:
        if cache_path.exists():
            cache_path.unlink()
            if verbose:
                print(f"Discarded existing token: {cache_path}")
    except Exception as e:
        print(f"Could not remove {cache_path}: {e}", file=sys.stderr)

    # Run the OAuth flow (opens a browser locally) and force a token fetch.
    sp = get_spotify_client(open_browser=True)
    user = get_current_user_display(sp)
    clear_reauth_sentinel()

    print(f"✓ Re-authorized as: {user}")
    print(f"Token saved to: {cache_path}")
    print("If this is for a headless server, copy that .cache file there now.")
    return 0


RECENT_SONGS_SHOWN = 4


def send_nightly_email(
    config: Dict[str, Any],
    effective_date: date,
    target_count: int,
    songs_added: List[Dict[str, Any]],
    playlist_count_after: int,
    playlist_tracks: List[Dict[str, Any]],
    candidates: List[Dict[str, Any]],
    dry_run: bool = False,
    print_email: bool = False,
) -> None:
    """
    Send the nightly email after finalize runs.
    
    It shows the last four songs before tonight's, the song added tonight, the top
    candidates, and everything listened to that day. See nightly_email.py for the layout.
    
    Args:
        songs_added: Songs added by this run
        playlist_tracks: The playlist after this run (most recent last)
        candidates: Ranked candidates from select_song_with_candidates()
        print_email: If True, print subject + plain/HTML bodies to stdout (still sends if email_enabled)
    """
    tz = pytz.timezone(config["timezone"])
    day_number = (effective_date - get_year_start_date(config)).days + 1
    additions = load_additions_log()
    unreported = [a for a in additions if a.get("replacement_unreported")]
    failed = [a["failed_replacement"] for a in additions if a.get("failed_replacement")]
    
    sources = {}
    for a in additions:
        if a.get("source") in ("auto", "replaced"):
            sources[a["track_id"]] = a["source"]
    highlighted = {a["track_id"] for a in unreported}
    
    earlier = playlist_tracks[:len(playlist_tracks) - len(songs_added)]
    recent = [
        dict(t, source=sources.get(t["track_id"], "user"),
             highlight=t["track_id"] in highlighted)
        for t in earlier[-RECENT_SONGS_SHOWN:]
    ]
    
    # The icons replace the last song added tonight
    chosen_id = songs_added[-1]["track_id"] if songs_added else None
    
    listened: Dict[str, Dict[str, Any]] = {}
    for play in get_day_plays(effective_date, config):
        track = listened.get(play["track_id"])
        if track:
            track["plays"] += 1
            continue
        started = parse_played_at(play["played_at"]).astimezone(tz)
        listened[play["track_id"]] = dict(
            play, plays=1, chosen=play["track_id"] == chosen_id,
            time_text=started.strftime("%I:%M %p").lstrip("0"))
    
    error = None
    if playlist_count_after < target_count:
        error = (f"The playlist has {playlist_count_after} songs but should have "
                 f"{target_count} by Day {day_number}")
    
    cooldown = config.get("cooldown_entries", 90)
    report = {
        "profile_name": get_profile(),
        "playlist_name": config.get("playlist_name", "Song of the Day"),
        "date_text": effective_date.strftime("%A, %B %d, %Y"),
        "day_number": day_number,
        "dry_run": dry_run,
        "recent": recent,
        "added": songs_added,
        "candidates": [dict(c, chosen=c["track_id"] == chosen_id) for c in candidates],
        "listened": list(listened.values()),
        "replacements": unreported,
        "failed_replacements": failed,
        "cooldown": cooldown,
        "cooldown_violations": find_cooldown_violations_in_tail(
            playlist_tracks, cooldown, tail=RECENT_SONGS_SHOWN + len(songs_added)),
        "error": error,
    }
    
    link_for = lambda track: None
    if songs_added and not dry_run and config.get("replace_links", True):
        link_for = make_link_builder(
            effective_date, {t["track_id"] for t in playlist_tracks})
    subject, body, html_body = build_nightly_email(report, link_for)
    
    if print_email:
        print("\n" + "=" * 60, file=sys.stdout)
        print("NIGHTLY EMAIL (stdout; sending is separate — see email_enabled)", file=sys.stdout)
        print(f"Subject: {subject}", file=sys.stdout)
        print("=" * 60, file=sys.stdout)
        print(body, file=sys.stdout)
        print("-" * 60, file=sys.stdout)
        print("HTML body:", file=sys.stdout)
        print(html_body, file=sys.stdout)
        print("=" * 60 + "\n", file=sys.stdout)
    
    icon = (Path(__file__).parent / "assets" / "add-song.png").read_bytes()
    sent = send_email(config, subject, body, html_body, from_name="Song of the Day",
                      inline_images={ADD_ICON_CID: icon})
    if sent and not dry_run and (unreported or failed):
        for a in additions:
            a.pop("replacement_unreported", None)
            a.pop("failed_replacement", None)
        save_additions_log(additions)


# =============================================================================
# Additions Log (tracks user vs auto-added songs)
# =============================================================================

def get_additions_log_path() -> Path:
    """Return path to the additions log file."""
    return get_state_dir() / "additions.json"


def load_additions_log() -> List[Dict[str, Any]]:
    """Load the additions log, or empty list if not exists."""
    log_path = get_additions_log_path()
    if log_path.exists():
        with open(log_path, "r", encoding="utf-8") as f:
            return json.load(f)
    return []


def save_additions_log(log: List[Dict[str, Any]]) -> None:
    """Save the additions log."""
    log_path = get_additions_log_path()
    with open(log_path, "w", encoding="utf-8") as f:
        json.dump(log, f, indent=2)


def get_retry_log_path() -> Path:
    """Return path to the retry log file."""
    return get_state_dir() / "retry-log.json"


def load_retry_log() -> List[Dict[str, Any]]:
    """Load the retry log, or empty list if not exists."""
    log_path = get_retry_log_path()
    if log_path.exists():
        with open(log_path, "r", encoding="utf-8") as f:
            return json.load(f)
    return []


def save_retry_log(log: List[Dict[str, Any]]) -> None:
    """Save the retry log."""
    log_path = get_retry_log_path()
    with open(log_path, "w", encoding="utf-8") as f:
        json.dump(log, f, indent=2)


def record_retry(error: Exception, attempt: int, max_retries: int) -> None:
    """Record a retry event to the log."""
    log = load_retry_log()
    log.append({
        "timestamp": datetime.utcnow().isoformat() + "Z",
        "error_type": type(error).__name__,
        "error_message": str(error)[:200],  # Truncate long messages
        "attempt": attempt + 1,
        "max_retries": max_retries,
    })
    # Keep only last 30 days of entries (cap at ~5000 entries)
    if len(log) > 5000:
        log = log[-5000:]
    save_retry_log(log)


def record_addition(
    track_id: str,
    track_name: str,
    artist: str,
    source: str,  # "user" or "auto" ("replaced" once swapped from the email)
    date_added: date,
    playlist_id: Optional[str] = None,
) -> None:
    """Record a song addition to the log."""
    log = load_additions_log()
    
    # Avoid duplicates for the same date
    existing = next(
        (e for e in log if e["date"] == date_added.isoformat() and e["track_id"] == track_id),
        None
    )
    if existing:
        return  # Already recorded
    
    log.append({
        "date": date_added.isoformat(),
        "track_id": track_id,
        "track_name": track_name,
        "artist": artist,
        "source": source,
        "recorded_at": datetime.now(pytz.UTC).isoformat(),
        "playlist_id": playlist_id,
    })
    
    save_additions_log(log)


# =============================================================================
# Daily Listening Log
# =============================================================================

def get_daily_dir() -> Path:
    """Return path to daily logs directory."""
    daily_dir = get_state_dir() / "daily"
    daily_dir.mkdir(parents=True, exist_ok=True)
    return daily_dir


def get_daily_log_path(day: date) -> Path:
    """Return path to the daily log file for a given date."""
    return get_daily_dir() / f"{day.isoformat()}.json"


def load_daily_log(day: date) -> Dict[str, Any]:
    """Load the daily log for a given date, or create empty structure."""
    log_path = get_daily_log_path(day)
    
    if log_path.exists():
        with open(log_path, "r", encoding="utf-8") as f:
            return json.load(f)
    
    return {
        "date": day.isoformat(),
        "last_poll": None,
        "last_current_track_id": None,  # For currently-playing dedup
        "plays": [],
        "play_counts": {},
    }


def save_daily_log(day: date, log: Dict[str, Any]) -> None:
    """Save the daily log for a given date."""
    log_path = get_daily_log_path(day)
    with open(log_path, "w", encoding="utf-8") as f:
        json.dump(log, f, indent=2)


def merge_duplicate_plays(plays: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Collapse the two records that polling makes of one listen.
    
    A song is logged from current_playback when it starts and usually again from
    recently_played when it ends. Drops the second record, so play counts and times
    describe actual listens. `plays` must be in chronological order.
    """
    merged: List[Dict[str, Any]] = []
    open_starts: Dict[str, Tuple[datetime, int]] = {}  # track_id -> (start, index in merged)
    for play in plays:
        track_id = play["track_id"]
        played_at = parse_played_at(play["played_at"])
        if play.get("source") == "current_playback":
            open_starts[track_id] = (played_at, len(merged))
        elif track_id in open_starts:
            started, start_position = open_starts.pop(track_id)
            longest = timedelta(milliseconds=play.get("duration_ms", 0), minutes=5)
            # A paused song can end much later, but then nothing else played meanwhile
            if played_at - started <= longest or start_position == len(merged) - 1:
                continue
        merged.append(play)
    return merged


def get_day_plays(day: date, config: Dict[str, Any]) -> List[Dict[str, Any]]:
    """
    Get the plays that belong to a day in chronological order, one per listen.
    
    Log files are split at midnight but a day ends at day_boundary_hour, so this
    reads the following date's file too.
    """
    plays = [
        play
        for log_date in (day, day + timedelta(days=1))
        for play in load_daily_log(log_date).get("plays", [])
        if effective_date_of(parse_played_at(play["played_at"]), config) == day
    ]
    plays.sort(key=lambda play: parse_played_at(play["played_at"]))
    return merge_duplicate_plays(plays)


# =============================================================================
# Polling Logic
# =============================================================================

def parse_played_at(played_at_str: str) -> datetime:
    """Parse Spotify's played_at timestamp (ISO 8601 UTC)."""
    # Spotify returns: "2024-01-15T14:32:00.123Z" or "2024-01-15T14:32:00Z"
    # Handle both with and without milliseconds
    if "." in played_at_str:
        return datetime.strptime(played_at_str, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=pytz.UTC)
    else:
        return datetime.strptime(played_at_str, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=pytz.UTC)


def get_today(tz: pytz.BaseTzInfo) -> date:
    """Get today's date in the specified timezone."""
    return datetime.now(tz).date()


def has_recent_play(log: Dict[str, Any], track_id: str, within_seconds: int = 300) -> bool:
    """
    Check if we've recorded a play of this track within the last N seconds.
    Used to avoid double-counting from both recently-played and currently-playing.
    """
    if not log["plays"]:
        return False
    
    now_utc = datetime.now(pytz.UTC)
    for play in reversed(log["plays"]):  # Check most recent first
        try:
            play_time = parse_played_at(play["played_at"])
            age_seconds = (now_utc - play_time).total_seconds()
            if age_seconds > within_seconds:
                break  # Plays are roughly chronological, no need to check older
            if play["track_id"] == track_id:
                return True
        except (ValueError, KeyError):
            continue
    return False


def poll_currently_playing(sp, config: Dict[str, Any], log: Dict[str, Any], verbose: bool = True) -> int:
    """
    Check what's currently playing and record it if it's a new track.
    
    This captures plays that don't show up in recently-played (e.g., Spotify Jams).
    
    Returns number of new plays added.
    """
    tz = pytz.timezone(config["timezone"])
    now = datetime.now(tz)
    now_utc = datetime.now(pytz.UTC)
    
    try:
        current = retry_on_timeout(lambda: sp.current_playback())
    except Exception as e:
        if verbose:
            print(f"  Warning: Could not fetch current playback: {e}")
        return 0
    
    # Nothing playing or paused
    if not current or not current.get("is_playing"):
        # Clear last track so we record it again if it resumes
        if log.get("last_current_track_id"):
            log["last_current_track_id"] = None
            if verbose:
                print(f"  Currently: Nothing playing")
        return 0
    
    # Get track info
    item = current.get("item")
    if not item:
        return 0
    
    # Skip podcasts/episodes
    if item.get("type") == "episode":
        if verbose:
            print(f"  Currently: Podcast (skipped)")
        return 0
    
    track_id = item.get("id")
    if not track_id:
        return 0  # Local file
    
    track_name = item.get("name", "Unknown")
    artist = ", ".join(a.get("name", "?") for a in item.get("artists", []))
    
    # Check if this is the same track as last poll
    last_track_id = log.get("last_current_track_id")
    if track_id == last_track_id:
        if verbose:
            print(f"  Currently: {track_name} — {artist} (still playing)")
        return 0
    
    # New track! But check if we already have a recent play of it
    # (to avoid double-counting from recently-played endpoint)
    if has_recent_play(log, track_id, within_seconds=300):
        if verbose:
            print(f"  Currently: {track_name} — {artist} (already recorded)")
        log["last_current_track_id"] = track_id
        return 0
    
    # Record the play
    played_at_str = now_utc.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    
    play_record = {
        "track_id": track_id,
        "track_name": track_name,
        "artist": artist,
        "played_at": played_at_str,
        "duration_ms": item.get("duration_ms", 0),
        "type": item.get("type", "track"),
        "context_type": current.get("context", {}).get("type") if current.get("context") else None,
        "source": "current_playback",  # Mark source for debugging
    }
    
    log["plays"].append(play_record)
    log["last_current_track_id"] = track_id
    
    if verbose:
        print(f"  Currently: {track_name} — {artist} (NEW - recorded)")
    
    return 1


def poll_listening_history(sp, config: Dict[str, Any], verbose: bool = True) -> Dict[str, Any]:
    """
    Fetch recently played tracks AND currently playing, merge into today's log.
    
    Returns the updated daily log.
    """
    tz = pytz.timezone(config["timezone"])
    today = get_today(tz)
    now = datetime.now(tz)
    
    if verbose:
        print(f"Polling listening history for {today} ({config['timezone']})")
    
    # Load existing log
    log = load_daily_log(today)
    
    # Ensure last_current_track_id exists (for older log files)
    if "last_current_track_id" not in log:
        log["last_current_track_id"] = None
    
    existing_played_at = {p["played_at"] for p in log["plays"]}
    
    # === Part 1: Recently played (official history) ===
    # Use retry logic for transient network errors
    results = retry_on_timeout(lambda: sp.current_user_recently_played(limit=50))
    items = results.get("items", [])
    
    if verbose:
        print(f"  Recently played: Fetched {len(items)} tracks from Spotify")
    
    new_from_history = 0
    for item in items:
        played_at_str = item.get("played_at")
        if not played_at_str:
            continue
        
        # Parse and check if this play is from today
        played_at_utc = parse_played_at(played_at_str)
        played_at_local = played_at_utc.astimezone(tz)
        
        if played_at_local.date() != today:
            continue  # Not today's play
        
        if played_at_str in existing_played_at:
            continue  # Already recorded
        
        # Extract track info
        track = item.get("track", {})
        if not track:
            continue
        
        track_id = track.get("id")
        if not track_id:
            continue  # Skip local files
        
        # Build play record
        play_record = {
            "track_id": track_id,
            "track_name": track.get("name", "Unknown"),
            "artist": ", ".join(a.get("name", "?") for a in track.get("artists", [])),
            "played_at": played_at_str,
            "duration_ms": track.get("duration_ms", 0),
            "type": track.get("type", "track"),
            "context_type": item.get("context", {}).get("type") if item.get("context") else None,
            "source": "recently_played",
        }
        
        log["plays"].append(play_record)
        existing_played_at.add(played_at_str)
        new_from_history += 1
    
    if verbose:
        print(f"  Recently played: Added {new_from_history} new plays")
    
    # === Part 2: Currently playing (catches Jams, etc.) ===
    new_from_current = poll_currently_playing(sp, config, log, verbose=verbose)
    
    # === Finalize ===
    # Recompute play counts from all plays
    play_counts: Dict[str, int] = {}
    for play in log["plays"]:
        tid = play["track_id"]
        play_counts[tid] = play_counts.get(tid, 0) + 1
    log["play_counts"] = play_counts
    
    # Update last poll time
    log["last_poll"] = now.isoformat()
    
    # Save
    save_daily_log(today, log)
    
    total_new = new_from_history + new_from_current
    if verbose:
        print(f"  Total: {total_new} new plays (total: {len(log['plays'])} plays today)")
        if play_counts:
            top_tracks = sorted(play_counts.items(), key=lambda x: x[1], reverse=True)[:5]
            print(f"  Top tracks by play count:")
            for tid, count in top_tracks:
                # Find track name
                name = next((p["track_name"] for p in log["plays"] if p["track_id"] == tid), tid)
                artist = next((p["artist"] for p in log["plays"] if p["track_id"] == tid), "")
                print(f"    {count}x - {name} — {artist}")
    
    return log


# =============================================================================
# Playlist Operations
# =============================================================================

def get_snapshot_path() -> Path:
    """Return path to playlist snapshot file."""
    return get_state_dir() / "playlist-snapshot.json"


def find_playlist_by_name(sp, name: str, exact: bool = False) -> Optional[Dict[str, Any]]:
    """
    Find a playlist by name in the current user's playlists.
    
    Returns the playlist object if found, None otherwise.
    Prefers exact case-insensitive match; falls back to partial match unless
    exact is True.
    """
    name_lower = name.lower().strip()
    candidate = None
    
    results = retry_on_timeout(lambda: sp.current_user_playlists(limit=50))
    while results:
        for pl in results.get("items", []):
            pl_name = pl.get("name", "").lower().strip()
            if pl_name == name_lower:
                return pl  # Exact match
            if not exact and candidate is None and name_lower in pl_name:
                candidate = pl  # Partial match fallback
        
        if results.get("next"):
            results = retry_on_timeout(lambda: sp.next(results))
        else:
            break
    
    return candidate


def get_playlist_id(
    sp,
    config: Dict[str, Any],
    create_if_missing: bool = True,
    exact: bool = False,
) -> Optional[str]:
    """
    Get the playlist ID, looking it up by name if not cached.
    
    Caches the ID in config.json for future runs.
    If create_if_missing is True and playlist doesn't exist, creates it.
    Returns None if playlist not found and create_if_missing is False.
    """
    # Use cached ID if available
    if config.get("playlist_id"):
        return config["playlist_id"]
    
    # Look up by name
    playlist_name = config.get("playlist_name", "")
    if not playlist_name:
        return None
    
    playlist = find_playlist_by_name(sp, playlist_name, exact=exact)
    
    # Create playlist if it doesn't exist
    if not playlist and create_if_missing:
        print(f"📝 Playlist '{playlist_name}' not found, creating it...")
        # Spotify replaced POST /users/{id}/playlists with POST /me/playlists in
        # February 2026. Older spotipy releases have no method for the new
        # endpoint, so post to it directly.
        new_playlist = retry_on_timeout(lambda: sp._post("me/playlists", payload={
            "name": playlist_name,
            "public": False,
            "description": "Daily song picks - auto-managed by song_of_the_day.py",
        }))
        playlist = new_playlist
        print(f"✅ Created playlist: {playlist_name}")
    
    if not playlist:
        return None
    
    # Cache the ID
    config["playlist_id"] = playlist["id"]
    save_config(config)
    
    return playlist["id"]


def roll_over_playlist_year(sp, config: Dict[str, Any]) -> None:
    """
    Switch to the new year's playlist if one is due, updating config in place.
    
    Config is only changed once the new playlist has been found or created, so a
    failed attempt is retried on the next run.
    """
    new_config = get_rolled_over_config(config)
    if new_config is None:
        return
    
    print(f"📅 New year: switching from '{config['playlist_name']}' "
          f"to '{new_config['playlist_name']}'")
    # Match the name exactly: a partial match could pick up another profile's
    # new playlist (e.g. "Songs of the Day 2027 - Auto").
    get_playlist_id(sp, new_config, exact=True)
    config.update(new_config)


def fetch_playlist_tracks(sp, playlist_id: str) -> List[Dict[str, Any]]:
    """
    Fetch all tracks from a playlist (handles pagination).
    
    Returns list of track info dicts with: track_id, track_name, artist, added_at, position
    """
    tracks = []
    position = 0
    
    results = retry_on_timeout(lambda: sp.playlist_items(
        playlist_id,
        additional_types=("track",),
        fields="items(added_at,track(id,name,artists(name),duration_ms,type)),next",
        limit=100,
    ))
    
    while results:
        for item in results.get("items", []):
            track = item.get("track")
            if not track or not track.get("id"):
                position += 1
                continue  # Skip local files or unavailable tracks
            
            tracks.append({
                "track_id": track["id"],
                "track_name": track.get("name", "Unknown"),
                "artist": ", ".join(a.get("name", "?") for a in track.get("artists", [])),
                "added_at": item.get("added_at", ""),
                "duration_ms": track.get("duration_ms", 0),
                "position": position,
            })
            position += 1
        
        if results.get("next"):
            results = retry_on_timeout(lambda: sp.next(results))
        else:
            break
    
    return tracks


def load_playlist_snapshot() -> Optional[Dict[str, Any]]:
    """Load the playlist snapshot from disk, or None if not exists."""
    snapshot_path = get_snapshot_path()
    if snapshot_path.exists():
        with open(snapshot_path, "r", encoding="utf-8") as f:
            return json.load(f)
    return None


def save_playlist_snapshot(snapshot: Dict[str, Any]) -> None:
    """Save the playlist snapshot to disk."""
    snapshot_path = get_snapshot_path()
    with open(snapshot_path, "w", encoding="utf-8") as f:
        json.dump(snapshot, f, indent=2)


def take_playlist_snapshot(sp, config: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """
    Fetch current playlist state and save as snapshot.
    
    Returns the snapshot dict, or None if playlist not found.
    """
    playlist_id = get_playlist_id(sp, config)
    if not playlist_id:
        return None
    
    tz = pytz.timezone(config["timezone"])
    now = datetime.now(tz)
    
    tracks = fetch_playlist_tracks(sp, playlist_id)
    
    snapshot = {
        "playlist_id": playlist_id,
        "playlist_name": config.get("playlist_name", ""),
        "last_checked": now.isoformat(),
        "track_count": len(tracks),
        "tracks": tracks,
    }
    
    save_playlist_snapshot(snapshot)
    return snapshot


def detect_daily_addition(
    sp, 
    config: Dict[str, Any], 
    verbose: bool = True
) -> Dict[str, Any]:
    """
    Detect if a song was added to the playlist today.
    
    Checks both:
    1. Tracks added since the last snapshot (new tracks)
    2. Any tracks in the playlist with today's added_at date
    
    Returns dict with:
        - added_today: bool - whether a new song was added today
        - todays_tracks: list - all tracks added today
        - needs_song: bool - whether we need to auto-add a song
        - current_snapshot: dict - the current playlist state
    """
    tz = pytz.timezone(config["timezone"])
    today = get_today(tz)
    
    # Take fresh snapshot
    new_snapshot = take_playlist_snapshot(sp, config)
    if not new_snapshot:
        return {
            "added_today": False,
            "todays_tracks": [],
            "needs_song": True,
            "error": "Playlist not found",
            "current_snapshot": None,
        }
    
    # Check ALL tracks for today's date (not just new ones since last snapshot)
    todays_tracks = []
    for track in new_snapshot["tracks"]:
        added_at = track.get("added_at", "")
        if added_at:
            try:
                # Parse added_at (ISO 8601)
                added_dt = datetime.fromisoformat(added_at.replace("Z", "+00:00"))
                added_local = added_dt.astimezone(tz)
                if added_local.date() == today:
                    todays_tracks.append(track)
                    if verbose:
                        print(f"  Found song added today: {track['track_name']} — {track['artist']}")
            except (ValueError, TypeError):
                pass
    
    added_today = len(todays_tracks) > 0
    needs_song = not added_today
    
    if verbose:
        old_snapshot = load_playlist_snapshot()
        if old_snapshot:
            old_count = old_snapshot.get("track_count", 0)
            new_count = new_snapshot["track_count"]
            if new_count > old_count:
                print(f"  Playlist grew: {old_count} → {new_count} tracks")
            elif new_count < old_count:
                print(f"  Playlist shrunk: {old_count} → {new_count} tracks")
    
    return {
        "added_today": added_today,
        "todays_tracks": todays_tracks,
        "needs_song": needs_song,
        "current_snapshot": new_snapshot,
    }


# =============================================================================
# Song Selection Algorithm
# =============================================================================

def get_cooldown_track_ids(snapshot: Dict[str, Any], cooldown: int) -> set:
    """
    Get track IDs that are in the cooldown period (last N entries).
    
    These tracks are not eligible for selection.
    """
    tracks = snapshot.get("tracks", [])
    # Get last N tracks by position
    cooldown_tracks = tracks[-cooldown:] if len(tracks) >= cooldown else tracks
    return {t["track_id"] for t in cooldown_tracks}


def find_cooldown_violations_in_tail(
    tracks: List[Dict[str, Any]],
    cooldown: int,
    tail: int = 5,
) -> List[Dict[str, Any]]:
    """
    Find tracks whose newest occurrence breaks the same rule as auto-selection:
    the same track_id must not appear in the last `cooldown` entries before that slot.

    tracks: oldest first, newest last (playlist snapshot order).
    Only reports violations whose newer occurrence lies in the last `tail` positions
    (the same region as the nightly email "Recent songs" list).
    """
    if cooldown <= 0 or len(tracks) < 2 or tail <= 0:
        return []

    first_new_index = max(0, len(tracks) - tail)
    out: List[Dict[str, Any]] = []
    for i in range(max(1, first_new_index), len(tracks)):
        tid = tracks[i]["track_id"]
        window_start = max(0, i - cooldown)
        prev_j: Optional[int] = None
        for j in range(i - 1, window_start - 1, -1):
            if tracks[j]["track_id"] == tid:
                prev_j = j
                break
        if prev_j is not None:
            between = i - prev_j - 1
            out.append(
                {
                    "track_name": tracks[i]["track_name"],
                    "artist": tracks[i]["artist"],
                    "track_id": tid,
                    "prior_index": prev_j,
                    "new_index": i,
                    "entries_between": between,
                }
            )
    return out


def is_eligible(
    track: Dict[str, Any], 
    cooldown_ids: set, 
    min_duration_ms: int
) -> Tuple[bool, str]:
    """
    Check if a track is eligible for selection.
    
    Returns (is_eligible, reason) tuple.
    """
    track_id = track["track_id"]
    
    # Rule 1: Not in cooldown period
    if track_id in cooldown_ids:
        return False, "in cooldown (recently added to playlist)"
    
    # Rule 2: Not a podcast episode
    if track.get("type") == "episode":
        return False, "podcast episode"
    
    # Rule 3: Meets minimum duration
    duration = track.get("duration_ms", 0)
    if duration < min_duration_ms:
        return False, f"too short ({duration // 1000}s < {min_duration_ms // 1000}s)"
    
    return True, "eligible"


def get_candidates_from_days(
    days: List[date], 
    config: Dict[str, Any],
    cooldown_ids: set, 
    min_duration_ms: int,
    verbose: bool = True
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """
    Build candidate pool from listening history over multiple days.
    
    Returns (candidates, play_counts) where:
    - candidates: list of unique eligible tracks
    - play_counts: dict of track_id -> total play count across all days
    """
    seen_tracks: Dict[str, Dict[str, Any]] = {}  # track_id -> track info
    total_play_counts: Dict[str, int] = {}
    
    for day in days:
        for play in get_day_plays(day, config):
            track_id = play["track_id"]
            
            # Accumulate play counts
            total_play_counts[track_id] = total_play_counts.get(track_id, 0) + 1
            
            # Store track info (use most recent play's info)
            if track_id not in seen_tracks:
                seen_tracks[track_id] = play
    
    # Filter to eligible tracks
    candidates = []
    for track_id, track in seen_tracks.items():
        eligible, reason = is_eligible(track, cooldown_ids, min_duration_ms)
        if eligible:
            candidates.append(track)
        elif verbose:
            print(f"    Skipping {track['track_name']}: {reason}")
    
    # Only include play counts for eligible candidates
    eligible_counts = {
        tid: count 
        for tid, count in total_play_counts.items() 
        if tid in {c["track_id"] for c in candidates}
    }
    
    return candidates, eligible_counts


def rank_candidates(
    candidates: List[Dict[str, Any]], 
    play_counts: Dict[str, int],
    selection_mode: str = "weighted_random",
    top_n: int = 5
) -> List[Dict[str, Any]]:
    """
    Return the top candidates, best first, each with "plays" and "probability".
    
    Candidates are ranked by play count, then by most recent play. How likely each
    is to be selected depends on the mode:
        - "weighted_random": in proportion to its play count
        - "strongly_weighted_random": in proportion to the square of its play count,
          heavily favoring songs with more plays
        - "most_played": the top one is always selected
    """
    ranked = sorted(
        candidates,
        key=lambda t: (play_counts.get(t["track_id"], 1), t.get("played_at", "")),
        reverse=True,
    )[:top_n]
    
    weights = [play_counts.get(t["track_id"], 1) for t in ranked]
    if selection_mode == "most_played":
        weights = [1 if i == 0 else 0 for i in range(len(ranked))]
    elif selection_mode == "strongly_weighted_random":
        weights = [w ** 2 for w in weights]
    
    return [
        dict(t, plays=play_counts.get(t["track_id"], 0), probability=w / sum(weights))
        for t, w in zip(ranked, weights)
    ]


def pick_ranked(ranked: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Select one of the tracks returned by rank_candidates()."""
    return random.choices(ranked, weights=[t["probability"] for t in ranked], k=1)[0]


def fetch_todays_liked_songs(
    sp, 
    config: Dict[str, Any],
    verbose: bool = True
) -> List[Dict[str, Any]]:
    """
    Fetch songs that were added to Liked Songs today.
    
    Returns tracks liked on the effective date (respects day_boundary_hour).
    Since Liked Songs are sorted newest first, we can stop once we hit
    songs from previous days.
    """
    effective_date = get_effective_date(config)
    
    tracks = []
    results = retry_on_timeout(lambda: sp.current_user_saved_tracks(limit=50))
    
    while results:
        found_older = False
        for item in results.get("items", []):
            added_at = item.get("added_at", "")
            if not added_at:
                continue
            
            # Parse the added_at timestamp
            try:
                added_dt = datetime.fromisoformat(added_at.replace("Z", "+00:00"))
                added_date = effective_date_of(added_dt, config)
            except (ValueError, TypeError):
                continue
            
            # Check if this was liked today (on the effective date)
            if added_date < effective_date:
                # Songs are sorted newest first, so we can stop here
                found_older = True
                break
            
            if added_date == effective_date:
                track = item.get("track")
                if not track or not track.get("id"):
                    continue
                
                tracks.append({
                    "track_id": track["id"],
                    "track_name": track.get("name", "Unknown"),
                    "artist": ", ".join(a.get("name", "?") for a in track.get("artists", [])),
                    "duration_ms": track.get("duration_ms", 0),
                    "type": track.get("type", "track"),
                    "added_at": added_at,
                    "played_at": added_at,  # For compatibility with play_counts lookup
                })
        
        if found_older:
            break
        
        if results.get("next"):
            results = retry_on_timeout(lambda: sp.next(results))
        else:
            break
    
    if verbose and tracks:
        print(f"  Found {len(tracks)} song(s) liked today")
    
    return tracks


def fetch_liked_songs_sample(sp, limit: int = 200) -> List[Dict[str, Any]]:
    """
    Fetch a sample of the user's Liked Songs for fallback selection.
    """
    tracks = []
    results = retry_on_timeout(lambda: sp.current_user_saved_tracks(limit=50))
    
    while results and len(tracks) < limit:
        for item in results.get("items", []):
            track = item.get("track")
            if not track or not track.get("id"):
                continue
            
            tracks.append({
                "track_id": track["id"],
                "track_name": track.get("name", "Unknown"),
                "artist": ", ".join(a.get("name", "?") for a in track.get("artists", [])),
                "duration_ms": track.get("duration_ms", 0),
                "type": track.get("type", "track"),
                "played_at": item.get("added_at", ""),  # Use liked date as proxy
            })
        
        if results.get("next") and len(tracks) < limit:
            results = retry_on_timeout(lambda: sp.next(results))
        else:
            break
    
    return tracks


def select_song_with_candidates(
    sp,
    config: Dict[str, Any],
    snapshot: Dict[str, Any],
    verbose: bool = True,
    extra_exclude_ids: Optional[set] = None,
) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Select a song to add to the playlist, returning both the selection and candidates.
    
    Uses fallback cascade:
    0. Songs liked today (if prefer_liked_songs is enabled)
    1. Today's listening history
    2. Last 2 days
    3. Last 3 days
    4. Last week
    5. Liked Songs (random sample)
    
    Args:
        extra_exclude_ids: Additional track IDs to exclude (e.g., tracks already
                          added in this run when adding multiple songs)
    
    Returns:
        Tuple of (selected_track, candidates). Candidates are the top five, best
        first, as returned by rank_candidates(). Songs that would only have been
        considered if the others weren't there have a probability of None.
    """
    today = get_effective_date(config)
    
    cooldown = config.get("cooldown_entries", 90)
    min_duration = config.get("min_duration_ms", 50_000)
    selection_mode = config.get("selection_mode", "weighted_random")
    prefer_liked = config.get("prefer_liked_songs", True)
    
    cooldown_ids = get_cooldown_track_ids(snapshot, cooldown)
    
    # Add extra exclusions if provided
    if extra_exclude_ids:
        cooldown_ids = cooldown_ids | extra_exclude_ids
    
    if verbose:
        if cooldown > 0:
            print(f"  Cooldown: {len(cooldown_ids)} tracks in last {cooldown} entries")
        else:
            print(f"  Cooldown: disabled (repeats allowed)")
        print(f"  Selection mode: {selection_mode}")
        print(f"  Prefer liked songs: {prefer_liked}")
    
    # === Priority 0: Songs liked today ===
    if prefer_liked:
        if verbose:
            print(f"\n  Trying songs liked today...")
        
        todays_liked = fetch_todays_liked_songs(sp, config, verbose=False)
        liked_today_candidates: List[Dict[str, Any]] = []
        
        # Filter to eligible tracks
        for track in todays_liked:
            eligible, reason = is_eligible(track, cooldown_ids, min_duration)
            if eligible:
                liked_today_candidates.append(track)
        
        if verbose:
            print(f"    Found {len(todays_liked)} liked today, {len(liked_today_candidates)} eligible")
        
        if liked_today_candidates:
            # Weight by plays today, with the rest of today's listening as backups
            listened, play_counts = get_candidates_from_days(
                [today], config, set(), 0, verbose=False)
            ranked = [dict(t, liked=True) for t in rank_candidates(
                liked_today_candidates, play_counts, selection_mode)]
            selected = pick_ranked(ranked)
            if verbose:
                count = selected["plays"]
                plays_str = f"({count} plays)" if count > 0 else "(not played today)"
                print(f"    Selected: {selected['track_name']} — {selected['artist']} {plays_str}")
            
            liked_ids = {t["track_id"] for t in liked_today_candidates}
            backups = [t for t in listened if t["track_id"] not in liked_ids
                       and is_eligible(t, cooldown_ids, min_duration)[0]]
            ranked += [dict(t, probability=None)
                       for t in rank_candidates(backups, play_counts, selection_mode)]
            return selected, ranked[:5]
    
    # === Fallback cascade: Listening history ===
    fallback_levels = [
        ("today's listening", 1),
        ("last 2 days", 2),
        ("last 3 days", 3),
        ("last week", 7),
    ]
    
    for level_name, day_count in fallback_levels:
        if verbose:
            print(f"\n  Trying {level_name}...")
        
        candidates, play_counts = get_candidates_from_days(
            [today - timedelta(days=i) for i in range(day_count)],
            config, cooldown_ids, min_duration, verbose=False
        )
        
        if verbose:
            print(f"    Found {len(candidates)} eligible candidates")
        
        if candidates:
            ranked = rank_candidates(candidates, play_counts, selection_mode)
            selected = pick_ranked(ranked)
            if verbose:
                print(f"    Selected: {selected['track_name']} — {selected['artist']} "
                      f"({selected['plays']} plays)")
            return selected, ranked
    
    # === Final fallback: Random from Liked Songs ===
    if verbose:
        print(f"\n  Trying Liked Songs fallback...")
    
    liked_songs = fetch_liked_songs_sample(sp, limit=200)
    candidates = []
    for track in liked_songs:
        eligible, _ = is_eligible(track, cooldown_ids, min_duration)
        if eligible:
            candidates.append(track)
    
    if verbose:
        print(f"    Found {len(candidates)} eligible from Liked Songs")
    
    if candidates:
        # Random selection from liked songs (no play count weighting)
        selected = random.choice(candidates)
        if verbose:
            print(f"    Selected: {selected['track_name']} — {selected['artist']}")
        shown = [selected] + [c for c in candidates if c is not selected][:4]
        return selected, [dict(c, plays=0, probability=1 / len(candidates)) for c in shown]
    
    if verbose:
        print(f"  ❌ No eligible songs found anywhere!")
    
    return None, []


# =============================================================================
# Finalize (Add Song to Playlist)
# =============================================================================

def add_track_to_playlist(sp, playlist_id: str, track_id: str) -> bool:
    """
    Add a track to the end of the playlist.
    
    Returns True on success, False on failure.
    """
    try:
        track_uri = f"spotify:track:{track_id}"
        retry_on_timeout(lambda: sp.playlist_add_items(playlist_id, [track_uri]))
        return True
    except Exception as e:
        print(f"  ❌ Failed to add track: {e}", file=sys.stderr)
        return False


def finalize_day(
    sp,
    config: Dict[str, Any],
    dry_run: bool = False,
    verbose: bool = True,
    print_email: bool = False,
) -> int:
    """
    Finalize the day: ensure playlist has correct number of songs for day of year.
    
    Logic:
    - Calculate target count (day of year = song count)
    - If playlist count < target, add songs until we reach target
    - If playlist count >= target, do nothing
    
    This approach means:
    - Manual additions count toward the target
    - Deleted songs get replaced
    - If you're behind (e.g., script didn't run), it catches up
    
    Returns exit code: 0 for success, 1 for error.
    """
    if dry_run:
        new_config = get_rolled_over_config(config)
        if new_config is not None:
            print(f"(DRY RUN) Would switch from '{config['playlist_name']}' to "
                  f"'{new_config['playlist_name']}' and add songs until it has "
                  f"{get_target_song_count(new_config)}")
            return 0
    else:
        roll_over_playlist_year(sp, config)
    
    tz = pytz.timezone(config["timezone"])
    now = datetime.now(tz)
    effective_date = get_effective_date(config)
    target_count = get_target_song_count(config)
    year_start = get_year_start_date(config)
    day_number = (effective_date - year_start).days + 1
    
    if verbose:
        print(f"Finalizing for {effective_date} (Day {day_number}) at {now.strftime('%H:%M')} {config['timezone']}")
        if dry_run:
            print("  (DRY RUN - no changes will be made)\n")
        else:
            print()
    
    # Get playlist
    playlist_id = get_playlist_id(sp, config)
    if not playlist_id:
        print(f"❌ Playlist '{config['playlist_name']}' not found!", file=sys.stderr)
        return 1
    
    if verbose:
        print(f"Playlist: {config['playlist_name']}")
        print(f"Playlist ID: {playlist_id}")
    
    # Get current playlist state
    snapshot = take_playlist_snapshot(sp, config)
    if not snapshot:
        print(f"❌ Could not fetch playlist!", file=sys.stderr)
        return 1
    
    # Record any user-added songs (tracks added today that aren't in additions log)
    existing_additions = load_additions_log()
    existing_today_ids = {
        e["track_id"] for e in existing_additions 
        if e.get("date") == effective_date.isoformat() or e.get("source") == "replaced"
    }
    
    for track in snapshot.get("tracks", []):
        added_at = track.get("added_at", "")
        if added_at:
            try:
                added_dt = datetime.fromisoformat(added_at.replace("Z", "+00:00"))
                if (effective_date_of(added_dt, config) == effective_date
                        and track["track_id"] not in existing_today_ids):
                    # This track was added today but not recorded - it's a user addition
                    record_addition(
                        track_id=track["track_id"],
                        track_name=track["track_name"],
                        artist=track["artist"],
                        source="user",
                        date_added=effective_date,
                    )
                    if verbose:
                        print(f"  📝 Recorded user addition: {track['track_name']} — {track['artist']}")
            except (ValueError, TypeError):
                pass
    
    playlist_count_before = snapshot["track_count"]
    songs_needed = target_count - playlist_count_before
    
    if verbose:
        print(f"\nPlaylist count: {playlist_count_before}")
        print(f"Target count (Day {day_number}): {target_count}")
        print(f"Songs needed: {max(0, songs_needed)}")
    
    # Track what we add and candidates considered
    songs_added: List[Dict[str, Any]] = []
    candidates: List[Dict[str, Any]] = []
    extra_exclude_ids: set = set()
    
    if songs_needed <= 0:
        if verbose:
            if songs_needed == 0:
                print(f"\n✅ Playlist is exactly on track!")
            else:
                print(f"\n✅ Playlist is {-songs_needed} song(s) ahead of schedule")
            print(f"No action needed.")
        
        # Even if no songs needed, still collect candidates for email reporting
        # (shows what would have been selected if needed)
        _, candidates = select_song_with_candidates(sp, config, snapshot, verbose=False)
    else:
        if verbose:
            print(f"\n🎵 Need to add {songs_needed} song(s)...")
        
        # Add songs one at a time until we reach target or run out of candidates
        for i in range(songs_needed):
            if verbose:
                print(f"\n--- Selecting song {i + 1} of {songs_needed} ---")
            
            # Re-fetch snapshot if we've added songs (to update cooldown correctly)
            if songs_added and not dry_run:
                snapshot = take_playlist_snapshot(sp, config)
            
            selected, considered = select_song_with_candidates(
                sp, config, snapshot, 
                verbose=verbose, 
                extra_exclude_ids=extra_exclude_ids
            )
            
            if not selected:
                print(f"\n⚠️ Could not find eligible song #{i + 1}. Stopping.", file=sys.stderr)
                break
            
            candidates = considered
            
            if verbose:
                print(f"\n🎵 Selected: {selected['track_name']} — {selected['artist']}")
            
            if dry_run:
                print(f"  (DRY RUN) Would add: {selected['track_name']} — {selected['artist']}")
                songs_added.append(selected)
                extra_exclude_ids.add(selected["track_id"])
            else:
                if verbose:
                    print(f"  Adding to playlist...")
                
                success = add_track_to_playlist(sp, playlist_id, selected["track_id"])
                
                if success:
                    if verbose:
                        print(f"  ✅ Added: {selected['track_name']} — {selected['artist']}")
                    
                    songs_added.append(selected)
                    extra_exclude_ids.add(selected["track_id"])
                    
                    # Record this auto-addition
                    record_addition(
                        track_id=selected["track_id"],
                        track_name=selected["track_name"],
                        artist=selected["artist"],
                        source="auto",
                        date_added=effective_date,
                        playlist_id=playlist_id,
                    )
                else:
                    print(f"  ❌ Failed to add track!", file=sys.stderr)
                    break
    
    # Get final snapshot (always, for the email)
    if not dry_run:
        final_snapshot = take_playlist_snapshot(sp, config)
        if final_snapshot:
            playlist_count_after = final_snapshot["track_count"]
            playlist_tracks = final_snapshot.get("tracks", [])
        else:
            playlist_count_after = playlist_count_before + len(songs_added)
            playlist_tracks = snapshot.get("tracks", [])
    else:
        playlist_count_after = playlist_count_before + len(songs_added)
        # For dry run, simulate the added songs in the track list
        playlist_tracks = list(snapshot.get("tracks", []))
        for song in songs_added:
            playlist_tracks.append({
                "track_id": song["track_id"],
                "track_name": song["track_name"],
                "artist": song["artist"],
            })
    
    # Summary
    if verbose:
        print(f"\n{'=' * 50}")
        print(f"Summary:")
        print(f"  Before: {playlist_count_before} songs")
        print(f"  Added: {len(songs_added)} song(s)")
        print(f"  After: {playlist_count_after} songs")
        print(f"  Target: {target_count} songs")
        
        if playlist_count_after >= target_count:
            diff = playlist_count_after - target_count
            if diff == 0:
                print(f"\n✅ Playlist is exactly on track!")
            else:
                print(f"\n✅ Playlist is {diff} song(s) ahead of schedule")
        else:
            diff = target_count - playlist_count_after
            print(f"\n⚠️ Playlist is still {diff} song(s) behind schedule")
    
    # Send nightly email
    send_nightly_email(
        config=config,
        effective_date=effective_date,
        target_count=target_count,
        songs_added=songs_added,
        playlist_count_after=playlist_count_after,
        playlist_tracks=playlist_tracks,
        candidates=candidates,
        dry_run=dry_run,
        print_email=print_email,
    )
    
    # Return success if we're at or above target, or if we added all we could
    if playlist_count_after >= target_count:
        return 0
    elif songs_added:
        # We added some but couldn't reach target - partial success
        return 0
    elif songs_needed > 0:
        # We needed songs but couldn't add any
        return 1
    else:
        return 0


# =============================================================================
# Status Display
# =============================================================================

def show_status(sp, config: Dict[str, Any]) -> None:
    """Show current status: today's listening, playlist state, etc."""
    roll_over_playlist_year(sp, config)
    
    tz = pytz.timezone(config["timezone"])
    today = get_today(tz)
    now = datetime.now(tz)
    effective_date = get_effective_date(config)
    target_count = get_target_song_count(config)
    year_start = get_year_start_date(config)
    day_number = (effective_date - year_start).days + 1
    
    print(f"\n{'='*60}")
    print(f"Song of the Day Status — {effective_date} (Day {day_number})")
    print(f"Current time: {now.strftime('%H:%M')} {config['timezone']}")
    print(f"{'='*60}\n")
    
    # Config info
    print(f"Playlist: {config['playlist_name']}")
    if config.get("playlist_id"):
        print(f"Playlist ID: {config['playlist_id']}")
    print(f"Year start: {year_start}")
    print(f"Day boundary: {config.get('day_boundary_hour', 4)}:00 (new day starts at this hour)")
    print(f"Cooldown: {config['cooldown_entries']} entries")
    print(f"Min duration: {config['min_duration_ms'] // 1000}s")
    
    # === Playlist state ===
    print(f"\n--- Playlist State ---")
    playlist_id = get_playlist_id(sp, config)
    if not playlist_id:
        print(f"⚠️  Playlist '{config['playlist_name']}' not found!")
        print(f"   Create the playlist in Spotify first.")
    else:
        # Get current snapshot
        snapshot = take_playlist_snapshot(sp, config)
        
        if snapshot:
            current_count = snapshot['track_count']
            songs_needed = target_count - current_count
            
            print(f"Current tracks: {current_count}")
            print(f"Target (Day {day_number}): {target_count}")
            
            if songs_needed <= 0:
                if songs_needed == 0:
                    print(f"✅ Status: Exactly on track!")
                else:
                    print(f"✅ Status: {-songs_needed} song(s) ahead of schedule")
            else:
                print(f"⚠️ Status: {songs_needed} song(s) behind — will add at finalize")
            
            # Show last few tracks in playlist
            if snapshot["tracks"]:
                print(f"\nLast 5 tracks in playlist:")
                for track in snapshot["tracks"][-5:]:
                    added = track.get("added_at", "")[:10]  # Just the date
                    print(f"  [{added}] {track['track_name']} — {track['artist']}")
    
    # === Today's listening ===
    log = load_daily_log(today)
    print(f"\n--- Today's Listening ---")
    print(f"Last poll: {log.get('last_poll', 'Never')}")
    print(f"Total plays: {len(log['plays'])}")
    print(f"Unique tracks: {len(log.get('play_counts', {}))}")
    
    if log.get("play_counts"):
        print(f"\nPlay counts:")
        sorted_counts = sorted(
            log["play_counts"].items(), 
            key=lambda x: x[1], 
            reverse=True
        )
        for tid, count in sorted_counts[:10]:
            name = next((p["track_name"] for p in log["plays"] if p["track_id"] == tid), tid)
            artist = next((p["artist"] for p in log["plays"] if p["track_id"] == tid), "")
            print(f"  {count}x - {name} — {artist}")
        if len(sorted_counts) > 10:
            print(f"  ... and {len(sorted_counts) - 10} more tracks")
    
    print()


# =============================================================================
# "Add this song instead" Links
# =============================================================================
#
# The icons in the nightly email open a small web endpoint (replace_service/),
# which checks the signature and puts the request on an SQS queue. A cron job runs
# --process-replacements every minute to carry requests out. The endpoint's
# deploy script writes the settings file read here.

# Give up on a request after this many attempts, about 90 seconds apart
MAX_REPLACEMENT_ATTEMPTS = 40


class ReplacementFailed(Exception):
    """A replacement can't be carried out, and retrying won't help."""


def load_replace_settings() -> Optional[Dict[str, Any]]:
    """Load the web endpoint's settings (shared by all profiles), or None if not set up."""
    path = DEFAULT_BASE_DIR / "replace-links.json"
    if not path.exists():
        return None
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def make_link_builder(day: date, playlist_track_ids: set):
    """
    Return a function giving the "Add this song instead" URL for a track.
    
    If links aren't set up or the signing secret can't be read, the function returns
    None for every track, so the email still goes out, without icons.
    """
    settings = load_replace_settings()
    if settings is None:
        return lambda track: None
    try:
        import boto3  # Only needed once links are set up
        secret = boto3.client("ssm", region_name=settings["region"]).get_parameter(
            Name=settings["secret_parameter"], WithDecryption=True)["Parameter"]["Value"]
    except Exception as e:
        print(f"  ⚠️ Leaving out replace links: {e}", file=sys.stderr)
        return lambda track: None
    
    def link_for(track: Dict[str, Any]) -> str:
        token = make_token(
            secret, get_profile(), day.isoformat(), track["track_id"],
            track["track_name"], track["artist"],
            already_on_playlist=track["track_id"] in playlist_track_ids)
        return f"{settings['url']}?t={token}"
    
    return link_for


@contextlib.contextmanager
def playlist_lock():
    """Keep finalize and replacements for one profile from running at the same time."""
    with open(get_state_dir() / "playlist.lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def replace_song(sp, config: Dict[str, Any], request: Dict[str, Any]) -> str:
    """
    Put the requested song in the place of the one auto-added on request["date"].
    
    Safe to repeat after a failure partway through. Returns a one-line description,
    or raises ReplacementFailed.
    """
    additions = load_additions_log()
    slot = next((a for a in reversed(additions) if a["date"] == request["date"]
                 and a.get("source") in ("auto", "replaced")), None)
    if slot is None:
        raise ReplacementFailed(f"no song was chosen automatically on {request['date']}")
    
    old_id, new_id = slot["track_id"], request["track_id"]
    if old_id == new_id:
        return f"{slot['track_name']} is already in place"
    
    playlist_id = slot.get("playlist_id") or get_playlist_id(sp, config)
    tracks = fetch_playlist_tracks(sp, playlist_id)
    copies = [t for t in tracks if t["track_id"] == old_id]
    if not copies:
        slot["failed_replacement"] = {
            "track_name": request["track_name"], "artist": request["artist"],
            "reason": f"{slot['track_name']} is no longer on the playlist"}
        slot.pop("pending", None)
        save_additions_log(additions)
        raise ReplacementFailed(slot["failed_replacement"]["reason"])
    old = copies[-1]
    
    # Note the size first, so a retry can tell whether the new song already went in.
    # The changes themselves aren't retried here: a request that timed out may have
    # gone through, and only a fresh look at the playlist can tell.
    pending = {"track_id": new_id, "count_before": len(tracks)}
    if (slot.get("pending") or {}).get("track_id") == new_id:
        pending = slot["pending"]
    else:
        slot["pending"] = pending
        save_additions_log(additions)
    
    old_position = old["position"]
    already_added = len(tracks) > pending["count_before"] and any(
        t["track_id"] == new_id and t["position"] == old_position - 1 for t in tracks)
    if not already_added:
        sp.playlist_add_items(
            playlist_id, [f"spotify:track:{new_id}"], position=old_position)
        old_position += 1
    sp.playlist_remove_specific_occurrences_of_items(
        playlist_id, [{"uri": f"spotify:track:{old_id}", "positions": [old_position]}])
    
    # Spotify may ignore positions and remove every copy; put earlier ones back
    after = fetch_playlist_tracks(sp, playlist_id)
    if len(copies) > 1 and not any(t["track_id"] == old_id for t in after):
        for copy in copies[:-1]:
            retry_on_timeout(lambda: sp.playlist_add_items(
                playlist_id, [f"spotify:track:{old_id}"], position=copy["position"]))
    
    new = next((t for t in reversed(after) if t["track_id"] == new_id), request)
    slot.setdefault("original", {
        k: slot[k] for k in ("track_id", "track_name", "artist")})
    slot.update(
        track_id=new_id, track_name=new["track_name"], artist=new["artist"],
        source="replaced", replaced_at=datetime.now(pytz.UTC).isoformat(),
        replacement_unreported=True)
    slot.pop("pending", None)
    slot.pop("failed_replacement", None)
    save_additions_log(additions)
    return f"Replaced {slot['original']['track_name']} with {slot['track_name']}"


def process_replacements(verbose: bool = True) -> int:
    """
    Carry out queued "Add this song instead" requests for all profiles.
    
    A request that fails for a passing reason stays on the queue, which offers it
    again after about 90 seconds.
    """
    settings = load_replace_settings()
    if settings is None:
        print("Replace links are not set up (see replace_service/README.md)", file=sys.stderr)
        return 1
    import boto3  # Only needed once links are set up
    sqs = boto3.client("sqs", region_name=settings["region"])
    
    while True:
        messages = sqs.receive_message(
            QueueUrl=settings["queue_url"], MaxNumberOfMessages=1, WaitTimeSeconds=2,
            AttributeNames=["ApproximateReceiveCount"],
        ).get("Messages", [])
        if not messages:
            return 0
        message = messages[0]
        request = json.loads(message["Body"])
        attempts = int(message["Attributes"]["ApproximateReceiveCount"])
        
        set_profile(request["profile"])
        config = load_config()
        label = f"[{request['profile']}] {request['track_name']} for {request['date']}"
        try:
            if reauth_pending():
                raise ConnectionError("waiting for Spotify re-authorization")
            with playlist_lock():
                result = replace_song(get_spotify_client(), config, request)
            if verbose:
                print(f"✅ {label}: {result}")
        except ReplacementFailed as e:
            print(f"❌ {label}: {e}", file=sys.stderr)
        except Exception as e:
            passing = _is_transient(e) or isinstance(e, ConnectionError)
            if passing and attempts < MAX_REPLACEMENT_ATTEMPTS:
                print(f"⚠ {label}: will try again: {e}", file=sys.stderr)
                continue
            print(f"❌ {label}: {traceback.format_exc()}", file=sys.stderr)
            if _is_invalid_grant(e):
                handle_invalid_grant(config, context="--process-replacements")
            else:
                send_failure_email(config, str(e), context=f"Replacing a song: {label}")
        sqs.delete_message(
            QueueUrl=settings["queue_url"], ReceiptHandle=message["ReceiptHandle"])


# =============================================================================
# Main CLI
# =============================================================================

def main() -> int:
    parser = argparse.ArgumentParser(
        description="Song of the Day - Automatic daily playlist curation",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  %(prog)s --poll                       # Record listening history (run every minute)
  %(prog)s --status                     # Poll + show today's stats (always fresh)
  %(prog)s --finalize                   # Add song if none added today (run nightly)
  %(prog)s --dry-run                    # Test finalize without modifying playlist
  %(prog)s --finalize --print-email     # Print nightly report to stdout (no SMTP required)
  %(prog)s --profile dave-auto --poll   # Use a different profile
        """,
    )
    
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--poll",
        action="store_true",
        help="Fetch and record recent listening history",
    )
    mode.add_argument(
        "--finalize",
        action="store_true",
        help="Check if song was added today; if not, auto-select one",
    )
    mode.add_argument(
        "--status",
        action="store_true",
        help="Show today's listening stats and playlist state",
    )
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Run finalize logic but don't actually add to playlist",
    )
    mode.add_argument(
        "--process-replacements",
        action="store_true",
        help="Carry out \"Add this song instead\" clicks for all profiles (run every minute)",
    )
    mode.add_argument(
        "--reauth",
        action="store_true",
        help="Discard the saved token and run the Spotify sign-in flow again "
             "(run locally, then copy .cache to any headless server)",
    )

    parser.add_argument(
        "--profile", "-p",
        type=str,
        default=None,
        help="Profile name (default: 'default'). Each profile has its own config and data.",
    )
    parser.add_argument(
        "--quiet", "-q",
        action="store_true",
        help="Suppress non-essential output",
    )
    parser.add_argument(
        "--no-poll",
        action="store_true",
        help="For --status: skip implicit poll, show cached data only",
    )
    parser.add_argument(
        "--print-email",
        action="store_true",
        help="With --finalize or --dry-run: print nightly report to stdout (independent of email_enabled / SMTP)",
    )
    
    args = parser.parse_args()
    if args.print_email and not (args.finalize or args.dry_run):
        parser.error("--print-email only applies with --finalize or --dry-run")
    verbose = not args.quiet
    
    # Requests name their own profile, so this mode doesn't load one here
    if args.process_replacements:
        return process_replacements(verbose=verbose)
    
    # Set profile before anything else
    set_profile(args.profile)
    
    # Initialize
    config = load_config()
    
    if verbose:
        profile_name = get_profile()
        print(f"Profile: {profile_name}")
        print(f"State directory: {get_state_dir()}")
        print(f"Config: {get_config_path()}")

    # Re-authorization entry point (run locally; opens a browser).
    if args.reauth:
        return do_reauth(config, verbose=verbose)

    # If a prior run flagged an expired refresh token and it hasn't been replaced
    # yet, skip quietly instead of failing every cron cycle until re-auth is done.
    if reauth_pending():
        print("⚠ Spotify re-authorization required; skipping run until a fresh "
              "token is in place. Run --reauth locally, then copy .cache to the server.",
              file=sys.stderr)
        return 0

    # Poll mode: auth is inside the try so transient token-endpoint errors
    # are also handled quietly.
    if args.poll:
        try:
            sp = get_spotify_client()
            if verbose:
                print(f"Authenticated as: {get_current_user_display(sp)}\n")
            poll_listening_history(sp, config, verbose=verbose)
        except TRANSIENT_ERRORS as e:
            if _is_transient(e):
                # Transient error after retries exhausted — exit cleanly.
                # Next cron invocation (in ~60s) will try again; email only
                # once the failure streak escalates.
                streak = record_poll_failure(e)
                print(f"⚠ Transient error during poll (failure #{streak['count']} "
                      f"in a row), will retry next cycle: {e}",
                      file=sys.stderr)
                maybe_send_poll_streak_email(config, streak)
                return 0
            raise
        clear_poll_failure_streak()
        return 0

    # Authenticate
    sp = get_spotify_client()

    if verbose:
        user = get_current_user_display(sp)
        print(f"Authenticated as: {user}\n")

    # Execute mode
    if args.status:
        # Implicitly poll first to get fresh data (unless --no-poll)
        if not args.no_poll:
            if verbose:
                print("Refreshing listening data...\n")
            poll_listening_history(sp, config, verbose=False)
        show_status(sp, config)
        return 0
    
    elif args.finalize or args.dry_run:
        with playlist_lock():
            return finalize_day(
                sp,
                config,
                dry_run=args.dry_run,
                verbose=verbose,
                print_email=args.print_email,
            )
    
    return 0


if __name__ == "__main__":
    import atexit
    import gc
    
    def cleanup():
        """Force garbage collection to avoid spotipy cleanup errors on exit."""
        gc.collect()
    
    atexit.register(cleanup)
    
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nAborted by user.")
        sys.exit(130)
    except Exception as e:
        context = " ".join(sys.argv[1:]) if len(sys.argv) > 1 else "unknown"

        # Expired/revoked refresh token: discard it and ask the user to sign in
        # again (do not retry, do not send the generic failure email).
        if _is_invalid_grant(e):
            print(f"\n⚠ Spotify refresh token expired (invalid_grant): {e}",
                  file=sys.stderr)
            try:
                config = load_config()
                handle_invalid_grant(config, context=f"Running: {context}")
            except Exception:
                pass  # Don't fail on failure to notify
            sys.exit(1)

        # Send failure notification if possible
        error_msg = f"{type(e).__name__}: {e}\n\n{traceback.format_exc()}"
        print(f"\n❌ Unexpected error: {e}", file=sys.stderr)
        print(traceback.format_exc(), file=sys.stderr)

        try:
            # Try to load config and send failure email
            config = load_config()
            send_failure_email(config, error_msg, context=f"Running: {context}")
        except Exception:
            pass  # Don't fail on failure to send email

        sys.exit(1)

