"""Station glue: the sonic logo, station IDs, handoffs and how the playout plays them."""

import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "mac"))  # flat, the way the modules import each other
sys.path.insert(0, str(Path(__file__).resolve().parent))
import audio_tools as at  # noqa: E402
import buffer_sync  # noqa: E402
import produce_glue  # noqa: E402
import sonic_logo  # noqa: E402
from feeds import FactSheet, Source  # noqa: E402
from llm_client import LLMClient  # noqa: E402
from playout_director import Director  # noqa: E402
from producers import Context  # noqa: E402
from schedule import load_schedule  # noqa: E402
from script_writer import ScriptWriter  # noqa: E402
from test_producers import FakeLLM, voices_config  # noqa: E402
from voices import Renderer  # noqa: E402

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None

HAVE_TOOLS = shutil.which("ffmpeg") is not None and np is not None
SCHEDULE = PROJECT_ROOT / "config" / "wit_next_schedule.yaml"
ET = ZoneInfo("America/New_York")


@unittest.skipUnless(np is not None, "numpy is required")
class SonicLogoTests(unittest.TestCase):
    def test_every_show_plays_the_same_three_notes(self):
        onsets = {"organ": (0.0, 0.32, 0.64), "78": (0.15, 0.4, 0.65), "synth": (0.0, 0.22, 0.44),
                  "air_horn": (0.0, 0.28, 0.56), "ticker_bell": (0.3, 0.5, 0.7), "stopwatch": (0.12, 0.26, 0.4),
                  "school_bell": (0.0, 0.25, 0.5), "music_box": (0.0, 0.38, 0.76), "mallet": (0.0, 0.2, 0.4)}
        self.assertEqual(set(onsets), set(sonic_logo.VARIANTS))
        for variant, times in onsets.items():
            signal = np.asarray(sonic_logo.VARIANTS[variant](), dtype=float)
            pitches = []
            for t in times:
                i = int((t + 0.03) * sonic_logo.RATE)
                spectrum = np.abs(np.fft.rfft(signal[i:i + 4096] * np.hanning(4096)))
                freqs = np.fft.rfftfreq(4096, 1 / sonic_logo.RATE)
                band = (freqs > 80) & (freqs < 8000)
                pitches.append(12 * np.log2(freqs[band][np.argmax(spectrum[band])] / 440) + 69)
            steps = [round(p - pitches[0]) for p in pitches]
            self.assertEqual(steps, [0, 7, 4], variant)  # G, up a fifth, down a third, in any octave

    def test_each_host_has_their_version(self):
        self.assertEqual(sonic_logo.variant_for("count"), "organ")
        self.assertEqual(sonic_logo.variant_for("hushworth"), "music_box")
        self.assertEqual(sonic_logo.variant_for("ying_yang"), "air_horn")
        self.assertEqual(sonic_logo.variant_for("someone_new"), "mallet")
        with tempfile.TemporaryDirectory() as tmp:
            path = sonic_logo.render("stopwatch", Path(tmp) / "logo.wav")
            self.assertLess(at.duration(path), 2.0)
        self.assertEqual(produce_glue.short_name("Classical: Day Shift"), "Day Shift")
        self.assertEqual(produce_glue.short_name("The Market: Opening Bell"), "The Market")
        self.assertEqual(produce_glue.short_name("Nocturne"), "Nocturne")


@unittest.skipUnless(HAVE_TOOLS, "ffmpeg and numpy are required")
class GlueProducerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = self.root / "glue.yaml"
        self.config.write_text((PROJECT_ROOT / "config" / "station_glue.yaml").read_text())
        env = patch.dict(os.environ, {"WRIT_GLUE_CONFIG": str(self.config)})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("WRIT_REHEARSE", None)
        self.llm = FakeLLM()
        threading.Thread(target=self.llm.serve_forever, daemon=True).start()
        self.addCleanup(self.llm.server_close)
        self.addCleanup(self.llm.shutdown)
        renderer = Renderer.from_config(voices_config(self.root), self.root / "none.yaml")
        self.ctx = Context(
            schedule=load_schedule(SCHEDULE), renderer=renderer,
            writer=ScriptWriter.for_renderer(LLMClient(base_url=self.llm.base, retries=0), renderer, attempts=2),
            buffer_dir=self.root / "buffer", rehearsal_dir=self.root / "rehearsal", work_dir=self.root / "work",
            state_dir=self.root / "state", log=lambda m: None, services={"market_facts": self.closes})
        self.glue = produce_glue.GlueProducer(self.ctx)
        self.briefs = []
        real = self.ctx.writer.write

        def spy(segment):
            self.briefs.append(segment)
            return real(segment)

        self.ctx.writer.write = spy

    def closes(self, fmt, day):
        sheet = FactSheet("markets/closing_tape", "2026-11-30T21:00:00+00:00")
        sheet.add("THE TAPE", "S&P 500 closed at 6,712.34.", Source("fred_third_party", False))
        sheet.add("TREASURY YIELDS", "Treasury yields: 10-year 4.12%.", Source("treasury", True))
        return sheet

    def test_ids_for_every_show_made_once_until_the_lines_change(self):
        shows = self.ctx.schedule.shows
        keep = {k: shows[k] for k in ("nocturne", "classical_day_shift", "miles_dawn", "miles_lunch_walk")}
        patcher = patch.object(self.ctx.schedule, "shows", keep)  # a few shows keep the test quick
        patcher.start()
        self.addCleanup(patcher.stop)
        first = self.glue.ids()
        self.assertEqual(first.status, "done")
        ids = self.ctx.buffer_dir / "ids"
        nocturne = sorted(p.name for p in (ids / "nocturne").glob("*.flac"))
        self.assertEqual(nocturne, ["00.flac", "01.flac"])
        meta = json.loads((ids / "nocturne" / "01.json").read_text())
        self.assertEqual((meta["kind"], meta["text"], meta["logo"]), ("id", "WIT-FM. Nocturne.", "organ"))
        day_shift = json.loads((ids / "classical_day_shift" / "01.json").read_text())
        self.assertEqual(day_shift["text"], "WIT-FM. Day Shift.")
        self.assertEqual([p.name for p in (ids / "station").glob("*.flac")], ["00.flac"])  # no {show} line there
        lunch = json.loads((ids / "miles_lunch_walk" / "01.json").read_text())
        self.assertEqual((lunch["text"], lunch["logo"]), ("WIT-FM. Miles with Logan.", "stopwatch"))
        self.assertEqual(len([s for s in first.segments if s.startswith("miles_")]), 4)  # made once, copied
        self.assertEqual(self.glue.ids().segments, [])  # nothing changed, nothing remade
        self.assertNotIn("technically people", json.dumps(meta))

        self.config.write_text(self.config.read_text().replace("approved: false", "approved: true"))
        rebuilt = self.glue.ids()
        self.assertTrue(rebuilt.segments)
        texts = [json.loads(p.read_text())["text"] for p in sorted((ids / "station").glob("*.json"))]
        self.assertEqual(texts, ["This is WIT-FM.",
                                 "WIT-FM. Old records, new music, and hosts who aren't technically people."])

    def test_handoffs_are_written_ahead_with_the_bibles_bit(self):
        now = datetime(2026, 11, 30, 2, 0)  # Monday, 2 AM
        results = self.glue.handoffs(now)
        made = {r.slot: r for r in results}
        self.assertIn("2026-11-30_0500", made)  # the Count to Logan
        self.assertIn("2026-11-30_0900", made)  # Wit to Dottie
        self.assertNotIn("2026-11-30_1700", made)  # the closes aren't out yet
        folder = self.ctx.buffer_dir / "handoffs"
        meta = json.loads((folder / "2026-11-30_0500.json").read_text())
        self.assertEqual((meta["from"], meta["to"], meta["kind"]), ("nocturne", "miles_dawn", "handoff"))
        self.assertEqual(meta["artist"], "Count Ambrose Vale and Logan")
        dawn = next(s for s in self.briefs if s.id == "glue/handoff/2026-11-30_0500")
        self.assertEqual(dawn.speakers, ["count", "logan"])
        self.assertIn("cape on the treadmill", dawn.brief)
        self.assertIn("Starting now: Miles with Logan: Dawn Miles.", dawn.facts)
        self.assertEqual(self.glue.handoffs(now), [])  # already made

    def test_the_five_oclock_handoff_waits_for_the_closes_and_uses_cleared_ones(self):
        self.assertFalse([r for r in self.glue.handoffs(datetime(2026, 11, 30, 16, 20)) if r.slot.endswith("1700")])
        made = [r for r in self.glue.handoffs(datetime(2026, 11, 30, 16, 35)) if r.slot.endswith("1700")]
        self.assertEqual(len(made), 1)
        brief = next(s for s in self.briefs if s.id.endswith("2026-11-30_1700"))
        self.assertEqual(brief.speakers, ["dottie", "ying", "yang"])
        self.assertIn("Treasury yields: 10-year 4.12%.", brief.facts)
        self.assertNotIn("6,712.34", brief.facts)  # the S&P via FRED isn't cleared for air

    def test_tonights_story_and_a_plain_fallback(self):
        plans = self.ctx.state_dir / "bedtime" / "airings"
        plans.mkdir(parents=True)
        (plans / "bedtime_early_2026-11-30_1930.json").write_text(json.dumps(
            {"reading": {"meta": {"title": "Just So Stories", "author": "Rudyard Kipling"}}}))
        self.llm.invent = True  # every script fails the fact check
        results = self.glue.handoffs(datetime(2026, 11, 30, 18, 0))
        story = next(r for r in results if r.slot == "2026-11-30_1930")
        self.assertTrue(any("plain template" in p for p in story.problems))
        brief = next(s for s in self.briefs if s.id.endswith("2026-11-30_1930"))
        self.assertIn("Tonight's story: Just So Stories, by Rudyard Kipling.", brief.facts)
        script = json.loads((self.ctx.state_dir / "glue" / "scripts" / "2026-11-30_1930.json").read_text())
        self.assertEqual([l["text"] for l in script["lines"]],
                         ["Sir Reginald? Could we have a story?", "Only if you lie down first. Lights low. Blanket up."])

    def test_shows_that_fill_their_slot_leave_the_handoff_minute(self):
        schedule = self.ctx.schedule
        self.assertEqual(produce_glue.reserve_for(schedule, "miles_dawn", datetime(2026, 11, 30, 7, 0)), 60.0)
        self.assertEqual(produce_glue.reserve_for(schedule, "bedtime_late", datetime(2026, 11, 30, 23, 0)), 60.0)
        self.assertEqual(produce_glue.reserve_for(schedule, "office_hours", datetime(2026, 11, 30, 19, 0)), 0.0)


@unittest.skipUnless(HAVE_TOOLS, "ffmpeg and numpy are required")
class DirectorGlueTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        out = self.root / "out"
        self.station = SimpleNamespace(id="wit-next", call_sign="WIT-FM Next", output_dir=out,
                                       runtime_dir=out / "runtime", library_dir=out / "library",
                                       now_playing_file=out / "now_playing.json", stream=SimpleNamespace(mount="/next"))
        self.schedule = load_schedule(SCHEDULE)
        self.buffer = out / "buffer"
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for name in ("WRIT_SAFE_DIR", "WRIT_IDS_DIR"):
            os.environ.pop(name, None)

    def director(self) -> Director:
        return Director(self.station, schedule=self.schedule, catalog_path=self.root / "none.db")

    def segment(self, show: str, slot: str, name: str, seconds: float) -> Path:
        path = self.buffer / show / slot / f"{name}.flac"
        at.tone(path, seconds, 330)
        return path

    def handoff(self, slot: str, from_show: str, to_show: str, seconds: float = 6) -> Path:
        path = self.buffer / "handoffs" / f"{slot}.flac"
        at.tone(path, seconds, 520)
        path.with_suffix(".json").write_text(json.dumps({"from": from_show, "to": to_show, "kind": "handoff",
                                                         "title": "Monster Mix to The Market", "artist": "Wit and Dottie Sterling"}))
        return path

    def test_the_handoff_takes_the_outgoing_shows_last_minute(self):
        self.segment("monster_mix", "2026-11-30_0700", "00_track", 20)
        self.segment("market_opening_bell", "2026-11-30_0900", "00_open", 20)
        self.handoff("2026-11-30_0900", "monster_mix", "market_opening_bell")
        director = self.director()
        early = director.next_item(datetime(2026, 11, 30, 8, 59, 0, tzinfo=ET))
        self.assertEqual(early.kind, "buffer")  # still Monster Mix
        handoff = director.next_item(datetime(2026, 11, 30, 8, 59, 54, tzinfo=ET))
        self.assertEqual((handoff.kind, handoff.show_id, handoff.artist), ("handoff", "monster_mix", "Wit and Dottie Sterling"))
        after = director.next_item(datetime(2026, 11, 30, 9, 0, 1, tzinfo=ET))
        self.assertEqual((after.kind, after.show_id), ("buffer", "market_opening_bell"))
        again = director.next_item(datetime(2026, 11, 30, 9, 0, 30, tzinfo=ET))
        self.assertNotEqual(again.kind, "handoff")  # once only

    def test_an_overrun_still_gets_its_handoff_just_after_the_boundary(self):
        self.segment("monster_mix", "2026-11-30_0700", "00_track", 20)
        self.segment("market_opening_bell", "2026-11-30_0900", "00_open", 20)
        self.handoff("2026-11-30_0900", "monster_mix", "market_opening_bell")
        late = self.director().next_item(datetime(2026, 11, 30, 9, 0, 40, tzinfo=ET))
        self.assertEqual(late.kind, "handoff")

    def test_no_handoff_into_a_show_that_isnt_on_air(self):
        self.segment("monster_mix", "2026-11-30_0700", "00_track", 20)
        self.handoff("2026-11-30_0900", "monster_mix", "market_opening_bell")  # nothing made for the Market
        item = self.director().next_item(datetime(2026, 11, 30, 8, 59, 54, tzinfo=ET))
        self.assertNotEqual(item.kind, "handoff")

    def test_ids_use_the_shows_own_logo(self):
        at.tone(self.buffer / "ids" / "monster_mix" / "00.flac", 2, 700)
        at.tone(self.buffer / "ids" / "station" / "00.flac", 2, 800)
        director = self.director()
        state = {}
        own = director._station_id(state, {"show_id": "monster_mix", "show_title": "Monster Mix", "host": "wit"})
        self.assertIn("/ids/monster_mix/", own.path)
        other = director._station_id(state, {"show_id": "office_hours", "show_title": "Office Hours", "host": ""})
        self.assertIn("/ids/station/", other.path)

    def test_prune_drops_old_handoffs_and_keeps_ids(self):
        self.handoff("2026-11-20_0900", "monster_mix", "market_opening_bell")
        self.handoff("2026-11-30_0900", "monster_mix", "market_opening_bell")
        at.tone(self.buffer / "ids" / "station" / "00.flac", 1, 800)
        removed = buffer_sync.prune(self.buffer, 3, now=datetime(2026, 11, 30, 12, 0))
        self.assertIn(self.buffer / "handoffs" / "2026-11-20_0900.flac", removed)
        self.assertTrue((self.buffer / "handoffs" / "2026-11-30_0900.flac").exists())
        self.assertTrue((self.buffer / "ids" / "station" / "00.flac").exists())


if __name__ == "__main__":
    unittest.main()
