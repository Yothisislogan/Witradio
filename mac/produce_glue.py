"""Station glue on the Halo: IDs over each show's sonic logo, and the handoffs between shows.

The show bible: "The hosts know each other. Scripted handoffs and monthly
crossovers turn eight shows into one station people stay tuned to." And:
"One ID voice across all shows ... One three-note motif, re-orchestrated per
show."

- IDs: for every show, each line in config/station_glue.yaml in the station
  voice, after that show's version of the sonic logo (mac/sonic_logo.py),
  written to buffer/ids/<show_id>/. Remade only when the lines change.
- Handoffs: for each boundary in config/station_glue.yaml coming up in the
  next 20 hours, the two hosts' bit, written from facts (show names, the
  time, tonight's story, the day's cleared closes) and voiced, to
  buffer/handoffs/<boundary>.flac. One that needs the day's closes waits
  until 30 minutes before air. The playout plays it in the outgoing show's
  last minute (mac/playout_director.py).
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import hashlib  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
import shutil  # noqa: E402
import tempfile  # noqa: E402
from datetime import datetime, timedelta  # noqa: E402
from functools import lru_cache  # noqa: E402
from typing import Any  # noqa: E402

import audio_tools as at  # noqa: E402
import sonic_logo  # noqa: E402
from producers import TALK_LUFS, Airing, Producer, Result, single, upcoming_airings  # noqa: E402
from script_writer import Segment  # noqa: E402
from voices import Line, VoiceScript  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = PROJECT_ROOT / "config" / "station_glue.yaml"
FRESH_FACTS = {"market_closes": timedelta(minutes=30)}  # facts that only exist close to air
BRIEF = ("A station handoff, about 45 seconds: {from_show} is ending and {to_show} is starting. The bit: {bit} "
         "Warm, quick and in character. The last line welcomes listeners to {to_show}. Use only FACTS for "
         "anything factual.")


@lru_cache(maxsize=4)
def _load(path: str, mtime: float) -> dict:
    import yaml

    return yaml.safe_load(Path(path).read_text()) or {}


def load_config() -> dict:
    path = Path(os.environ.get("WRIT_GLUE_CONFIG") or CONFIG_PATH)
    try:
        return _load(str(path), path.stat().st_mtime)
    except FileNotFoundError:
        return {}


def short_name(name: str) -> str:
    """How an ID names a show: "Classical: Day Shift" is "Day Shift", "The Market: Opening Bell" is "The Market"."""
    if name.startswith("Classical: "):
        return name[len("Classical: "):]
    return name.split(":", 1)[0].strip()


def handoff_spec(from_show: str, to_show: str, config: dict | None = None) -> dict | None:
    config = load_config() if config is None else config
    for spec in config.get("handoffs") or []:
        if from_show in (spec.get("from") or []) and to_show in (spec.get("to") or []):
            return spec
    return None


def reserve_for(schedule, show_id: str, end: datetime) -> float:
    """Seconds a show that fills to the end of its slot should leave for the handoff after it."""
    try:
        following = schedule.resolve(end).show_id
    except Exception:  # an odd schedule shouldn't stop a show
        return 0.0
    config = load_config()
    return float(config.get("handoff_seconds", 60)) if handoff_spec(show_id, following, config) else 0.0


class GlueProducer(Producer):
    program = "glue"
    lead_hours = 20.0

    def __init__(self, ctx):
        super().__init__(ctx)
        self.root = ctx.state_dir / "glue"

    @property
    def config(self) -> dict:
        return load_config()

    # ── IDs ──

    def id_lines(self) -> list[str]:
        ids = self.config.get("ids") or {}
        lines = list(ids.get("lines") or [])
        disclosure = ids.get("disclosure") or {}
        if disclosure.get("approved") and disclosure.get("line"):
            lines.append(disclosure["line"])
        return lines

    def id_plan(self) -> dict[str, tuple[str, str, list[str]]]:
        """show id -> (logo version, the show's name, the lines with {show} filled in)."""
        plan = {"station": ("mallet", "WIT-FM", [l for l in self.id_lines() if "{show}" not in l])}
        for show_id, show in self.ctx.schedule.shows.items():
            name = short_name(show.name)
            plan[show_id] = (sonic_logo.variant_for(show.host), name,
                             [l.replace("{show}", name) for l in self.id_lines()])
        return plan

    def ids(self) -> Result:
        folder = self.root_for(True) / "ids"
        plan = self.id_plan()
        version = hashlib.sha1(json.dumps(plan, sort_keys=True).encode()).hexdigest()
        result = Result("station", "ids", "done", folder=folder)
        stamp = folder / ".version"
        if stamp.exists() and stamp.read_text() == version:
            return result
        made: dict[tuple[str, str], Path] = {}  # the four Miles shows share one ID: make it once, copy it
        for show_id, (variant, name, lines) in plan.items():
            target = folder / show_id
            target.mkdir(parents=True, exist_ok=True)
            for old in target.glob("*.flac"):
                old.unlink()
                old.with_suffix(".json").unlink(missing_ok=True)
            for i, text in enumerate(lines):
                dest = target / f"{i:02d}.flac"
                try:
                    twin = made.get((variant, text))
                    if twin is not None:
                        shutil.copyfile(twin.with_suffix(".json"), dest.with_suffix(".json"))
                        shutil.copyfile(twin, dest)
                    else:
                        made[(variant, text)] = self.render_id(variant, text, dest, name)
                    result.segments.append(f"{show_id}/{i:02d}")
                except Exception as exc:  # one bad line shouldn't stop the rest
                    result.problems.append(f"id {show_id} {i}: {exc}")
        if not result.problems:
            stamp.write_text(version)
        else:
            result.status = "partial"
        return result

    def logo(self, variant: str) -> Path:
        """This version of the sonic logo, a little under the voice, made once."""
        path = self.root / "logos" / f"{variant}.wav"
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix="glue-logo-") as tmp:
                raw = sonic_logo.render(variant, Path(tmp) / "raw.wav")
                at.normalize(raw, Path(tmp) / "level.wav", TALK_LUFS - 3).replace(path)
        return path

    def render_id(self, variant: str, text: str, dest: Path, show: str) -> Path:
        with tempfile.TemporaryDirectory(prefix="glue-id-") as tmp:
            work = Path(tmp)
            logo = self.logo(variant)
            voice = work / "voice.wav"
            self.ctx.renderer.render(single("station", text, "glue:id"), voice, target_lufs=TALK_LUFS)
            joined = at.concat([logo, voice], work / "joined.wav", [0, 150])
            hidden = dest.with_name(f".{dest.name}.partial.flac")
            at.normalize(joined, hidden, TALK_LUFS)
            dest.with_suffix(".json").write_text(json.dumps({
                "title": "WIT-FM", "artist": "", "credit": "", "license": "generated", "kind": "id",
                "text": text, "logo": variant, "show": show}, indent=1))
            hidden.replace(dest)
        return dest

    # ── handoffs ──

    def boundaries(self, now: datetime) -> list[tuple[Airing, Airing, dict]]:
        airings = upcoming_airings(self.ctx.schedule, now, self.lead_hours)
        found = []
        for before, after in zip(airings, airings[1:]):
            if after.start <= now or after.start - now > timedelta(hours=self.lead_hours):
                continue
            spec = handoff_spec(before.show_id, after.show_id, self.config)
            if spec is not None:
                found.append((before, after, spec))
        return found

    def handoffs(self, now: datetime) -> list[Result]:
        folder = self.root_for(True) / "handoffs"
        results = []
        for before, after, spec in self.boundaries(now):
            dest = folder / f"{after.slot}.flac"
            if dest.exists():
                continue
            fresh = min((FRESH_FACTS.get(f, timedelta(days=1)) for f in spec.get("facts") or []),
                        default=timedelta(days=1))
            if after.start - now > fresh:
                continue  # the facts it needs aren't out yet
            result = Result(f"{before.show_id}>{after.show_id}", after.slot, "done", folder=folder)
            try:
                result.problems += self.render_handoff(spec, before, after, dest)
                result.segments.append(dest.name)
            except Exception as exc:  # the playout simply goes without it
                result.status = "failed"
                result.problems.append(repr(exc))
            results.append(result)
        return results

    def facts(self, spec: dict, before: Airing, after: Airing) -> list[str]:
        to_show = self.ctx.schedule.shows[after.show_id]
        facts = [f"Ending now: {before.title}.", f"Starting now: {after.title}.",
                 f"The time: {after.start:%-I:%M %p} Eastern."]
        if to_show.description:
            facts.append(f"About {after.title}: {to_show.description}")
        for name in spec.get("facts") or []:
            if name == "market_closes":
                facts += self.market_closes(after)
            elif name in ("early_story", "late_story"):
                seating = name.split("_")[0]
                airing = next((a for a in (after, before) if a.params.get("seating") == seating), None)
                facts += self.story(airing) if airing else []
        return facts

    def market_closes(self, airing: Airing) -> list[str]:
        """Today's closes from the providers cleared for air, and nothing else."""
        try:
            build = self.ctx.services.get("market_facts")
            if build is not None:
                sheet = build("closing_tape", airing.start.date())
            else:
                import market_feed

                config = self.ctx.feeds_config.get("markets") or {}
                sheet = market_feed.build_facts("closing_tape", market_feed.providers_from_env(config), config,
                                                today=airing.start.date())
        except Exception:  # no closes, no numbers: the bit still works without them
            return []
        return [f"{heading}: {line}" for heading, lines in sheet.sections.items() if sheet.cleared_for(heading)
                for line in lines]

    def story(self, airing: Airing) -> list[str]:
        try:
            plan = json.loads((self.ctx.state_dir / "bedtime" / "airings" / f"{airing.show_id}_{airing.slot}.json")
                              .read_text())
        except (OSError, json.JSONDecodeError):
            return []
        meta = plan.get("reading", {}).get("meta", {})
        if not meta:
            return []
        return [f"Tonight's story: {meta.get('title')}, by {meta.get('author')}."]

    def render_handoff(self, spec: dict, before: Airing, after: Airing, dest: Path) -> list[str]:
        config = self.config
        names = config.get("hosts") or {}
        speakers = list(spec.get("speakers") or [])
        segment = Segment(
            id=f"glue/handoff/{after.slot}", speakers=speakers, seconds=45,
            brief=BRIEF.format(from_show=before.title, to_show=after.title, bit=spec.get("bit", "")),
            facts="\n".join(self.facts(spec, before, after)),
            allow_names=list(names.values()) + [before.title, after.title, "WIT-FM", "His Lordship", "Lordship",
                                                "Monster Mix", "Night", "Sir Reginald"])
        fallback = VoiceScript(segment=segment.id, lines=[Line(speaker=s, text=t) for s, t in spec.get("fallback") or []])
        quiet = any(a.program == "bedtime" for a in (before, after))
        lufs = TALK_LUFS - 2 if quiet else TALK_LUFS  # Bedtime sits lower than daytime
        dest.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="glue-handoff-") as tmp:
            out = Path(tmp) / "handoff.wav"
            written, path, problems = self.talk(segment, out, template=(lambda: fallback) if fallback.lines else None,
                                                lufs=lufs)
            if path is None:
                raise RuntimeError("; ".join(problems) or "no handoff")
            script = out.with_suffix(".script.json")
            if script.exists():
                keep = self.root / "scripts" / f"{after.slot}.json"
                keep.parent.mkdir(parents=True, exist_ok=True)
                script.replace(keep)
            hidden = dest.with_name(f".{dest.name}.partial.flac")
            at.normalize(path, hidden, lufs)
            dest.with_suffix(".json").write_text(json.dumps({
                "title": f"{before.title} to {after.title}", "artist": " and ".join(names.get(s, s) for s in speakers),
                "credit": "", "license": "generated", "kind": "handoff", "from": before.show_id,
                "to": after.show_id}, indent=1))
            hidden.replace(dest)
        return problems

    def produce_due(self, now: datetime | None = None) -> list[Result]:
        now = self.ctx.schedule.to_wall(now) if now else self.ctx.schedule.now()
        return [self.ids()] + self.handoffs(now)
