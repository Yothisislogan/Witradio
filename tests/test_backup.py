"""Nightly backups: snapshots, hard links, safe database copies, retention, restore, alerts and the monitor check."""

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "mac"))
import backup as b  # noqa: E402

HAVE_RSYNC = shutil.which("rsync") is not None


class FakeAlerter:
    def __init__(self):
        self.sent, self.cleared = [], []

    def send(self, key, message, **kwargs):
        self.sent.append((key, message))
        return "sent"

    def clear(self, key, message, **kwargs):
        self.cleared.append((key, message))
        return "nothing open"


class RetentionTests(unittest.TestCase):
    def test_seven_nights_and_the_newest_of_each_week_before(self):
        nights = [f"2026-{m:02d}-{d:02d}" for m, d in [(10, 1), (10, 9), (10, 15), (10, 16), (11, 2), (11, 10),
                                                      (11, 20), (11, 22), (11, 23), (11, 24), (11, 25), (11, 26),
                                                      (11, 27), (11, 28)]]  # tonight counts, as in prune
        keep = b.keep_nights(nights, "2026-11-28", daily=7, weekly=3)
        self.assertEqual(sorted(keep), ["2026-11-02", "2026-11-10", "2026-11-20", "2026-11-22", "2026-11-23",
                                        "2026-11-24", "2026-11-25", "2026-11-26", "2026-11-27", "2026-11-28"])

    def test_destination_names(self):
        local = b.Destination("/srv/backups/")
        self.assertFalse(local.remote)
        self.assertEqual(local.url("halo", "2026-11-28", "voices"), "/srv/backups/halo/2026-11-28/voices")
        self.assertTrue(b.Destination("u1@box.example:witfm").remote)
        with self.assertRaises(b.BackupError):
            b.Destination("")


@unittest.skipUnless(HAVE_RSYNC, "rsync is required")
class BackupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.voices = self.root / "voices"
        (self.voices / "logan_cues").mkdir(parents=True)
        (self.voices / "count.wav").write_bytes(b"count reference")
        (self.voices / "logan_cues" / "halfway.wav").write_bytes(b"halfway")
        self.runtime = self.root / "runtime"
        (self.runtime / "producers" / "work").mkdir(parents=True)
        (self.runtime / "producers" / "work" / "scratch.wav").write_bytes(b"scratch")
        (self.runtime / "producers" / "office_hours").mkdir()
        (self.runtime / "producers" / "office_hours" / "reviews.jsonl").write_text('{"decision": "approved"}\n')
        self.live = sqlite3.connect(self.runtime / "producers" / "predictions.db")  # stays open, mid-write
        self.addCleanup(self.live.close)
        self.live.execute("PRAGMA journal_mode=WAL")
        self.live.execute("CREATE TABLE predictions (claim TEXT)")
        self.live.execute("INSERT INTO predictions VALUES ('The Cavaliers win.')")
        self.live.commit()
        self.dest = b.Destination(str(self.root / "dest"))
        self.sets = [b.BackupSet("voices", [self.voices]),
                     b.BackupSet("producer_state", [self.runtime / "producers"], exclude=["work/"]),
                     b.BackupSet("miles_tracks", [self.runtime / "producers" / "miles" / "tracks"], optional=True)]

    def backup(self, **keep):
        return b.Backup("halo", self.sets, self.dest, keep=keep or {"daily": 7, "weekly": 8})

    def night(self, day: str) -> Path:
        return self.root / "dest" / "halo" / day

    def test_a_night_copies_everything_and_databases_safely(self):
        report = self.backup().run(date(2026, 11, 27))
        self.assertTrue(report.ok, report.problems)
        self.assertEqual(report.sets, {"voices": "copied", "producer_state": "copied",
                                       "miles_tracks": "skipped: nothing there yet"})
        night = self.night("2026-11-27")
        self.assertEqual((night / "voices" / "logan_cues" / "halfway.wav").read_bytes(), b"halfway")
        self.assertFalse((night / "producer_state" / "work").exists())
        copy = night / "producer_state" / "predictions.db"
        self.assertEqual(sqlite3.connect(copy).execute("SELECT claim FROM predictions").fetchall(),
                         [("The Cavaliers win.",)])
        self.assertFalse(list((night / "producer_state").glob("*.db-wal")))
        marker = json.loads((night / ".complete").read_text())
        self.assertEqual((marker["role"], marker["night"], marker["previous"]), ("halo", "2026-11-27", None))

    def test_unchanged_files_are_hard_links_to_the_night_before(self):
        backup = self.backup()
        backup.run(date(2026, 11, 27))
        (self.voices / "dottie.wav").write_bytes(b"new voice")
        backup.run(date(2026, 11, 28))
        before, after = self.night("2026-11-27"), self.night("2026-11-28")
        self.assertEqual((before / "voices" / "count.wav").stat().st_ino, (after / "voices" / "count.wav").stat().st_ino)
        self.assertTrue((after / "voices" / "dottie.wav").exists())
        self.assertFalse((before / "voices" / "dottie.wav").exists())
        self.assertEqual(json.loads((after / ".complete").read_text())["previous"], "2026-11-27")
        self.assertEqual(backup.latest(), "2026-11-28")

    def test_old_nights_are_pruned_and_incomplete_ones_never_count(self):
        backup = self.backup(daily=2, weekly=1)
        pruned = {}
        for day in ("2026-11-10", "2026-11-20", "2026-11-26", "2026-11-27"):
            pruned[day] = backup.run(date.fromisoformat(day)).pruned
        self.assertEqual(pruned["2026-11-27"], ["2026-11-10"])  # two nights, plus the newest of the week before
        self.night("2026-11-25").mkdir()  # a run that died halfway: no marker
        report = backup.run(date(2026, 11, 28))
        self.assertEqual(sorted(report.pruned), ["2026-11-20", "2026-11-25"])
        self.assertEqual(backup.nights(), ["2026-11-26", "2026-11-27", "2026-11-28"])
        self.assertTrue((self.night("2026-11-27") / "voices" / "count.wav").exists())

    def test_a_missing_set_fails_the_night_and_raises_an_alert(self):
        station = SimpleNamespace(runtime_dir=self.runtime, library_dir=self.root / "library",
                                  catalog_db_path=self.root / "catalog.db", home_dir=self.root / "home",
                                  output_dir=self.root / "out", call_sign="WIT-FM Next")
        config = {"keep": {"daily": 7, "weekly": 8},
                  "roles": {"server": {"catalog": {"paths": ["{catalog}"]}, "library": {"paths": ["{library}"]}}}}
        alerter = FakeAlerter()
        report = b.run_with_alerts("server", station, config, self.dest, today=date(2026, 11, 28), alerter=alerter)
        self.assertFalse(report.ok)
        self.assertEqual(alerter.sent[0][0], "backup_server")
        self.assertIn("catalog", alerter.sent[0][1])
        self.assertFalse(b.Backup("server", [], self.dest).complete("2026-11-28"))
        status = json.loads((self.runtime / "backup" / "server.json").read_text())
        self.assertFalse(status["ok"])

        with sqlite3.connect(station.catalog_db_path) as db:
            db.execute("CREATE TABLE works (title TEXT)")
        (self.root / "library" / "air").mkdir(parents=True)
        (self.root / "library" / "air" / "bach.flac").write_bytes(b"flac")
        report = b.run_with_alerts("server", station, config, self.dest, today=date(2026, 11, 28), alerter=alerter)
        self.assertTrue(report.ok, report.problems)
        self.assertEqual(alerter.cleared[0][0], "backup_server")
        self.assertTrue((self.root / "dest" / "server" / "2026-11-28" / "catalog" / "catalog.db").exists())
        self.assertTrue((self.root / "dest" / "server" / "2026-11-28" / "library" / "air" / "bach.flac").exists())

    def test_restore_and_freshness(self):
        backup = self.backup()
        backup.run(date(2026, 11, 27))
        out = backup.restore("voices", self.root / "restored")
        self.assertEqual((out / "count.wav").read_bytes(), b"count reference")
        with self.assertRaises(b.BackupError):
            backup.restore("nothing", self.root / "x")
        self.assertEqual(b.freshness(self.dest, ["halo", "server"], today=date(2026, 11, 28)),
                         {"halo": "2026-11-27", "server": None})
        self.assertEqual(b.freshness(self.dest, ["halo"], today=date(2026, 11, 29)), {"halo": None})

    def test_the_monitor_checks_hourly(self):
        import playout_monitor

        self.backup().run(date(2026, 11, 28))
        station = SimpleNamespace(runtime_dir=self.runtime, call_sign="WIT-FM Next",
                                  stream=SimpleNamespace(mount="/next"))
        monitor = playout_monitor.Monitor(station, alerter=FakeAlerter(), sample_audio=False)
        now = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
        with patch.dict(os.environ, {"WRIT_BACKUP_DEST": str(self.root / "dest"), "WRIT_BACKUP_CHECK_ROLES": "halo"}):
            self.assertEqual(monitor.backups(now), {"halo": "2026-11-28"})
            shutil.rmtree(self.root / "dest")
            self.assertEqual(monitor.backups(now.replace(minute=30)), {"halo": "2026-11-28"})  # cached for the hour
            self.assertEqual(monitor.backups(now.replace(hour=13, minute=1)), {"halo": None})
        with patch.dict(os.environ, {"WRIT_BACKUP_DEST": ""}):
            self.assertIsNone(monitor.backups(now))


if __name__ == "__main__":
    unittest.main()
