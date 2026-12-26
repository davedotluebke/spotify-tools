# Songs of the Day 2026 — Implementation Plan

## Overview

A daily script that ensures exactly one song is added to the "Dave Songs of the Day 2026" playlist each day. The script:

1. **Polls listening history** every minute throughout the day (cron) — captures both recently-played and currently-playing to catch Spotify Jams
2. **Runs a nightly check** just before midnight Eastern to see if a song was manually added that day
3. **Auto-selects a song** if none was added, based on listening data and eligibility rules

---

## Architecture

```
┌─────────────────────────────────────────────────────────────────┐
│                         CRON JOBS                               │
├─────────────────────────────────────────────────────────────────┤
│  Every min: song_of_the_day.py --poll                           │
│  Nightly:   song_of_the_day.py --finalize  (11:55 PM Eastern)   │
└─────────────────────────────────────────────────────────────────┘
                              │
                              ▼
┌─────────────────────────────────────────────────────────────────┐
│                      LOCAL STATE (JSON)                         │
├─────────────────────────────────────────────────────────────────┤
│  ~/.spotify-tools/                                              │
│    ├── .cache                  # OAuth token                    │
│    ├── config.json             # playlist ID, preferences       │
│    ├── playlist-snapshot.json  # last known playlist state      │
│    ├── additions.json          # tracks user vs auto additions  │
│    └── daily/                                                   │
│          └── 2026-01-01.json   # all plays for that day         │
└─────────────────────────────────────────────────────────────────┘
                              │
                              ▼
┌─────────────────────────────────────────────────────────────────┐
│                     SPOTIFY API (source of truth)               │
├─────────────────────────────────────────────────────────────────┤
│  GET  /me/player/recently-played   (last 50 tracks)             │
│  GET  /me/player                   (currently playing - Jams)   │
│  GET  /playlists/{id}/tracks       (current playlist state)     │
│  POST /playlists/{id}/tracks       (add selected song)          │
│  GET  /me/tracks                   (Liked Songs fallback)       │
└─────────────────────────────────────────────────────────────────┘
```

---

## Components

### 1. `song_of_the_day.py` — Main Script

**Modes:**

| Flag | When | Purpose |
|------|------|---------|
| `--poll` | Every minute via cron | Fetch recently-played + currently-playing, append to today's log |
| `--finalize` | 11:55 PM Eastern | Check if song was added; if not, pick and add one |
| `--status` | Manual | Poll first, then show today's listening stats and playlist state |
| `--status --no-poll` | Manual | Show cached stats without polling (faster, for debugging) |
| `--dry-run` | Manual | Run finalize logic but don't actually add to playlist |
| `--print-email` | Manual | With `--finalize` or `--dry-run`: print nightly report to stdout (independent of `email_enabled`) |
| `--process-replacements` | Every minute via cron | Carry out "Add this song instead" clicks from the nightly email |

### 2. Local State Files

**`~/.spotify-tools/daily/YYYY-MM-DD.json`**

One file per day, accumulating all plays throughout the day via minute-by-minute polls.
Typically contains a few dozen entries (one per song play, not per poll).

```json
{
  "date": "2026-01-01",
  "last_poll": "2026-01-01T22:00:00-05:00",
  "last_current_track_id": "abc123",
  "plays": [
    {
      "track_id": "abc123",
      "track_name": "Song Title",
      "artist": "Artist Name",
      "played_at": "2026-01-01T14:32:00Z",
      "duration_ms": 215000,
      "type": "track",
      "context_type": "playlist",
      "source": "recently_played"
    }
  ],
  "play_counts": {
    "abc123": 5,
    "def456": 2
  }
}
```

**Note:** `source` is either `"recently_played"` (from Spotify history API) or `"current_playback"` (captured via currently-playing, e.g., during Jams).

**`~/.spotify-tools/playlist-snapshot.json`**
```json
{
  "playlist_id": "spotify:playlist:xxxxx",
  "playlist_name": "Dave Songs of the Day 2026",
  "last_checked": "2026-01-01T23:55:00-05:00",
  "track_count": 1,
  "tracks": [
    {
      "track_id": "abc123",
      "track_name": "Song Title",
      "artist": "Artist Name",
      "added_at": "2026-01-01",  // date only, inferred from position
      "position": 0
    }
  ]
}
```

**`~/.spotify-tools/config.json`**
```json
{
  "playlist_name": "Dave Songs of the Day 2026",
  "playlist_id": null,
  "timezone": "America/New_York",
  "cooldown_entries": 90,
  "min_duration_ms": 50000,
  "email_enabled": false,
  "email_to": "you@example.com",
  "email_from": "sender@example.com",
  "smtp_host": "smtp.gmail.com",
  "smtp_port": 587,
  "smtp_user": "sender@example.com",
  "smtp_pass": "your-app-password"
}
```

**`~/.spotify-tools/additions.json`** (tracks user vs auto additions)
```json
[
  {
    "date": "2026-01-01",
    "track_id": "abc123",
    "track_name": "Song Title",
    "artist": "Artist Name",
    "source": "user",
    "recorded_at": "2026-01-01T23:55:00+00:00"
  }
]
```
`source` is either `"user"` (manually added) or `"auto"` (script-added).

---

## Spotify API Scopes Required

```python
SCOPES = [
    "user-read-recently-played",   # for listening history
    "user-read-playback-state",    # for currently-playing (catches Jams)
    "playlist-read-private",       # to read playlist contents
    "playlist-modify-private",     # to add tracks (if playlist is private)
    "playlist-modify-public",      # to add tracks (if playlist is public)
    "user-library-read",           # for Liked Songs fallback
]
```

---

## Algorithm: Song Selection

### Step 1: Detect if user already added a song today

Compare current playlist state to yesterday's snapshot:
- If playlist has one more track than yesterday, and that track wasn't auto-added by us → user added it manually → **done, no action needed**
- If playlist length unchanged → need to auto-add

**Edge case:** User swapped out yesterday's auto-pick for a different song
- Playlist length same, but last track differs from our record
- Treat as "user made a choice" → update snapshot, consider today still needing a song

### Step 2: Build candidate pool from today's listening

```
candidates = all unique tracks from today's listening history
```

### Step 3: Apply eligibility filters

```python
def is_eligible(track, playlist_tracks):
    track_id = track["track_id"]
    
    # Rule 1: Not in the last 90 entries of the playlist
    recent_90 = [t["track_id"] for t in playlist_tracks[-90:]]
    if track_id in recent_90:
        return False
    
    # Rule 2: Not a podcast episode
    # (Spotify returns type="episode" for podcasts vs type="track" for music)
    if track.get("type") == "episode":
        return False
    
    # Rule 3: Track must be at least 50 seconds long
    # (filters out intros, interludes, skits, sound effects)
    duration_ms = track.get("duration_ms", 0)
    if duration_ms < 50_000:  # 50 seconds in milliseconds
        return False
    
    return True

eligible = [t for t in candidates if is_eligible(t, playlist_tracks)]
```

### Step 4: Rank and select via weighted random

```python
def select_song(eligible, play_counts):
    # Sort by play count descending, then by most recent play
    ranked = sorted(eligible, key=lambda t: (play_counts[t], last_played[t]), reverse=True)
    
    # Take top 5 (or fewer if not enough eligible)
    top_n = ranked[:5]
    
    # Weighted random selection: weight = play_count
    # e.g., song with 5 plays is 5x more likely than song with 1 play
    weights = [play_counts[t] for t in top_n]
    selected = random.choices(top_n, weights=weights, k=1)[0]
    return selected
```

This adds variety while still favoring heavily-played tracks.

### Step 5: Fallback cascade (if no eligible songs today)

| Fallback Level | Source | Condition |
|----------------|--------|-----------|
| 1 | Past 2 days | Expand to listening history from yesterday + today |
| 2 | Past 3 days | Expand further |
| 3 | Past week | Expand to last 7 days |
| 4 | Liked Songs | Random pick from user's Liked Songs, still respecting 90-entry cooldown |

### Step 6: Add to playlist

```python
sp.playlist_add_items(playlist_id, [selected_track_uri])
```

Update local snapshot with new track.

---

## Polling Logic (`--poll`)

### Source 1: Recently Played
1. Fetch `/me/player/recently-played` (limit=50)
2. Filter to plays where `played_at` is today (Eastern time)
3. Load today's file from `~/.spotify-tools/daily/YYYY-MM-DD.json` (or create if first poll of day)
4. **Merge new plays with existing plays:**
   - Each play has a unique `played_at` ISO timestamp
   - Use `played_at` as the dedup key to avoid double-counting
   - Only append plays whose `played_at` is not already in the file
   - This handles overlapping windows between polls
5. Mark with `source: "recently_played"`

### Source 2: Currently Playing
6. Fetch `/me/player` (current playback state)
7. If a track is playing and differs from `last_current_track_id`:
   - Check if we've already recorded this track within last 5 minutes (dedup)
   - If not, record as new play with current timestamp
   - Mark with `source: "current_playback"`
   - Update `last_current_track_id`

### Finalize
8. Recompute `play_counts` from the merged `plays` array
9. Update `last_poll` timestamp
10. Save file

**Why two sources?** Spotify Jams (collaborative listening sessions) don't appear in recently-played history. The currently-playing endpoint catches these plays.

**Dedup logic:** To avoid double-counting when a song appears in both sources, we check if we've already recorded that track_id within the last 5 minutes before adding a currently-playing entry.

**Note:** 1-minute polling is recommended to avoid missing plays during Jams (songs can be as short as 2-3 minutes).

---

## Cron Setup (EC2)

```bash
# Ensure EC2 timezone or use explicit TZ in cron
# Option 1: Set TZ in crontab
CRON_TZ=America/New_York

# Poll listening history every minute (captures Spotify Jams)
# Use -q (quiet) to reduce log noise
* * * * * /path/to/venv/bin/python /path/to/song_of_the_day.py --poll -q >> /var/log/spotify-tools/poll.log 2>&1

# Nightly finalize at 11:55 PM Eastern
55 23 * * * /path/to/venv/bin/python /path/to/song_of_the_day.py --finalize >> /var/log/spotify-tools/finalize.log 2>&1

# Carry out "Add this song instead" clicks, for all profiles (see replace_service/README.md)
* * * * * /path/to/venv/bin/python /path/to/song_of_the_day.py --process-replacements -q >> /var/log/spotify-tools/replacements.log 2>&1
```

**Note:** 1-minute polling is needed to capture Spotify Jams, which don't show up in the recently-played API. This makes ~1,440 API calls/day, well within Spotify's limits.

**Note:** Email notifications require `email_enabled: true` and SMTP settings in config.json. For Gmail, use an [App Password](https://support.google.com/accounts/answer/185833).

**Alternative:** systemd timers (more robust, better logging)

---

## Infrastructure / Maintenance

### Pending: Amazon Linux 2 → 2023 migration (do this soon)

The production server is an EC2 instance (repo at `~/src/spotify-tools`, logs in
`~/logs/` and `~/.spotify-tools/<profile>/cron.log`). Its instance ID, address
and SSH details are kept out of this public repo.

Access notes (2026-10-21):
- SSH to the box currently fails with "Permission denied (publickey)" because the
  key its SSH alias points at is missing from the Mac. Locate that key (or
  authorize a new one on the server) and fix the `IdentityFile` path.
- Until then, AWS Systems Manager Run Command works:
  `aws ssm send-command --profile <aws-profile> --instance-ids <instance-id>
  --document-name AWS-RunShellScript --parameters 'commands=[...]'`, then
  `aws ssm get-command-invocation`. Commands run as root; use `sudo -u <user>`
  for `git` (dubious-ownership check) and `pip`.
- Poll logs are written with `-q`, so they contain only errors and no timestamps.
  To date an incident, use `~/.spotify-tools[/<profile>]/retry-log.json`, which
  has UTC timestamps per retry.

It runs **Amazon Linux 2, which reached end-of-life in June 2026** (the box
showed 617 days of uptime on 2026-10-21). Plan to migrate the
whole box to **Amazon Linux 2023**, and treat that as the moment to upgrade all
runtime components together:

- **Python 3.7.16 → current (3.11/3.12).** AL2's default `/usr/bin/python3` is 3.7
  (EOL) and can't be replaced without risking OS tooling. AL2023 ships a modern
  Python.
- **spotipy 2.23.0 → 2.25.1+.** Blocked today: 2.24.0+ require Python ≥3.8, so
  2.23.0 is the ceiling on 3.7. A newer Python unblocks this.
- **Use a virtualenv** instead of the current global `~/.local` installs, and
  refresh the other deps (`requirements.txt`: python-dotenv, pytz, openai,
  requests; drop the `urllib3<2.0` pin once on Python ≥3.8).
- **Re-point the cron lines** (3 profiles × poll/finalize, plus replacements) at the venv
  Python, and **copy each profile's `.cache`** to the new box (default,
  dave-auto, edwin). See README "Headless Server (EC2) Setup".

Verify all three profiles poll cleanly on the new box before decommissioning AL2.

---

## Edge Cases to Handle

| Scenario | Handling |
|----------|----------|
| Playlist doesn't exist yet | Auto-create as private playlist |
| First run of the year (no history) | Use Liked Songs fallback |
| User deleted a song from playlist | Detect length decrease, update snapshot, don't re-add |
| User reordered playlist | Irrelevant; we only care about last 90 by position |
| Duplicate track IDs in history | Dedupe in play_counts |
| Token expired | Spotipy handles refresh; ensure `.cache` is writable |
| Network failure | Log error, exit non-zero; cron will retry next minute |
| Multiple songs added in one day | Take no action; user is in control |
| Script runs twice in same minute | Idempotent; check playlist state before adding |

---

## File Structure

```
spotify-tools/
├── song_of_the_day.py           # main script
├── spotify_auth.py              # shared auth logic
├── requirements.txt             # spotipy, python-dotenv, pytz
├── .env                         # SPOTIFY_CLIENT_ID, etc. (not committed)
├── TODO.md                      # this file
├── README.md                    # usage instructions
└── LICENSE                      # MIT license
```

---

## Implementation Order

### Phase 1: Core Infrastructure ✅
- [x] Extract shared auth code into `spotify_auth.py`
- [x] Create config/state directory structure (`~/.spotify-tools/`)
- [x] Implement `--poll` mode: fetch and store listening history
- [x] Add currently-playing capture (for Spotify Jams)
- [x] Test polling to verify data capture

### Phase 2: Playlist Integration ✅
- [x] Implement playlist lookup by name
- [x] Implement playlist snapshot (read current tracks)
- [x] Implement "did user add a song today?" detection
- [x] Implement `--status` mode for debugging

### Phase 3: Selection Algorithm ✅
- [x] Implement eligibility filter (90-entry cooldown, duration, type)
- [x] Implement ranking (play count + recency)
- [x] Implement weighted random selection from top 5
- [x] Implement fallback cascade (2 days → 3 days → week → Liked Songs)
- [x] Implement `--dry-run` mode

### Phase 4: Finalize & Deploy ✅
- [x] Implement `--finalize` mode (full flow + add to playlist)
- [ ] Add logging (file-based, with rotation)
- [ ] Write deployment instructions for EC2 cron
- [x] Test end-to-end with real playlist

### Phase 5: Polish ✅
- [ ] Add `--backfill YYYY-MM-DD` mode to manually trigger for a past date
- [x] Add email notification on failure (auto-sends if email configured)
- [x] ~~Add weekly summary email of songs added~~ (removed December 2026)
- [x] Track user vs auto-added songs in additions.json
- [x] Nightly email: warn when a recent playlist slot violates `cooldown_entries` (manual duplicate within the window)
- [x] `--print-email` for `--finalize` / `--dry-run` to print nightly report to stdout independently of SMTP

### Phase 6: Multi-User Support ✅
- [x] Profile system (`--profile NAME`) for multiple configurations
- [x] Each profile has own config, OAuth token, and data directory
- [x] Configurable `selection_mode`: `weighted_random` or `most_played`
- [x] Configurable `cooldown_entries`: 0 to disable cooldown
- [x] Auto-create playlist if it doesn't exist
- [x] Backwards compatible (default profile uses existing `~/.spotify-tools/`)

---

## Open Questions / Future Considerations

1. **Additional selection options** — Consider:
   - Prefer/avoid certain genres
   - Exclude explicit tracks
   - Weight by time of day (evening listens matter more?)

2. **Historical backfill** — If you start mid-month, do you want to backfill past dates? Would require stored listening history (or Last.fm integration).

3. **Observability** — Consider a simple SQLite database instead of JSON files for easier querying/debugging.

---

## Dependencies

```
spotipy>=2.23.0
python-dotenv<1.0.0    # for Python 3.7 compatibility
pytz>=2024.1
urllib3<2.0            # for older OpenSSL compatibility
```


