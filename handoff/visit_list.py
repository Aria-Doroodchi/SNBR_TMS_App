"""The hand-off list: two append-only JSON Lines files, one per side.

Each side appends to its own file and reads both; the state of a visit is
replayed from the events, the same way the dispatch ledger works (see
``dispatch/ledger.py`` for why an append-only file rather than a database on a
shared folder).

Lab file -- ``exported_by_lab.jsonl``, written by the analysis app
-----------------------------------------------------------------
``baseline``  a visit that was in the data when the list was set up; it counts
              as already reported and is never exported
``setup``     the list was set up (written after the baselines it covers)
``exported``  a report for the visit was written to the reports folder
``skipped``   the visit gets no report by rule (a control, no subject type)

SRI file -- ``sent_by_sri.jsonl``, written by the dispatch app
--------------------------------------------------------------
``sent``      the operator declared the visit's report sent
``closed``    the operator closed the visit's report without sending it

A visit is keyed by ``(study, participant number, visit date)`` exactly as the
report's file name spells them (``report_SNBR_080_20260818.pdf``), which is the
one identity both apps can derive without sharing anything else.

Conflict copies
---------------
OneDrive renames one side's version (``exported_by_lab-LABPC.jsonl``) when two
computers change a file before it syncs. Every ``<stem>*.jsonl`` in the folder
is therefore read, and replay is idempotent -- a copy repeating the main file's
lines changes nothing.
"""

from __future__ import annotations

import getpass
import json
import os
import platform
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

LAB_LIST_NAME = "exported_by_lab.jsonl"
SRI_LIST_NAME = "sent_by_sri.jsonl"

STATUS_NEW = "new"              # in the data, nothing recorded yet
STATUS_EXPORTED = "exported"    # report written; waiting for SRI
STATUS_SENT = "sent"            # SRI declared it sent
STATUS_CLOSED = "closed"        # SRI closed it without sending
STATUS_BASELINE = "baseline"    # in the data at set-up: counts as already sent
STATUS_SKIPPED = "skipped"      # no report by rule (control, no subject type)

# Statuses after which the lab never exports the visit again.
DONE_STATUSES = frozenset({STATUS_SENT, STATUS_CLOSED, STATUS_BASELINE})

STATUS_LABELS = {
    STATUS_NEW: "new",
    STATUS_EXPORTED: "waiting at SRI",
    STATUS_SENT: "sent",
    STATUS_CLOSED: "closed by SRI",
    STATUS_BASELINE: "sent before set-up",
    STATUS_SKIPPED: "no report",
}

# OneDrive can hold a file open for a moment while it syncs it.
_WRITE_ATTEMPTS = 6
_WRITE_PAUSE_S = 0.5


class ListAlreadySetUp(RuntimeError):
    """The lab list in this folder was set up before; set-up never runs twice."""


def current_user() -> str:
    try:
        return getpass.getuser()
    except Exception:
        return os.environ.get("USERNAME") or "unknown"


def current_machine() -> str:
    return platform.node() or os.environ.get("COMPUTERNAME") or "unknown"


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _visit_token(value) -> str:
    """``YYYYMMDD`` from a date, a datetime, ``DD/MM/YYYY`` or ``YYYYMMDD``."""
    if isinstance(value, datetime):
        return value.strftime("%Y%m%d")
    if isinstance(value, date):
        return value.strftime("%Y%m%d")
    text = str(value).strip()
    for fmt in ("%Y%m%d", "%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).strftime("%Y%m%d")
        except ValueError:
            continue
    raise ValueError(f"not a visit date: {value!r}")


@dataclass(frozen=True, order=True)
class VisitKey:
    """``(study, number, visit)`` -- the identity both apps agree on.

    ``study`` is upper-cased and ``""`` when the data names none; ``visit`` is
    ``YYYYMMDD``. Build one with :meth:`make`, which normalises all three.
    """

    study: str
    number: int
    visit: str

    @classmethod
    def make(cls, study, number, visit) -> "VisitKey":
        return cls(str(study or "").strip().upper(), int(number), _visit_token(visit))

    @property
    def visit_date(self) -> date:
        return datetime.strptime(self.visit, "%Y%m%d").date()

    def participant_label(self) -> str:
        return f"{self.study}-{self.number:03d}" if self.study else f"{self.number:03d}"

    def visit_label(self) -> str:
        return self.visit_date.strftime("%d/%m/%Y")

    def label(self) -> str:
        """``SNBR-080 18/08/2026`` -- for summaries and the list views."""
        return f"{self.participant_label()} {self.visit_label()}"

    def to_json(self) -> dict:
        return {"study": self.study, "number": self.number, "visit": self.visit}

    @classmethod
    def from_json(cls, data: dict) -> "VisitKey":
        return cls.make(data.get("study"), data["number"], data["visit"])


@dataclass
class ExportRecord:
    file: str
    fingerprint: str
    at: str
    user: str
    machine: str
    menu: str = ""
    graphs: int = 0


@dataclass
class SentRecord:
    file: str
    at: str
    user: str
    machine: str
    run_id: str = ""
    part: int = 0
    sha256: str = ""


@dataclass
class ClosedRecord:
    file: str
    at: str
    user: str
    reason: str = ""


@dataclass
class SetupRecord:
    at: str
    user: str
    machine: str
    visits: int


@dataclass
class VisitEntry:
    """Everything the two files say about one visit."""

    key: VisitKey
    baseline: bool = False
    exported: ExportRecord | None = None     # the latest export
    sent: SentRecord | None = None           # the first declaration
    closed: ClosedRecord | None = None
    skipped_reason: str = ""

    @property
    def status(self) -> str:
        if self.sent is not None:
            return STATUS_SENT
        if self.closed is not None:
            return STATUS_CLOSED
        if self.baseline:
            return STATUS_BASELINE
        if self.exported is not None:
            return STATUS_EXPORTED
        if self.skipped_reason:
            return STATUS_SKIPPED
        return STATUS_NEW

    @property
    def done(self) -> bool:
        return self.status in DONE_STATUSES


@dataclass
class HandoffState:
    entries: dict[VisitKey, VisitEntry] = field(default_factory=dict)
    setup: SetupRecord | None = None
    lab_files: list[Path] = field(default_factory=list)
    sri_files: list[Path] = field(default_factory=list)
    bad_lines: int = 0

    @property
    def is_set_up(self) -> bool:
        return self.setup is not None

    def entry(self, key: VisitKey) -> VisitEntry | None:
        return self.entries.get(key)

    def status(self, key: VisitKey) -> str:
        entry = self.entries.get(key)
        return entry.status if entry is not None else STATUS_NEW

    def awaiting(self) -> list[VisitEntry]:
        """Exported by the lab and not yet sent or closed by SRI."""
        return sorted(
            (e for e in self.entries.values() if e.status == STATUS_EXPORTED),
            key=lambda e: e.key,
        )

    def tracked(self) -> list[VisitEntry]:
        """Every visit the lab exported, newest visit first."""
        return sorted(
            (e for e in self.entries.values() if e.exported is not None),
            key=lambda e: (e.key.visit, e.key.study, e.key.number),
            reverse=True,
        )

    def counts(self) -> dict[str, int]:
        out = {status: 0 for status in STATUS_LABELS}
        for entry in self.entries.values():
            out[entry.status] += 1
        return out


# -- files -------------------------------------------------------------------

def list_files(folder: str | Path, name: str) -> list[Path]:
    """The list *name* in *folder* plus any OneDrive conflict copies of it."""
    folder = Path(folder)
    stem, _, suffix = name.rpartition(".")
    main = folder / name
    files = [main] if main.is_file() else []
    for path in sorted(folder.glob(f"{stem}*.{suffix}"), key=lambda p: p.name.lower()):
        if path != main and path.is_file():
            files.append(path)
    return files


def _read_events(files: list[Path]) -> tuple[list[dict], int]:
    events, bad = [], 0
    for path in files:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    bad += 1
                    continue
                if isinstance(obj, dict) and "event" in obj:
                    events.append(obj)
                else:
                    bad += 1
    return events, bad


def _require_folder(folder: str | Path, what: str) -> Path:
    path = Path(str(folder).strip())
    if not str(folder).strip():
        raise FileNotFoundError(f"{what} is not set")
    if not path.is_dir():
        raise FileNotFoundError(f"{what} does not exist: {path}")
    return path


class AppendOnlyList:
    """One side's file. Appends only; every read goes back to the disk."""

    name = ""
    what = "List folder"

    def __init__(self, folder: str | Path):
        self.folder = Path(str(folder).strip())

    @property
    def path(self) -> Path:
        return self.folder / self.name

    def files(self) -> list[Path]:
        return list_files(self.folder, self.name) if self.folder.is_dir() else []

    def append(self, *events: dict) -> None:
        """Append *events* as lines, retrying while a sync client holds the file.

        A missing folder raises rather than being created: a typo'd path must
        not quietly start a second, empty list that the other side never reads.
        """
        _require_folder(self.folder, self.what)
        text = "".join(
            json.dumps(ev, ensure_ascii=False, separators=(",", ":")) + "\n" for ev in events
        )
        for attempt in range(_WRITE_ATTEMPTS):
            try:
                with open(self.path, "a", encoding="utf-8") as fh:
                    fh.write(text)
                    fh.flush()
                    os.fsync(fh.fileno())
                return
            except PermissionError:
                if attempt == _WRITE_ATTEMPTS - 1:
                    raise
                time.sleep(_WRITE_PAUSE_S)

    @staticmethod
    def _stamp(event: dict) -> dict:
        return {**event, "at": _now(), "user": current_user(), "machine": current_machine()}


class LabList(AppendOnlyList):
    """``exported_by_lab.jsonl`` -- the analysis app's side."""

    name = LAB_LIST_NAME
    what = "Lab list folder"

    def is_set_up(self) -> bool:
        events, _ = _read_events(self.files())
        return any(ev.get("event") == "setup" for ev in events)

    def set_up(self, keys) -> int:
        """Record every key in *keys* as already reported. Never runs twice.

        The baselines go first and the ``setup`` line last, so an interrupted
        set-up leaves no ``setup`` line and can simply be run again (repeated
        baselines replay to the same state).
        """
        if self.is_set_up():
            raise ListAlreadySetUp(f"the list in {self.folder} is already set up")
        unique = sorted(set(keys))
        events = [{"event": "baseline", "key": key.to_json()} for key in unique]
        stamped = [self._stamp(ev) for ev in events]
        stamped.append(self._stamp({"event": "setup", "visits": len(unique)}))
        self.append(*stamped)
        return len(unique)

    def record_export(
        self, key: VisitKey, file: str, fingerprint: str, menu: str = "", graphs: int = 0,
    ) -> None:
        self.append(self._stamp({
            "event": "exported", "key": key.to_json(), "file": file,
            "fingerprint": fingerprint, "menu": menu, "graphs": int(graphs),
        }))

    def record_skipped(self, entries: list[tuple[VisitKey, str]]) -> None:
        """Record visits that get no report, each with its reason."""
        if entries:
            self.append(*[
                self._stamp({"event": "skipped", "key": key.to_json(), "reason": reason})
                for key, reason in entries
            ])


class SriList(AppendOnlyList):
    """``sent_by_sri.jsonl`` -- the dispatch app's side."""

    name = SRI_LIST_NAME
    what = "SRI list folder"

    def record_sent(
        self, key: VisitKey, file: str, sha256: str = "", run_id: str = "", part: int = 0,
        at: str | None = None, user: str | None = None,
    ) -> None:
        """Declare *key*'s report sent.

        *at* / *user* carry the original declaration when the dispatch app
        copies a send its own ledger already holds onto this list.
        """
        event = self._stamp({
            "event": "sent", "key": key.to_json(), "file": file, "sha256": sha256,
            "run_id": run_id, "part": int(part),
        })
        if at:
            event["at"] = at
        if user:
            event["user"] = user
        self.append(event)

    def record_closed(self, key: VisitKey, file: str, sha256: str = "", reason: str = "") -> None:
        self.append(self._stamp({
            "event": "closed", "key": key.to_json(), "file": file, "sha256": sha256,
            "reason": reason,
        }))


# -- replay ------------------------------------------------------------------

def _key_of(event: dict) -> VisitKey | None:
    try:
        return VisitKey.from_json(event["key"])
    except (KeyError, TypeError, ValueError):
        return None


def replay(lab_events: list[dict], sri_events: list[dict]) -> HandoffState:
    """Fold both sides' events into one state. Order-independent."""
    state = HandoffState()

    def entry(key: VisitKey) -> VisitEntry:
        return state.entries.setdefault(key, VisitEntry(key=key))

    for ev in sorted(lab_events, key=lambda e: str(e.get("at", ""))):
        kind = ev.get("event")
        if kind == "setup":
            if state.setup is None:
                state.setup = SetupRecord(
                    at=ev.get("at", ""), user=ev.get("user", ""),
                    machine=ev.get("machine", ""), visits=int(ev.get("visits", 0) or 0),
                )
            continue
        key = _key_of(ev)
        if key is None:
            state.bad_lines += 1
            continue
        if kind == "baseline":
            entry(key).baseline = True
        elif kind == "exported":
            entry(key).exported = ExportRecord(   # sorted by time: the last one wins
                file=ev.get("file", ""), fingerprint=ev.get("fingerprint", ""),
                at=ev.get("at", ""), user=ev.get("user", ""), machine=ev.get("machine", ""),
                menu=ev.get("menu", ""), graphs=int(ev.get("graphs", 0) or 0),
            )
        elif kind == "skipped":
            entry(key).skipped_reason = str(ev.get("reason", "")) or "no report"

    for ev in sorted(sri_events, key=lambda e: str(e.get("at", ""))):
        key = _key_of(ev)
        if key is None:
            state.bad_lines += 1
            continue
        kind = ev.get("event")
        if kind == "sent" and entry(key).sent is None:   # the first declaration stands
            entry(key).sent = SentRecord(
                file=ev.get("file", ""), at=ev.get("at", ""), user=ev.get("user", ""),
                machine=ev.get("machine", ""), run_id=ev.get("run_id", ""),
                part=int(ev.get("part", 0) or 0), sha256=ev.get("sha256", ""),
            )
        elif kind == "closed" and entry(key).closed is None:
            entry(key).closed = ClosedRecord(
                file=ev.get("file", ""), at=ev.get("at", ""), user=ev.get("user", ""),
                reason=ev.get("reason", ""),
            )
    return state


def read_state(lab_folder: str | Path, sri_folder: str | Path | None = None) -> HandoffState:
    """Replay both sides' lists.

    *lab_folder* must exist. *sri_folder* may be left out (``None`` or blank)
    -- the analysis app before SRI has written anything -- but a folder that
    is given and missing raises, so a typo'd path never reads as "nothing was
    sent". A folder holding no list yet is simply empty.
    """
    lab = _require_folder(lab_folder, LabList.what)
    lab_files = list_files(lab, LAB_LIST_NAME)
    sri_files: list[Path] = []
    if sri_folder is not None and str(sri_folder).strip():
        sri_files = list_files(_require_folder(sri_folder, SriList.what), SRI_LIST_NAME)
    lab_events, bad_lab = _read_events(lab_files)
    sri_events, bad_sri = _read_events(sri_files)
    state = replay(lab_events, sri_events)
    state.lab_files = lab_files
    state.sri_files = sri_files
    state.bad_lines += bad_lab + bad_sri
    return state
