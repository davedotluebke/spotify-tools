"""
Offline tests for the January 1 rollover to a new year's playlist.

Uses an in-memory fake of the Spotify client and a temporary state directory, so
nothing here touches a real account. Run from the repo root:

    python3 -m unittest discover tests
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import pytz

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import song_of_the_day as sotd  # noqa: E402

TZ = pytz.timezone("America/New_York")


def make_track(track_id):
    return {"id": track_id, "name": track_id, "artists": [{"name": "Artist"}],
            "duration_ms": 200_000, "type": "track"}


class FakeSpotify:
    """In-memory account with playlists and a large pool of liked songs."""

    def __init__(self):
        self.playlists = {}  # id -> {"id", "name", "tracks"}
        self.now = None
        self.fail_create = False

    def add_playlist(self, name, count=0):
        pid = f"pl{len(self.playlists) + 1}"
        self.playlists[pid] = {
            "id": pid,
            "name": name,
            "tracks": [(f"old{pid}-{i}", "2026-06-01T12:00:00Z") for i in range(count)],
        }
        return pid

    def count(self, pid):
        return len(self.playlists[pid]["tracks"])

    def named(self, name):
        return [p for p in self.playlists.values() if p["name"] == name]

    def current_user_playlists(self, limit=50):
        # Newest first, as Spotify lists them
        return {"items": list(reversed(list(self.playlists.values()))), "next": None}

    def _post(self, url, args=None, payload=None, **kwargs):
        assert url == "me/playlists", url
        if self.fail_create:
            raise RuntimeError("create failed")
        return self.playlists[self.add_playlist(payload["name"])]

    def playlist_items(self, playlist_id, **kwargs):
        return {"items": [{"added_at": at, "track": make_track(tid)}
                          for tid, at in self.playlists[playlist_id]["tracks"]],
                "next": None}

    def playlist_add_items(self, playlist_id, uris):
        added_at = self.now.astimezone(pytz.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        for uri in uris:
            self.playlists[playlist_id]["tracks"].append((uri.split(":")[-1], added_at))

    def current_user_saved_tracks(self, limit=50):
        return {"items": [{"added_at": "2020-01-01T00:00:00Z", "track": make_track(f"liked{i}")}
                          for i in range(400)], "next": None}


class YearRolloverTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        env = mock.patch.dict(os.environ, {"SPOTIFY_STATE_DIR": tmp.name})
        env.start()
        self.addCleanup(env.stop)
        self.sp = FakeSpotify()

    def write_config(self, **overrides):
        config = dict(sotd.DEFAULT_CONFIG, playlist_name="Songs of the Day 2026")
        config.update(overrides)
        sotd.save_config(config)

    def saved_config(self):
        return json.loads((self.state / "config.json").read_text())

    def at(self, when, func):
        """Call func(sp, config) with config freshly loaded and the clock at `when`."""
        now = TZ.localize(datetime.strptime(when, "%Y-%m-%d %H:%M"))
        self.sp.now = now

        class FrozenDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz) if tz else now.replace(tzinfo=None)

        out = io.StringIO()
        with mock.patch.object(sotd, "datetime", FrozenDatetime), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            result = func(self.sp, sotd.load_config())
        return result, out.getvalue()

    def finalize(self, when, **kwargs):
        return self.at(when, lambda sp, cfg: sotd.finalize_day(sp, cfg, verbose=False, **kwargs))

    def test_last_night_then_new_year(self):
        old = self.sp.add_playlist("Songs of the Day 2026", 364)
        self.write_config(playlist_id=old)

        self.finalize("2026-12-31 23:55")
        self.assertEqual(self.sp.count(old), 365)
        self.assertEqual(self.saved_config()["playlist_id"], old)

        for day in (1, 2):
            rc, _ = self.finalize(f"2027-01-0{day} 23:55")
            self.assertEqual(rc, 0)
            config = self.saved_config()
            self.assertEqual(config["playlist_name"], "Songs of the Day 2027")
            self.assertEqual(self.sp.count(config["playlist_id"]), day)
        self.assertEqual(self.sp.count(old), 365)
        self.assertEqual(len(self.sp.named("Songs of the Day 2027")), 1)

    def test_after_midnight_still_belongs_to_old_year(self):
        old = self.sp.add_playlist("Songs of the Day 2026", 364)
        self.write_config(playlist_id=old)

        self.finalize("2027-01-01 03:59")
        self.assertEqual(self.sp.count(old), 365)
        self.assertEqual(self.saved_config()["playlist_name"], "Songs of the Day 2026")

        self.finalize("2027-01-01 04:00")
        self.assertEqual(self.sp.count(old), 365)
        self.assertEqual(self.sp.count(self.saved_config()["playlist_id"]), 1)

    def test_paused_profile_catches_up_in_new_playlist_only(self):
        old = self.sp.add_playlist("Songs of the Day 2026", 300)
        self.write_config(playlist_id=old)
        self.finalize("2027-01-05 23:55")
        self.assertEqual(self.sp.count(old), 300)
        self.assertEqual(self.sp.count(self.saved_config()["playlist_id"]), 5)

    def test_paused_profile_skips_whole_years(self):
        old = self.sp.add_playlist("Songs of the Day 2026", 300)
        self.write_config(playlist_id=old)
        self.finalize("2028-01-02 23:55")
        self.assertEqual(self.saved_config()["playlist_name"], "Songs of the Day 2028")
        self.assertEqual(self.sp.count(self.saved_config()["playlist_id"]), 2)

    def test_name_without_year_is_left_alone(self):
        old = self.sp.add_playlist("Daily Picks", 365)
        self.write_config(playlist_name="Daily Picks", playlist_id=old)
        before = self.saved_config()
        self.finalize("2027-01-01 23:55")
        self.assertEqual(self.saved_config(), before)
        self.assertEqual(self.sp.count(old), 365)
        self.assertEqual(len(self.sp.playlists), 1)

    def test_year_in_name_that_is_not_the_playlist_year_is_left_alone(self):
        old = self.sp.add_playlist("Class of 2020 Daily", 359)
        self.write_config(playlist_name="Class of 2020 Daily", playlist_id=old,
                          year_start_date="2026-01-01")
        self.finalize("2026-12-26 23:55")
        self.assertEqual(self.saved_config()["playlist_name"], "Class of 2020 Daily")
        self.assertEqual(self.sp.count(old), 360)

    def test_explicit_start_date_does_not_carry_over(self):
        old = self.sp.add_playlist("Songs of the Day 2026", 365)
        self.write_config(playlist_id=old, year_start_date="2026-01-01")
        self.finalize("2027-01-01 23:55")
        self.assertEqual(self.sp.count(self.saved_config()["playlist_id"]), 1)

    def test_playlist_made_by_hand_is_used(self):
        old = self.sp.add_playlist("Songs of the Day 2026", 365)
        new = self.sp.add_playlist("Songs of the Day 2027", 1)
        self.write_config(playlist_id=old)
        self.finalize("2027-01-01 23:55")
        self.assertEqual(self.saved_config()["playlist_id"], new)
        self.assertEqual(self.sp.count(new), 1)  # the hand-added song counts

    def test_does_not_adopt_another_profiles_longer_name(self):
        old = self.sp.add_playlist("Songs of the Day 2026", 365)
        auto = self.sp.add_playlist("Songs of the Day 2027 - Auto", 1)
        self.write_config(playlist_id=old)
        self.finalize("2027-01-01 23:55")
        self.assertNotEqual(self.saved_config()["playlist_id"], auto)
        self.assertEqual(self.sp.count(auto), 1)

    def test_failed_create_leaves_config_to_retry(self):
        old = self.sp.add_playlist("Songs of the Day 2026", 365)
        self.write_config(playlist_id=old)
        before = self.saved_config()
        self.sp.fail_create = True
        with self.assertRaises(RuntimeError):
            self.finalize("2027-01-01 23:55")
        self.assertEqual(self.saved_config(), before)

        self.sp.fail_create = False
        self.finalize("2027-01-02 23:55")
        self.assertEqual(self.sp.count(old), 365)
        self.assertEqual(self.sp.count(self.saved_config()["playlist_id"]), 2)

    def test_dry_run_changes_nothing(self):
        old = self.sp.add_playlist("Songs of the Day 2026", 365)
        self.write_config(playlist_id=old)
        before = self.saved_config()
        rc, out = self.finalize("2027-01-01 12:00", dry_run=True)
        self.assertEqual(rc, 0)
        self.assertIn("Songs of the Day 2027", out)
        self.assertEqual(self.saved_config(), before)
        self.assertEqual(len(self.sp.playlists), 1)

    def test_status_shows_new_year(self):
        old = self.sp.add_playlist("Songs of the Day 2026", 365)
        self.write_config(playlist_id=old)
        _, out = self.at("2027-01-01 12:00", sotd.show_status)
        self.assertIn("(Day 1)", out)
        self.assertIn("Playlist: Songs of the Day 2027", out)


if __name__ == "__main__":
    unittest.main()
