"""
Offline tests for the nightly email and its "Add this song instead" links.

Uses an in-memory playlist and a temporary state directory, so nothing here touches
a real account. Run from the repo root:

    python3 -m unittest discover tests
"""
import base64
import contextlib
import email
import io
import json
import os
import re
import sys
import tempfile
import types
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

import pytz

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "replace_service")]

import replace_links  # noqa: E402
import song_of_the_day as sotd  # noqa: E402

TZ = pytz.timezone("America/New_York")
SECRET = "test-secret"
DAY = date(2026, 12, 25)


def track(track_id):
    return {"id": track_id, "name": f"Song {track_id}", "artists": [{"name": "A & B"}],
            "duration_ms": 200_000, "type": "track"}


def request_for(track_id, day="2026-12-25"):
    return {"profile": "default", "date": day, "track_id": track_id,
            "track_name": f"Song {track_id}", "artist": "A & B"}


class FakeSpotify:
    def __init__(self, ids):
        self.items = [(i, "2026-06-01T12:00:00Z") for i in ids]
        self.now = None
        self.liked = []
        self.fail_next = None
        self.ignore_positions = False

    @property
    def ids(self):
        return [i for i, _ in self.items]

    def _maybe_fail(self, name):
        if self.fail_next == name:
            self.fail_next = None
            raise ConnectionError(name)

    def playlist_items(self, playlist_id, **kwargs):
        return {"items": [{"added_at": at, "track": track(i)} for i, at in self.items],
                "next": None}

    def playlist_add_items(self, playlist_id, uris, position=None):
        self._maybe_fail("add")
        at = self.now.astimezone(pytz.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        position = len(self.items) if position is None else position
        self.items[position:position] = [(u.split(":")[-1], at) for u in uris]

    def playlist_remove_specific_occurrences_of_items(self, playlist_id, items):
        self._maybe_fail("remove")
        for item in items:
            track_id = item["uri"].split(":")[-1]
            if self.ignore_positions:
                self.items = [x for x in self.items if x[0] != track_id]
            else:
                for position in item["positions"]:
                    assert self.items[position][0] == track_id
                    del self.items[position]

    def current_user_saved_tracks(self, limit=50):
        return {"items": [{"added_at": at, "track": track(i)} for i, at in self.liked],
                "next": None}


class NightlyTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {"SPOTIFY_STATE_DIR": tmp.name})
        env.start()
        self.addCleanup(env.stop)
        self.sent = []
        patches = [
            mock.patch.object(sotd, "load_replace_settings", lambda: {
                "url": "https://example.test/", "region": "r", "secret_parameter": "s",
                "queue_url": "q"}),
            mock.patch.dict(sys.modules, {"boto3": types.SimpleNamespace(
                client=lambda *a, **k: self.aws)}),
            mock.patch.object(sotd.time, "sleep", lambda s: None),
            mock.patch.object(sotd.smtplib, "SMTP", self.make_smtp()),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.aws = mock.Mock()
        self.aws.get_parameter.return_value = {"Parameter": {"Value": SECRET}}
        self.sp = FakeSpotify([f"old{i}" for i in range(358)])
        self.config = dict(
            sotd.DEFAULT_CONFIG, playlist_name="Songs 2026", playlist_id="pl",
            email_enabled=True, email_to="a@example.test", email_from="b@example.test",
            smtp_user="u", smtp_pass="p")
        sotd.save_config(self.config)

    def make_smtp(self):
        sent = self.sent

        class SMTP:
            def __init__(self, *a): pass
            def __enter__(self): return self
            def __exit__(self, *a): pass
            def starttls(self, **k): pass
            def login(self, *a): pass
            def sendmail(self, _from, _to, text): sent.append(email.message_from_string(text))
        return SMTP

    def play(self, when, track_id, source="current_playback"):
        """Record a play at a local time, in the file polling would use."""
        local = TZ.localize(datetime.strptime(when, "%Y-%m-%d %H:%M"))
        log = sotd.load_daily_log(local.date())
        t = track(track_id)
        log["plays"].append({
            "track_id": track_id, "track_name": t["name"], "artist": "A & B",
            "played_at": local.astimezone(pytz.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "duration_ms": 200_000, "type": "track", "source": source})
        sotd.save_daily_log(local.date(), log)

    @contextlib.contextmanager
    def at(self, when):
        now = TZ.localize(datetime.strptime(when, "%Y-%m-%d %H:%M"))
        self.sp.now = now

        class FrozenDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz) if tz else now.replace(tzinfo=None)

        with mock.patch.object(sotd, "datetime", FrozenDatetime), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            yield

    def finalize(self, when, **kwargs):
        """Run finalize and return (subject, text, html) of the email it sent."""
        with self.at(when):
            sotd.finalize_day(self.sp, dict(self.config), verbose=False, **kwargs)
        return self.last_email()

    def last_email(self):
        message = self.sent[-1]
        subject = str(email.header.make_header(email.header.decode_header(message["Subject"])))
        parts = {p.get_content_type(): p.get_payload(decode=True) for p in message.walk()
                 if not p.is_multipart()}
        self.assertTrue(parts["image/png"].startswith(b"\x89PNG"))
        return subject, parts["text/plain"].decode(), parts["text/html"].decode()

    def replace(self, when, track_id, day="2026-12-25"):
        with self.at(when):
            return sotd.replace_song(self.sp, dict(self.config), request_for(track_id, day))

    def tokens(self, html):
        found = re.findall(r'href="https://example\.test/\?t=([^"]+)"', html)
        return [replace_links.read_token(t, SECRET) for t in found]


class DayTest(NightlyTestCase):
    def test_day_runs_from_boundary_to_boundary(self):
        self.play("2026-12-25 03:59", "before")
        self.play("2026-12-25 04:00", "first")
        self.play("2026-12-26 02:30", "last")
        self.play("2026-12-26 04:00", "after")
        plays = sotd.get_day_plays(DAY, self.config)
        self.assertEqual([p["track_id"] for p in plays], ["first", "last"])

    def test_one_listen_logged_at_start_and_end_counts_once(self):
        self.play("2026-12-25 12:00", "a")
        self.play("2026-12-25 12:03", "b")
        self.play("2026-12-25 12:03", "a", "recently_played")
        self.play("2026-12-25 12:50", "b", "recently_played")  # paused for a while
        self.play("2026-12-25 13:00", "a")
        self.play("2026-12-25 14:00", "c", "recently_played")
        plays = sotd.get_day_plays(DAY, self.config)
        self.assertEqual([p["track_id"] for p in plays], ["a", "b", "a", "c"])

    def test_3am_run_picks_from_the_day_that_ended(self):
        self.play("2026-12-24 12:00", "daybefore")
        self.play("2026-12-25 12:00", "x")
        self.finalize("2026-12-26 03:00")
        self.assertEqual(self.sp.ids[-1], "x")

    def test_auto_song_is_not_logged_as_added_by_user_next_day(self):
        self.play("2026-12-25 12:00", "x")
        self.play("2026-12-26 12:00", "y")
        self.finalize("2026-12-26 03:00")
        self.finalize("2026-12-27 03:00")
        self.assertEqual([(a["track_id"], a["source"]) for a in sotd.load_additions_log()],
                         [("x", "auto"), ("y", "auto")])


class EmailTest(NightlyTestCase):
    def test_sections_in_order(self):
        for hour, tid in ((9, "p"), (10, "q"), (11, "r"), (12, "p"), (13, "old357")):
            self.play(f"2026-12-25 {hour:02}:00", tid)
        with mock.patch.object(sotd.random, "choices", lambda ranked, **k: [ranked[0]]):
            subject, text, html = self.finalize("2026-12-26 03:00")
        self.assertEqual(subject, "🎵 SotD: Added Song p by A & B")
        recent, added, candidates, listened = [
            text.index(h) for h in ("Before tonight", "Added tonight", "Top candidates",
                                    "Everything you listened to (4)")]
        self.assertTrue(recent < added < candidates < listened)
        self.assertEqual(re.findall(r"Song (\w+)", text[recent:added]),
                         ["old354", "old355", "old356", "old357"])
        self.assertEqual(re.findall(r"Song (\w+)", text[candidates:listened]), ["p", "r", "q"])
        self.assertIn("67% chance, 2 plays, chosen", text)  # 4 / (4 + 1 + 1)
        self.assertEqual(re.findall(r"Song (\w+)", text[listened:]), ["p", "q", "r", "old357"])
        self.assertIn("9:00 AM  Song p — A & B (x2)", text)
        self.assertIn("A &amp; B", html)

    def test_every_song_but_tonights_has_an_icon(self):
        self.play("2026-12-25 09:00", "p")
        self.play("2026-12-25 10:00", "old357")
        _, _, html = self.finalize("2026-12-26 03:00")
        tokens = self.tokens(html)
        self.assertEqual([t["track_id"] for t in tokens],
                         ["old354", "old355", "old356", "old357", "old357"])
        self.assertTrue(all(t["already_on_playlist"] for t in tokens))
        self.assertEqual({t["date"] for t in tokens}, {"2026-12-25"})
        self.assertEqual(html.count('alt="Add this song instead"'), 5)

    def test_no_icons_when_nothing_was_added(self):
        self.sp.items.append(("mine", "2026-12-25T20:00:00Z"))
        self.play("2026-12-25 09:00", "p")
        subject, text, html = self.finalize("2026-12-26 03:00")
        self.assertEqual(subject, "🎵 SotD: Added Song mine by A & B")
        self.assertIn("👤 Song mine", text)
        self.assertIn("Nothing added tonight", text)
        self.assertEqual(self.tokens(html), [])

    def test_no_icons_in_dry_run_or_without_secret(self):
        self.play("2026-12-25 09:00", "p")
        _, _, html = self.finalize("2026-12-26 03:00", dry_run=True)
        self.assertEqual(self.tokens(html), [])
        self.aws.get_parameter.side_effect = RuntimeError("denied")
        _, text, html = self.finalize("2026-12-26 03:00")
        self.assertEqual(self.tokens(html), [])
        self.assertIn("Added tonight", text)

    def test_liked_songs_come_first_and_others_are_backups(self):
        self.sp.liked = [("fav", "2026-12-26T06:00:00Z")]  # 1am, still Dec 25
        self.play("2026-12-25 09:00", "p")
        _, text, _ = self.finalize("2026-12-26 03:00")
        self.assertEqual(self.sp.ids[-1], "fav")
        self.assertIn("1. Song fav — A & B (100% chance, liked today, chosen)", text)
        self.assertIn("2. Song p — A & B (backup, 1 play)", text)


class ReplaceTest(NightlyTestCase):
    def setUp(self):
        super().setUp()
        self.play("2026-12-25 09:00", "auto")
        self.finalize("2026-12-26 03:00")
        self.assertEqual(self.sp.ids[-1], "auto")

    def test_replaces_and_next_email_says_so_once(self):
        self.replace("2026-12-26 09:00", "want")
        self.assertEqual(len(self.sp.ids), 359)
        self.assertEqual(self.sp.ids[-1], "want")

        self.play("2026-12-26 12:00", "next")
        _, text, html = self.finalize("2026-12-27 03:00")
        self.assertIn("You replaced Song auto — A & B with Song want — A & B.", text)
        self.assertIn("🔁 Song want — A & B  <-- replaced", text)
        self.assertRegex(html, r'<tr style="background:#fef3c7[^>]*>(?:(?!</tr>).)*Song want')
        self.assertNotIn("want", [a["track_id"] for a in sotd.load_additions_log()
                                  if a["source"] == "user"])

        self.play("2026-12-27 12:00", "later")
        _, text, _ = self.finalize("2026-12-28 03:00")
        self.assertNotIn("You replaced", text)
        self.assertIn("🔁 Song want — A & B\n", text)

    def test_replaces_in_place_after_more_songs_were_added(self):
        self.play("2026-12-26 12:00", "next")
        self.finalize("2026-12-27 03:00")
        self.replace("2026-12-27 09:00", "want")
        self.assertEqual(self.sp.ids[-2:], ["want", "next"])

    def test_second_click_replaces_the_first_choice(self):
        self.replace("2026-12-26 09:00", "want")
        self.replace("2026-12-26 09:05", "want")  # double click
        self.replace("2026-12-26 09:10", "better")
        self.assertEqual(self.sp.ids[-2:], ["old357", "better"])
        slot = sotd.load_additions_log()[-1]
        self.assertEqual(slot["original"]["track_id"], "auto")

    def test_retry_after_partial_failure(self):
        for step in ("add", "remove"):
            for choice in (f"new-{step}", "old357"):  # old357 is already next to it
                with self.subTest(step=step, choice=choice):
                    before = self.sp.ids[:-1]
                    self.sp.fail_next = step
                    with self.assertRaises(ConnectionError):
                        self.replace("2026-12-26 09:00", choice)
                    self.replace("2026-12-26 09:02", choice)
                    self.assertEqual(self.sp.ids, before + [choice])

    def test_earlier_copy_of_replaced_song_survives(self):
        self.sp.items[10] = ("auto", "2026-01-11T12:00:00Z")
        for ignore_positions in (False, True):
            with self.subTest(ignore_positions=ignore_positions):
                self.sp.ignore_positions = ignore_positions
                self.replace("2026-12-26 09:00", f"want{ignore_positions}")
                self.assertEqual(self.sp.ids[10], "auto")
                self.assertEqual(self.sp.ids[-1], f"want{ignore_positions}")
                self.assertEqual(len(self.sp.ids), 359)
                if not ignore_positions:  # put things back for the second pass
                    self.replace("2026-12-26 09:01", "auto")

    def test_song_deleted_by_hand_is_reported(self):
        self.sp.items.pop()
        with self.assertRaises(sotd.ReplacementFailed):
            self.replace("2026-12-26 09:00", "want")
        self.assertNotIn("want", self.sp.ids)
        _, text, _ = self.finalize("2026-12-27 03:00")
        self.assertIn("Couldn't add Song want — A & B instead: "
                      "Song auto is no longer on the playlist.", text)

    def run_queue(self, *requests, attempts=1):
        self.aws.receive_message.side_effect = [
            {"Messages": [{"Body": json.dumps(r), "ReceiptHandle": r["track_id"],
                           "Attributes": {"ApproximateReceiveCount": str(attempts)}}]}
            for r in requests] + [{}]
        with self.at("2026-12-26 09:00"), \
                mock.patch.object(sotd, "get_spotify_client", lambda: self.sp):
            sotd.process_replacements()
        return [c[1]["ReceiptHandle"] for c in self.aws.delete_message.call_args_list]

    def test_queue(self):
        done = self.run_queue(request_for("nope", "2026-01-01"), request_for("want"))
        self.assertEqual(done, ["nope", "want"])
        self.assertEqual(self.sp.ids[-1], "want")

    def test_queue_keeps_request_after_passing_failure(self):
        self.sp.fail_next = "add"
        emails = len(self.sent)
        self.assertEqual(self.run_queue(request_for("want")), [])
        self.sp.fail_next = "add"
        done = self.run_queue(request_for("want"), attempts=sotd.MAX_REPLACEMENT_ATTEMPTS)
        self.assertEqual(done, ["want"])
        self.assertEqual(len(self.sent), emails + 1)


class EndpointTest(unittest.TestCase):
    def setUp(self):
        self.aws = mock.Mock()
        self.aws.get_parameter.return_value = {"Parameter": {"Value": SECRET}}
        fake = types.SimpleNamespace(client=lambda name: self.aws)
        with mock.patch.dict(sys.modules, {"boto3": fake}):
            sys.modules.pop("handler", None)
            import handler
        self.handler = handler
        env = mock.patch.dict(os.environ, {"SECRET_PARAMETER": "s", "QUEUE_URL": "q"})
        env.start()
        self.addCleanup(env.stop)
        self.token = replace_links.make_token(
            SECRET, "default", "2026-12-25", "id1", "Tom's <b>Song</b>", "Björk")

    def call(self, method, token):
        event = {"requestContext": {"http": {"method": method}}}
        if method == "POST":
            event.update(isBase64Encoded=True,
                         body=base64.b64encode(urlencode({"t": token}).encode()).decode())
        else:
            event["queryStringParameters"] = {"t": token}
        return self.handler.handler(event, None)

    def test_opening_the_link_changes_nothing(self):
        for method in ("GET", "HEAD"):
            self.call(method, self.token)
        response = self.call("GET", self.token)
        self.assertEqual(response["statusCode"], 200)
        self.assertIn("Tom&#x27;s &lt;b&gt;Song&lt;/b&gt;", response["body"])
        self.assertIn("Björk", response["body"])
        self.aws.send_message.assert_not_called()

    def test_button_queues_the_request(self):
        self.assertEqual(self.call("POST", self.token)["statusCode"], 200)
        body = json.loads(self.aws.send_message.call_args[1]["MessageBody"])
        self.assertEqual((body["profile"], body["date"], body["track_id"]),
                         ("default", "2026-12-25", "id1"))

    def test_bad_tokens_are_refused(self):
        payload, signature = self.token.split(".")
        other = replace_links.make_token("other", "default", "2026-12-25", "id2", "n", "a")
        old = replace_links.make_token(
            SECRET, "default", "2026-12-25", "id1", "n", "a",
            now=datetime.now().timestamp() - timedelta(days=8).total_seconds())
        for token, status in [("", 400), ("x", 400), ("é.é", 400), (other, 400), (old, 410),
                              (payload + "A." + signature, 400), (payload + ".", 400)]:
            with self.subTest(token=token):
                self.assertEqual(self.call("POST", token)["statusCode"], status)
        self.aws.send_message.assert_not_called()

    def test_bundled_code_runs(self):
        import deploy
        with mock.patch.dict(sys.modules, {"boto3": types.SimpleNamespace()}):
            namespace = {}
            exec(compile(deploy.bundle_code(), "index.py", "exec"), namespace)
        self.assertIn("handler", namespace)


if __name__ == "__main__":
    unittest.main()
