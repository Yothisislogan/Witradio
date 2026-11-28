#!/usr/bin/env python3
"""Nightly backups, off the machine that makes them (development plan, risk 8).

Each run makes a dated snapshot at WRIT_BACKUP_DEST, one folder per night:

    <dest>/<role>/2026-11-28/<set>/...

Files that haven't changed since the last snapshot are hard links to it
(rsync --link-dest), so every night looks like a full copy but costs only
what changed. SQLite databases are copied with SQLite's own backup, so a
database the station is writing to is never copied half-written. A night
counts once its .complete marker is written. Old nights are pruned with
rsync alone (protect what to keep, delete the rest), so the destination can
be a plain storage box with no shell. Only rsync and ssh are needed.

A failed run sends an alert (mac/alerts.py) and exits non-zero; the next
good one clears it. `check` says when a role's newest backup is too old, and
the playout monitor runs it hourly when WRIT_BACKUP_DEST is set.

    python3 mac/backup.py run --role halo
    python3 mac/backup.py list --role server
    python3 mac/backup.py restore catalog --role server --to ~/restore
    python3 mac/backup.py check
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent))

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = PROJECT_ROOT / "config" / "backup.yaml"
NIGHT = re.compile(r"^\d{4}-\d{2}-\d{2}$")
SQLITE_SUFFIXES = (".db", ".sqlite", ".sqlite3")
SQLITE_EXCLUDES = ["*.db", "*.db-wal", "*.db-shm", "*.db-journal", "*.sqlite", "*.sqlite-wal", "*.sqlite-shm",
                   "*.sqlite3", "*.sqlite3-wal", "*.sqlite3-shm", ".*.tmp", "*.partial*"]
MARKER = ".complete"


class BackupError(RuntimeError):
    pass


def load_config(path: Path | None = None) -> dict:
    import yaml

    return yaml.safe_load((path or Path(os.environ.get("WRIT_BACKUP_CONFIG") or CONFIG_PATH)).read_text()) or {}


def placeholders(station) -> dict[str, str]:
    home = Path.home() / ".writ"
    return {
        "voices": str(Path(os.environ.get("WRIT_VOICES_DIR") or home / "voices").expanduser()),
        "office_hours": str(Path(os.environ.get("WRIT_OFFICE_HOURS_DIR") or home / "office_hours").expanduser()),
        "runtime": str(station.runtime_dir), "library": str(station.library_dir),
        "catalog": str(station.catalog_db_path), "home": str(station.home_dir), "output": str(station.output_dir),
    }


@dataclass
class BackupSet:
    name: str
    paths: list[Path]
    exclude: list[str] = field(default_factory=list)
    why: str = ""
    optional: bool = False


def load_sets(role: str, values: dict[str, str], config: dict) -> list[BackupSet]:
    roles = config.get("roles") or {}
    if role not in roles:
        raise BackupError(f"no role {role!r} in config/backup.yaml (have: {', '.join(roles)})")
    return [BackupSet(name=name, paths=[Path(p.format(**values)).expanduser() for p in spec.get("paths") or []],
                      exclude=list(spec.get("exclude") or []), why=str(spec.get("why") or ""),
                      optional=bool(spec.get("optional"))) for name, spec in roles[role].items()]


def is_sqlite(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            return handle.read(16) == b"SQLite format 3\x00"
    except OSError:
        return False


def copy_sqlite(source: Path, dest: Path) -> Path:
    """A consistent copy of a database that may be in use, through SQLite's backup."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(source), timeout=60)) as src, closing(sqlite3.connect(str(dest))) as out:
        src.backup(out)
        out.execute("PRAGMA journal_mode=DELETE")  # one self-contained file, whatever mode the original uses
    return dest


def keep_nights(nights: Sequence[str], today: str, daily: int, weekly: int) -> set[str]:
    """The last `daily` nights, plus the newest night of each of the `weekly` weeks before them."""
    newest_first = sorted(nights, reverse=True)
    keep = set(newest_first[:daily])
    weeks: dict[tuple[int, int], str] = {}
    for night in newest_first[daily:]:
        weeks.setdefault(tuple(date.fromisoformat(night).isocalendar()[:2]), night)
    keep |= set(sorted(weeks.values(), reverse=True)[:weekly])
    keep.add(today)
    return keep


class Destination:
    """Where snapshots go: a folder, or user@host:/path over SSH. Only rsync talks to it."""

    def __init__(self, target: str, *, ssh: str = "", rsync: str = "rsync", timeout: int = 6 * 3600):
        if not target:
            raise BackupError("no backup destination: set WRIT_BACKUP_DEST")
        self.target = target.rstrip("/")
        self.ssh, self.rsync_bin, self.timeout = ssh, rsync, timeout

    @classmethod
    def from_env(cls) -> "Destination":
        return cls(os.environ.get("WRIT_BACKUP_DEST", "").strip(), ssh=os.environ.get("WRIT_BACKUP_SSH", ""))

    @property
    def remote(self) -> bool:
        head = self.target.split("/", 1)[0]
        return ":" in head

    def url(self, *parts: str) -> str:
        return "/".join([self.target, *[p.strip("/") for p in parts if p]])

    def rsync(self, *args: str, ok: Sequence[int] = (0, 24)) -> subprocess.CompletedProcess:
        command = [self.rsync_bin]
        if self.ssh and self.remote:
            command += ["-e", f"ssh {self.ssh}"]
        try:
            result = subprocess.run(command + list(args), capture_output=True, text=True, timeout=self.timeout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise BackupError(f"rsync: {exc}") from exc
        if result.returncode not in ok:
            raise BackupError(f"rsync exited {result.returncode}: {result.stderr.strip()[-400:]}")
        return result

    def names(self, *parts: str) -> list[str]:
        """Entries in a folder at the destination; empty if it isn't there yet."""
        result = self.rsync("--list-only", self.url(*parts) + "/", ok=(0, 23, 24))
        if result.returncode == 23:
            return []
        names = []
        for line in result.stdout.splitlines():
            fields = line.split(None, 4)
            if len(fields) == 5 and fields[4] not in (".", ".."):
                names.append(fields[4])
        return names

    def exists(self, *parts: str) -> bool:
        return self.rsync("--list-only", self.url(*parts), ok=(0, 23, 24)).returncode == 0

    def make_folders(self, *parts: str) -> None:
        """Create nested folders, which rsync alone won't do for a remote path in one go."""
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, *parts).mkdir(parents=True)
            self.rsync("-r", f"{tmp}/", f"{self.target}/")


@dataclass
class Report:
    role: str
    night: str
    sets: dict[str, str] = field(default_factory=dict)  # set -> "copied" | "skipped: ..." | "failed: ..."
    problems: list[str] = field(default_factory=list)
    pruned: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems


class Backup:
    def __init__(self, role: str, sets: Sequence[BackupSet], dest: Destination, *, keep: dict | None = None):
        self.role, self.sets, self.dest = role, list(sets), dest
        keep = keep or {}
        self.daily, self.weekly = int(keep.get("daily", 7)), int(keep.get("weekly", 8))

    def nights(self) -> list[str]:
        return sorted(n for n in self.dest.names(self.role) if NIGHT.match(n))

    def complete(self, night: str) -> bool:
        return self.dest.exists(self.role, night, MARKER)

    def latest(self, before: str | None = None) -> str | None:
        for night in reversed(self.nights()):
            if (before is None or night < before) and self.complete(night):
                return night
        return None

    def run(self, today: date | None = None) -> Report:
        night = (today or date.today()).isoformat()
        report = Report(self.role, night)
        previous = self.latest(before=night)
        self.dest.make_folders(self.role, night)
        with tempfile.TemporaryDirectory(prefix="witfm-backup-") as tmp:
            staging = Path(tmp)
            for item in self.sets:
                present = [p for p in item.paths if p.exists()]
                if not present:
                    reason = "nothing there yet" if item.optional else "missing"
                    report.sets[item.name] = f"skipped: {reason}"
                    if not item.optional:
                        report.problems.append(f"{item.name}: {', '.join(str(p) for p in item.paths)} not found")
                    continue
                try:
                    for path in present:
                        self._copy(item, path, len(item.paths) == 1, night, previous, staging)
                    report.sets[item.name] = "copied"
                except BackupError as exc:
                    report.sets[item.name] = f"failed: {exc}"
                    report.problems.append(f"{item.name}: {exc}")
            if report.ok:
                marker = staging / MARKER
                marker.write_text(json.dumps({"role": self.role, "night": night, "host": socket.gethostname(),
                                              "finished": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                              "sets": report.sets, "previous": previous}, indent=1))
                self.dest.rsync(str(marker), self.dest.url(self.role, night, MARKER))
                report.pruned = self.prune(night)
        return report

    def _copy(self, item: BackupSet, path: Path, alone: bool, night: str, previous: str | None, staging: Path) -> None:
        target = item.name if (alone and path.is_dir()) else f"{item.name}/{path.name}" if path.is_dir() else item.name
        self.dest.make_folders(self.role, night, target)
        dest = self.dest.url(self.role, night, target) + "/"
        link = ["--link-dest=" + "../" * (target.count("/") + 2) + f"{previous}/{target}"] if previous else []
        if path.is_dir():
            excludes = [f"--exclude={p}" for p in SQLITE_EXCLUDES + item.exclude]
            self.dest.rsync("-a", "--delete", *excludes, *link, f"{path}/", dest)
            databases = [p for p in path.rglob("*") if p.suffix in SQLITE_SUFFIXES and p.is_file() and is_sqlite(p)
                         and not any(part.rstrip("/") in p.relative_to(path).parts for part in item.exclude)]
            if databases:
                folder = staging / item.name / target
                for db in databases:
                    copy_sqlite(db, folder / db.relative_to(path))
                self.dest.rsync("-a", f"{folder}/", dest)
        elif is_sqlite(path):
            copy = copy_sqlite(path, staging / item.name / path.name)
            self.dest.rsync("-a", str(copy), dest)
        else:
            self.dest.rsync("-a", *link, str(path), dest)

    def prune(self, today: str) -> list[str]:
        """Delete nights past the retention, keeping today's, with rsync's protect filters."""
        nights = self.nights()
        complete = [n for n in nights if n == today or self.complete(n)]
        keep = keep_nights(complete, today, self.daily, self.weekly)
        doomed = [n for n in nights if n not in keep]
        if not doomed:
            return []
        protect = [f"--filter=P /{name}/***" for name in self.dest.names(self.role) if name not in doomed]
        protect += [f"--filter=P /{name}" for name in self.dest.names(self.role) if name not in doomed]
        with tempfile.TemporaryDirectory() as empty:
            self.dest.rsync("-r", "--delete", *protect, f"{empty}/", self.dest.url(self.role) + "/")
        return doomed

    def restore(self, set_name: str, to: Path, night: str | None = None) -> Path:
        night = night or self.latest()
        if night is None:
            raise BackupError(f"no complete {self.role} backup at {self.dest.target}")
        if set_name not in self.dest.names(self.role, night):
            raise BackupError(f"no set {set_name!r} in the {night} backup")
        to.mkdir(parents=True, exist_ok=True)
        self.dest.rsync("-a", self.dest.url(self.role, night, set_name) + "/", f"{to}/")
        return to


def freshness(dest: Destination, roles: Sequence[str], today: date | None = None,
              max_age_days: int = 1) -> dict[str, str | None]:
    """The newest complete night for each role, or None when it's older than max_age_days."""
    today = today or date.today()
    out: dict[str, str | None] = {}
    for role in roles:
        latest = Backup(role, [], dest).latest()
        fresh = latest is not None and (today - date.fromisoformat(latest)).days <= max_age_days
        out[role] = latest if fresh else None
    return out


def run_with_alerts(role: str, station, config: dict, dest: Destination, today: date | None = None,
                    alerter=None) -> Report:
    from alerts import Alerter

    alerter = alerter or Alerter(station.runtime_dir / "backup", call_sign=station.call_sign)
    try:
        sets = load_sets(role, placeholders(station), config)
        report = Backup(role, sets, dest, keep=config.get("keep")).run(today)
    except BackupError as exc:
        report = Report(role, (today or date.today()).isoformat(), problems=[str(exc)])
    key = f"backup_{role}"
    if report.ok:
        alerter.clear(key, f"the {role} backup worked again ({report.night})")
    else:
        alerter.send(key, f"the {role} backup failed: {report.problems[0]}", cooldown=timedelta(hours=12))
    status = station.runtime_dir / "backup" / f"{role}.json"
    status.parent.mkdir(parents=True, exist_ok=True)
    status.write_text(json.dumps({"night": report.night, "ok": report.ok, "sets": report.sets,
                                  "problems": report.problems, "pruned": report.pruned}, indent=1))
    return report


def main(argv: Sequence[str] | None = None) -> int:
    from station_config import load_station_config

    parser = argparse.ArgumentParser(description="Back up WIT-FM, off the machine")
    parser.add_argument("--station", default=os.environ.get("WRIT_STATION_ID", "wit-next"))
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("run", "list"):
        p = sub.add_parser(name)
        p.add_argument("--role", required=True, help="halo or server (config/backup.yaml)")
    p_restore = sub.add_parser("restore", help="copy a set out of a backup (never over live data)")
    p_restore.add_argument("set")
    p_restore.add_argument("--role", required=True)
    p_restore.add_argument("--night", help="YYYY-MM-DD (default: the newest complete one)")
    p_restore.add_argument("--to", type=Path, required=True)
    p_check = sub.add_parser("check", help="is each role's newest backup from last night or later?")
    p_check.add_argument("--role", action="append")
    args = parser.parse_args(argv)

    station = load_station_config(args.station)
    config = load_config()
    try:
        dest = Destination.from_env()
        if args.cmd == "run":
            report = run_with_alerts(args.role, station, config, dest)
            for name, outcome in report.sets.items():
                print(f"{name:16s} {outcome}")
            if report.pruned:
                print(f"pruned {', '.join(report.pruned)}")
            for problem in report.problems:
                print(f"problem: {problem}")
            return 0 if report.ok else 1
        if args.cmd == "list":
            backup = Backup(args.role, [], dest)
            for night in backup.nights():
                print(f"{night}  {'complete' if backup.complete(night) else 'incomplete'}")
            return 0
        if args.cmd == "restore":
            if Path(args.to).resolve() in {Path(v).resolve() for v in placeholders(station).values()}:
                print("restore to a new folder, then move what you need into place")
                return 2
            out = Backup(args.role, [], dest).restore(args.set, args.to, args.night)
            print(f"restored {args.set} to {out}")
            return 0
        roles = args.role or list((config.get("roles") or {}))
        stale = 0
        for role, latest in freshness(dest, roles).items():
            print(f"{role:8s} {latest or 'STALE: nothing from last night'}")
            stale += latest is None
        return 1 if stale else 0
    except BackupError as exc:
        print(exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
