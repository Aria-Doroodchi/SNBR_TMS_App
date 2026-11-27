"""Plan and send TMS result bundles (ported from the outreach repo's ``tms_export/auto.py``).

Everything here is called from a worker thread or a test: no Tk, never blocks on the GUI. All writes go
to ``home_dir()`` (state + log), the archive folder (``save_archive`` only) and the outbox. The receipts
folder is only read.

Flow of the Export page row (``export_all_send``), docs/TMS_APP_SEND_RESULTS_PLAN.md (outreach repo):

  a. ``save_archive``: the export frame is written to ``<archive_dir>/df_<YYYYMMDDHHMMSS>.csv``, unless it
     fails the partial-data guard (fewer than MIN_ARCHIVE_PARTICIPANTS participants, or under
     ARCHIVE_SHARE of the last accepted archive's): then nothing is written and nothing is sent;
  b. ``plan_send`` reloads that file with the app's own ``load_existing_csv`` (exactly what the old
     exporter read: the bundles are built from the saved file, not the in-memory frame);
  c. ... and lists the visits on/after the start date that are new, changed since their last bundle
     (-> ``_v2``, ``_v3``, ...) or need a format upgrade (``needs_format_upgrade``);
  d. ``send`` cleans up the outbox (bundles whose receipt arrived; unreceipted ones after RETENTION_DAYS),
     records visits already in the outbox/receipts but missing from the state (adoption: a lost state
     file never floods the outbox), and builds one bundle per planned visit (``exporter``);
  e. the result comes back as a ``SendResult`` with display-ready text (the ``MSG_*`` constants below).

State file ``home_dir()/state.json``: the exporter's format (``{"schema": 1, "visits": {...},
"archive": {"file", "participants"}}``) plus one new key written by ``send``:
``"last_send": {"at": ISO seconds, "visits": [labels], "failed": [labels], "archive": file name}``.
``status.py`` reads it.

Log ``home_dir()/tms_send.log``: rotating (1 MB x 3), study IDs, dates, file names only; never data
values, never names. Unexpected errors add their traceback there (and only there).

Identity audit
    Every bundle is audited before it is written (``exporter.audit_text``): text with a long digit run
    (MRN / health card) always blocks the export. No list of forbidden names is built here,
    deliberately: the app does not keep patient names in its archive. The archive schema
    (``output_column_order()``) has no name, MRN or DOB column, ``load_existing_csv`` drops any unknown
    column, and the only free text per row is ``source_file`` (relabelled "Recording N" / "Cohort
    recording N" before anything is drawn). The test
    ``test_archive_rows_carry_no_names_so_there_is_nothing_to_forbid`` fails if that ever changes; the
    list should then be built per visit from those rows.

Python 3.10 compatible.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from . import (ARCHIVE_FILE_PREFIX, ARCHIVE_SHARE, CONTACT_NAME, DELIVERY_MINUTES, MAX_ATTEMPTS,
               MAX_BUNDLES_PER_SEND, MIN_ARCHIVE_PARTICIPANTS, RETENTION_DAYS)
from . import exporter as ex
from .model import (LEVEL_ERROR, LEVEL_INFO, LEVEL_OK, REASON_CHANGED, REASON_FORMAT_UPGRADE,
                    REASON_NEW, REASON_RESEND, FailedVisit, PlannedVisit, SendPlan, SendResult,
                    SentVisit, TmsSettings, Visit)

log = logging.getLogger("tms_send.sender")

HOME_ENV = "SNBR_TMS_SEND_HOME"     # overrides home_dir() (tests)
STATE_NAME = "state.json"
LOG_NAME = "tms_send.log"
LOGGER_NAME = "tms_send"
APP_DIR_NAME = "SNBR_TMS_App"       # same per-user folder as core.user_settings when frozen
HOME_SUBDIR = "tms_send"
LOG_MAX_BYTES = 1024 * 1024
LOG_BACKUPS = 3
KEY_COLUMNS = ("Study", "ID", "Date")
PARTIAL_RE = re.compile(r"^\.(?P<name>.+)\.partial$")

#: progress(text, done, total), e.g. ("Building slides for SNBR-195 (1 of 2)…", 0, 2)
Progress = Callable[[str, int, int], None]

# ----------------------------------------------------------------------------- messages
# Every text a technician can see. Kept as constants: the techs' troubleshooting table
# (docs/TMS_RESULTS_FOR_TECHS.md) is written from them. Plain words; no data values, no names.

SUPPORT_REPORT = "Settings → TMS Results → Copy support report"

#: green. {count} {visits}: "2 visits" / "1 visit".
MSG_SENT = "Sent {count} {visits}. {they} the fellow app in about {minutes} minutes."
#: amber, Export All (the archive CSV was saved).
MSG_NOTHING_NEW = "Saved, nothing new to send."
#: amber, Send now / Resend a visit (nothing was saved).
MSG_NOTHING_NEW_NOW = "Nothing new to send."

#: red: the TMS Results folders were never saved.
MSG_NOT_SET_UP = "TMS results are not set up yet, so nothing was sent."
TODO_NOT_SET_UP = f"Ask {CONTACT_NAME} to set the folders in Settings → TMS Results."

#: red: partial-data guard ({count} {participants}: "3 participants" / "1 participant").
MSG_PARTIAL = "This data has only {count} {participants}, so it was not sent."
TODO_PARTIAL = "Use 'Add today's visits to the previous data frame' and export again."
#: red: the frame has no Study / ID / Date columns.
MSG_NOT_TMS_DATA = "This data is not a TMS data frame, so it was not sent."

#: red: outbox.
MSG_OUTBOX_MISSING = "The OneDrive outbox folder is missing, so nothing was sent."
MSG_OUTBOX_UNWRITABLE = "The OneDrive outbox folder cannot be written to, so nothing was sent."
TODO_OUTBOX = "Check OneDrive is signed in, or set the folder in Settings → TMS Results."

#: red: archive folder.
MSG_ARCHIVE_MISSING = "The TMS archive folder is missing, so nothing was sent."
MSG_ARCHIVE_UNWRITABLE = "The data could not be saved in the TMS archive folder, so nothing was sent."
TODO_ARCHIVE = f"Ask {CONTACT_NAME} to set the archive folder in Settings → TMS Results."
#: red: no full archive CSV to send from (Send now / Resend a visit / the Export page line).
MSG_NO_ARCHIVE = "No full data file was found in the TMS archive folder, so nothing was sent."
TODO_NO_ARCHIVE = ("Click Export All on the Export page with 'Send TMS results to the clinic' ticked. "
                   f"If that does not help, ask {CONTACT_NAME} to check Settings → TMS Results.")
#: red: the saved archive CSV could not be read back.
MSG_ARCHIVE_UNREADABLE = "The saved data file could not be read, so nothing was sent."

#: red: one or more visits failed. {label}: "SNBR-195 (27 Nov 2026)".
MSG_VISIT_FAILED = "{label} could not be sent."
MSG_VISITS_FAILED = "{count} visits could not be sent: {labels}."
#: appended to the failure headline when other visits of the same send did go out.
MSG_OTHERS_SENT = " The other {count} {visits} {were} sent."
TODO_VISIT_FAILED = ("Click Export All again. If it fails again, copy the support report "
                     f"({SUPPORT_REPORT}) and send it to {CONTACT_NAME}.")
#: a visit that failed MAX_ATTEMPTS times is not tried again until its data changes.
TODO_VISIT_GAVE_UP = (f"Copy the support report ({SUPPORT_REPORT}) and send it to {CONTACT_NAME}. "
                      "The app will not try this again until the visit's data changes.")
#: FailedVisit.message
MSG_FAILED_VISIT_LINE = "{label} could not be sent (try {attempt} of {max_attempts})."

#: red: anything unexpected (details in the log).
MSG_UNEXPECTED = "Something went wrong, so nothing was sent."
MSG_UNEXPECTED_SOME = "Something went wrong, so not every visit was sent."
TODO_SUPPORT = f"Copy the support report ({SUPPORT_REPORT}) and send it to {CONTACT_NAME}."

#: red: Resend a visit...
MSG_RESEND_BAD_ID = "That is not a study ID, so nothing was sent."
TODO_RESEND_BAD_ID = "Type the study ID like SNBR-195 or AA-CNP-012, and the visit date."
MSG_RESEND_NOT_FOUND = "{label} is not in the saved data, so nothing was sent."
TODO_RESEND_NOT_FOUND = "Check the study ID and the visit date, then try again."

#: ArchiveChoice.reason
REASON_NO_FOLDER = "The TMS archive folder is missing."
REASON_FOLDER_UNREADABLE = "The TMS archive folder could not be read."
REASON_NO_CSV = "There is no data file in the TMS archive folder."
REASON_NO_FULL_CSV = "No full data file was found in the TMS archive folder."

#: progress texts
PROGRESS_CLEANUP = "Tidying the outbox…"
PROGRESS_BUILDING = "Building slides for {id} ({n} of {total})…"
PROGRESS_DONE = "Finished sending."


def _plural(count: int, one: str, many: str) -> str:
    return one if count == 1 else many


def sent_headline(count: int) -> str:
    """``Sent 2 visits. They reach ...`` / ``Sent 1 visit. It reaches ...``"""
    return MSG_SENT.format(count=count, visits=_plural(count, "visit", "visits"),
                           they=_plural(count, "It reaches", "They reach"), minutes=DELIVERY_MINUTES)


def partial_headline(count: int) -> str:
    """``This data has only 3 participants, so it was not sent.``"""
    return MSG_PARTIAL.format(count=count, participants=_plural(count, "participant", "participants"))


# ----------------------------------------------------------------------------- locations and log

def home_dir() -> Path:
    """``%APPDATA%\\SNBR_TMS_App\\tms_send`` (same base as core.user_settings); $SNBR_TMS_SEND_HOME wins.

    macOS: ``~/Library/Application Support/SNBR_TMS_App/tms_send``; Linux: ``$XDG_CONFIG_HOME`` (else
    ``~/.config``) ``/SNBR_TMS_App/tms_send``. The same per-user folder in development (never the repo).
    Not created here.
    """
    override = os.environ.get(HOME_ENV)
    if override:
        return Path(override)
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or os.environ.get("LOCALAPPDATA") or str(Path.home()))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config"))
    return base / APP_DIR_NAME / HOME_SUBDIR


def state_path() -> Path:
    return home_dir() / STATE_NAME


def log_path() -> Path:
    return home_dir() / LOG_NAME


_log_lock = threading.Lock()


def setup_logging() -> Path:
    """Attach the rotating file handler to the ``tms_send`` logger once (idempotent). Returns the path.

    When the home folder changed since the last call (tests), the old handler is replaced. A folder
    that cannot be created leaves the logger without a file (never raises).
    """
    path = log_path()
    wanted = os.path.abspath(str(path))
    root = logging.getLogger(LOGGER_NAME)
    with _log_lock:
        if root.level == logging.NOTSET or root.level > logging.INFO:
            root.setLevel(logging.INFO)
        ours = [h for h in root.handlers if getattr(h, "_tms_send", False)]
        if any(getattr(h, "baseFilename", None) == wanted for h in ours):
            return path
        for h in ours:
            root.removeHandler(h)
            try:
                h.close()
            except Exception:                      # noqa: BLE001
                pass
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fh = RotatingFileHandler(path, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS, encoding="utf-8")
        except OSError:
            return path
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        fh._tms_send = True                        # type: ignore[attr-defined]
        root.addHandler(fh)
    return path


# ----------------------------------------------------------------------------- state

class State:
    """What was exported, per visit base name (``SNBR-195_20261120``): data hash + last version.

    Same file format as the outreach exporter's state.json, plus ``last_send``.
    """

    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path) if path is not None else state_path()
        self.visits: Dict[str, dict] = {}
        self.archive: dict = {}          # last accepted archive: {"file", "participants"}
        self.last_send: dict = {}        # {"at", "visits", "failed", "archive"}
        self._load()

    def _load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("visits"), dict):
                self.visits = data["visits"]
            if isinstance(data, dict) and isinstance(data.get("archive"), dict):
                self.archive = data["archive"]
            if isinstance(data, dict) and isinstance(data.get("last_send"), dict):
                self.last_send = data["last_send"]
        except (OSError, ValueError):
            self.visits = {}

    @property
    def archive_participants(self) -> int:
        try:
            return int(self.archive.get("participants", 0) or 0)
        except (TypeError, ValueError):
            return 0

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".state-", suffix=".tmp", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                body = {"schema": 1, "visits": self.visits, "archive": self.archive}
                if self.last_send:
                    body["last_send"] = self.last_send
                json.dump(body, fh, indent=1, sort_keys=True)
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def record(self, base: str, data_hash: str, version: int, bundle: str, fmt: int = 1) -> None:
        """``fmt``: the exporter's BUNDLE_FORMAT the bundle was made with (1 = before formats existed,
        also used for bundles adopted after the state was lost: their format is unknown)."""
        self.visits[base] = {"hash": data_hash, "version": version, "bundle": bundle,
                             "exported_at": dt.datetime.now().isoformat(timespec="seconds"),
                             "fail_hash": "", "fail_count": 0, "format": fmt}

    def format(self, base: str) -> int:
        try:
            return int((self.visits.get(base) or {}).get("format", 1) or 1)
        except (TypeError, ValueError):
            return 1

    def record_failure(self, base: str, data_hash: str) -> int:
        entry = self.visits.setdefault(base, {"hash": "", "version": 0, "bundle": ""})
        if entry.get("fail_hash") == data_hash:
            entry["fail_count"] = int(entry.get("fail_count", 0)) + 1
        else:
            entry["fail_hash"], entry["fail_count"] = data_hash, 1
        return entry["fail_count"]

    def attempts(self, base: str, data_hash: str) -> int:
        entry = self.visits.get(base) or {}
        return int(entry.get("fail_count", 0)) if entry.get("fail_hash") == data_hash else 0

    def version(self, base: str) -> int:
        return int((self.visits.get(base) or {}).get("version", 0) or 0)


# ----------------------------------------------------------------------------- outbox clean-up

def _inside(path: Path, folder: Path) -> bool:
    try:
        return path.resolve().parent == folder.resolve() and not path.is_symlink()
    except OSError:
        return False


def _manifest_sha(folder: Path) -> str:
    try:
        return ex._sha256(folder / ex.MANIFEST_NAME)
    except OSError:
        return ""


def cleanup_outbox(outbox: Path, receipts: Path, retention_days: int = RETENTION_DAYS,
                   now: Optional[float] = None, partial_max_age: float = 3600.0) -> List[str]:
    """Delete delivered bundles from *outbox*. Returns the names removed.

    Touches only direct children of *outbox* named like a bundle (``SNBR-195_20261120[_vN]``) or like
    one of our own leftover ``.<bundle>.partial`` folders. Never writes to *receipts*.
    """
    now = time.time() if now is None else now
    removed: List[str] = []
    outbox, receipts = Path(outbox), Path(receipts)
    if not outbox.is_dir():
        return removed
    receipts_ok = receipts.is_dir()
    for entry in sorted(outbox.iterdir()):
        if not entry.is_dir() or not _inside(entry, outbox):
            continue
        name = entry.name
        pm = PARTIAL_RE.match(name)
        if pm:                                                # crashed export, never finished
            if ex.BUNDLE_NAME_RE.match(pm.group("name")) and now - entry.stat().st_mtime > partial_max_age:
                shutil.rmtree(entry, ignore_errors=True)
                removed.append(name)
                log.info("Removed stale unfinished export %s", name)
            continue
        if not ex.BUNDLE_NAME_RE.match(name):
            continue
        manifest = entry / ex.MANIFEST_NAME
        if not manifest.is_file():
            continue                                          # still being written, or not ours
        receipt = receipts / f"{name}.json"
        delete, why = False, ""
        if receipts_ok and receipt.is_file():
            try:
                body = json.loads(receipt.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                body = None
            wanted = body.get("manifest_sha256") if isinstance(body, dict) else None
            if body is not None and (not wanted or wanted == _manifest_sha(entry)):
                delete, why = True, "receipt received"
            elif body is not None:
                log.warning("Receipt for %s does not match its manifest; keeping the bundle", name)
        if not delete:
            age_days = (now - manifest.stat().st_mtime) / 86400.0
            if age_days > retention_days:
                delete, why = True, f"older than {retention_days} days without a receipt"
        if delete:
            shutil.rmtree(entry, ignore_errors=True)
            removed.append(name)
            log.info("Removed bundle %s (%s)", name, why)
    return removed


# ----------------------------------------------------------------------------- visits

def _study_labels(tokens, studies: List[str]) -> List[str]:
    """The study label(s) a visit's Study cells map to, given the configured studies."""
    out: List[str] = []
    wildcard = "*" in studies
    for tok in tokens:
        tok = ex._study_token(tok)
        label = ""
        if wildcard:
            label = re.sub(r"[^A-Z]", "", tok) or ex.DEFAULT_STUDY
        else:
            for s in studies:
                if ex.study_matches(tok, s):
                    label = s
                    break
        if label and label not in out:
            out.append(label)
    return out


def list_visits(df, studies: List[str], start_date: dt.date) -> List[Visit]:
    """Distinct (study, ID, visit date) with date ON or AFTER *start_date*, newest first."""
    import warnings

    import pandas as pd

    if df is None or df.empty or "ID" not in df.columns or "Date" not in df.columns:
        return []
    work = df[[c for c in ("ID", "Date", "Study") if c in df.columns]].copy()
    work["_id"] = pd.to_numeric(work["ID"], errors="coerce")
    work["_date"] = ex._normalised_dates(work)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        work["_day"] = pd.to_datetime(work["_date"], format="%d/%m/%Y", errors="coerce")
    work = work[work["_id"].notna() & work["_day"].notna()]
    work = work[work["_day"] >= pd.Timestamp(start_date)]
    wanted = [str(s).strip().upper() for s in studies]
    visits = set()
    for (pid, day), group in work.groupby(["_id", "_day"]):
        tokens = group["Study"].tolist() if "Study" in group.columns else [""]
        for label in _study_labels(tokens, wanted):
            visits.add(Visit(label, int(pid), day.date()))
    return sorted(visits, key=lambda v: (v.day, v.study, v.number), reverse=True)


def needs_format_upgrade(v2, df, visit: Visit, recorded_format: int) -> bool:
    """A visit exported with an older BUNDLE_FORMAT is re-exported (once) only if the newer format would
    show it something new. Format 2 adds the MEM CMAP (baseline/peak): only visits that have one."""
    if recorded_format >= ex.BUNDLE_FORMAT:
        return False
    if recorded_format < 2:
        rows = ex.visit_rows(ex.prepare_frame(v2, df, visit.study, visit.number), visit.study,
                             visit.number, visit.day)
        if ex.cmap_baseline_peak(v2, rows):
            return True
    return False


# ----------------------------------------------------------------------------- choosing the archive

def count_participants(df) -> Optional[int]:
    """Distinct participants (Study + numeric ID) in an archive, or None without the key columns."""
    import pandas as pd

    if df is None or any(c not in df.columns for c in KEY_COLUMNS):
        return None
    ids = pd.to_numeric(df["ID"], errors="coerce")
    mask = ids.notna()
    studies = df["Study"].astype(str).str.strip().str.upper()
    return len(set(zip(studies[mask], ids[mask].astype(int))))


def archive_candidates(folder: Path, sort_key=None) -> List[Path]:
    """``*.csv`` directly in *folder*, newest first (the app's ``find_latest_csv`` order when *sort_key*
    is given). Ignores Office lock files (``~$*``), hidden files and ``*.tmp``."""
    files = []
    for entry in Path(folder).iterdir():
        name = entry.name
        if name.startswith(("~$", ".")) or name.lower().endswith(".tmp"):
            continue
        if entry.suffix.lower() != ".csv":
            continue
        try:
            if entry.is_file():
                files.append(entry)
        except OSError:
            continue

    def key(path):
        if sort_key is not None:
            try:
                return sort_key(path).timestamp()
            except Exception:                       # noqa: BLE001 (fall back to mtime)
                pass
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0
    return sorted(files, key=lambda f: (key(f), f.name), reverse=True)


def required_participants(last: int) -> int:
    """A full archive has at least this many participants, given the last accepted archive's count
    (same rule as the outreach exporter)."""
    return max(MIN_ARCHIVE_PARTICIPANTS, int(last * ARCHIVE_SHARE + 0.999999))


def _partial_reason(n: int, last: int) -> str:
    return (f"only {n} participants, looks like a partial export (a full archive has at least "
            f"{MIN_ARCHIVE_PARTICIPANTS}" + (f" and 80% of the last one's {last}" if last else "") + ")")


@dataclass
class ArchiveChoice:
    path: Optional[Path] = None
    participants: Optional[int] = None
    df: object = None
    reason: str = ""          # no usable archive: why (plain words)


# (path, mtime_ns, size) -> participants (int) or why it is unusable (str); files already warned about.
_verdicts: Dict[tuple, object] = {}
_warned: set = set()
_pick_lock = threading.Lock()


def _v2():
    from ._v2 import load_v2

    return load_v2()


def pick_archive(archive_dir: Path) -> ArchiveChoice:
    """Newest *full* CSV in *archive_dir* (the app's ``find_latest_csv`` order; >= MIN_ARCHIVE_PARTICIPANTS
    and >= ARCHIVE_SHARE of the last accepted archive's participants). Also used by the File page.

    A newer CSV that fails is skipped with one warning in the log (once per file and process: a partial
    "today only" export would otherwise make slide 4 compare against a near-empty cohort). Reads only;
    never raises.
    """
    if not archive_dir or not Path(archive_dir).is_dir():
        return ArchiveChoice(reason=REASON_NO_FOLDER)
    folder = Path(archive_dir)
    try:
        v2 = _v2()
    except Exception:                               # noqa: BLE001
        log.exception("The analysis modules could not be loaded")
        return ArchiveChoice(reason=REASON_NO_FULL_CSV)
    try:
        candidates = archive_candidates(folder, getattr(v2, "csv_sort_key", None))
    except OSError as exc:
        log.warning("Archive folder %s is not readable: %s", folder, exc.__class__.__name__)
        return ArchiveChoice(reason=REASON_FOLDER_UNREADABLE)
    if not candidates:
        return ArchiveChoice(reason=REASON_NO_CSV)
    last = State().archive_participants
    need = required_participants(last)
    skipped: List[Tuple[Path, str, bool]] = []
    for path in candidates:
        try:
            st = path.stat()
        except OSError:
            continue
        sig = (str(path), st.st_mtime_ns, st.st_size)
        with _pick_lock:
            verdict = _verdicts.get(sig)
        df = None
        if verdict is None:
            try:
                df = v2.load_existing_csv(path)
                verdict = count_participants(df)
                if verdict is None:
                    verdict = "it is not a TMS archive (no Study / ID / Date columns)"
            except Exception as exc:                # noqa: BLE001 (any unreadable file is skipped)
                verdict = f"could not be loaded ({exc.__class__.__name__})"
            with _pick_lock:
                _verdicts[sig] = verdict
        if isinstance(verdict, int) and verdict >= need:
            if df is None:
                try:
                    df = v2.load_existing_csv(path)
                except Exception as exc:            # noqa: BLE001 (changed under us)
                    log.warning("Skipping %s: could not be loaded (%s)", path.name, exc.__class__.__name__)
                    continue
            for bad, why, warned in skipped:
                if not warned:
                    log.warning("Skipping %s: %s; using %s", bad.name, why, path.name)
            return ArchiveChoice(path=path, participants=verdict, df=df)
        why = _partial_reason(verdict, last) if isinstance(verdict, int) else str(verdict)
        with _pick_lock:
            warned = sig in _warned
            _warned.add(sig)
        skipped.append((path, why, warned))
    for bad, why, warned in skipped:
        if not warned:
            log.warning("Skipping %s: %s; no full archive in the folder yet", bad.name, why)
    return ArchiveChoice(reason=REASON_NO_FULL_CSV)


# ----------------------------------------------------------------------------- saving the archive (step a)

@dataclass
class ArchiveSave:
    path: Optional[Path] = None       # the CSV written, or None when refused
    participants: Optional[int] = None
    refused: str = ""                 # partial-data guard message (shown as the red headline)
    what_to_do: str = ""


def _now(now: Optional[dt.datetime]) -> dt.datetime:
    return now if now is not None else dt.datetime.now()


def partial_guard(df) -> Tuple[Optional[int], str, str]:
    """``(participants, refused, what_to_do)``: *refused* is "" when *df* counts as a full archive
    (>= MIN_ARCHIVE_PARTICIPANTS and >= ARCHIVE_SHARE of the last accepted archive's participants)."""
    n = count_participants(df) if df is not None else 0
    if n is None:
        return None, MSG_NOT_TMS_DATA, TODO_PARTIAL
    if n < required_participants(State().archive_participants):
        return n, partial_headline(n), TODO_PARTIAL
    return n, "", ""


def save_archive(df, settings: TmsSettings, now: Optional[dt.datetime] = None) -> ArchiveSave:
    """Step a: write *df* (the frame the Export page's CSV row writes, ``controller.get_export_dataframe()``)
    as ``<archive_dir>/df_<YYYYMMDDHHMMSS>.csv`` (``to_csv(index=False)``, written to a .tmp then renamed),
    unless it fails the partial-data guard. Refusal message (exact wording):
    "This data has only 3 participants, so it was not sent." / what_to_do:
    "Use 'Add today's visits to the previous data frame' and export again."
    Never creates the archive folder (a missing folder is refused).
    """
    if not settings.configured:
        return ArchiveSave(refused=MSG_NOT_SET_UP, what_to_do=TODO_NOT_SET_UP)
    n, refused, todo = partial_guard(df)
    if refused:
        log.warning("Not saved or sent: the data frame has %s participants (partial-data guard)", n)
        return ArchiveSave(participants=n, refused=refused, what_to_do=todo)
    folder = Path(settings.archive_dir)
    if not folder.is_dir():
        log.warning("Archive folder %s is missing; nothing saved or sent", folder)
        return ArchiveSave(participants=n, refused=MSG_ARCHIVE_MISSING, what_to_do=TODO_ARCHIVE)
    stamp = _now(now).replace(microsecond=0)
    for _ in range(120):                              # same second as an earlier save: next free second
        final = folder / f"{ARCHIVE_FILE_PREFIX}{stamp:%Y%m%d%H%M%S}.csv"
        if not final.exists():
            break
        stamp += dt.timedelta(seconds=1)
    else:
        return ArchiveSave(participants=n, refused=MSG_ARCHIVE_UNWRITABLE, what_to_do=TODO_ARCHIVE)
    tmp = folder / f".{final.name}.tmp"
    try:
        df.to_csv(tmp, index=False)
        os.replace(tmp, final)
    except OSError as exc:
        log.error("Could not save the archive CSV %s: %s", final.name, exc.__class__.__name__)
        try:
            tmp.unlink()
        except OSError:
            pass
        return ArchiveSave(participants=n, refused=MSG_ARCHIVE_UNWRITABLE, what_to_do=TODO_ARCHIVE)
    log.info("Saved archive %s (%d participants)", final.name, n)
    return ArchiveSave(path=final, participants=n)


# ----------------------------------------------------------------------------- planning (steps b-c)

def _problem_plan(problem: str, what_to_do: str, **kw) -> SendPlan:
    return SendPlan(problem=problem, what_to_do=what_to_do, **kw)


def _plan_from_frame(df, settings: TmsSettings, archive_csv: Optional[Path]) -> SendPlan:
    """The visit selection of the outreach exporter's pass, without any write."""
    v2 = _v2()
    state = State()
    plan = SendPlan(archive_csv=archive_csv, participants=count_participants(df), df=df)
    format_current: List[str] = []          # same hash, older format, nothing new to show: marked by send
    for visit in list_visits(df, settings.studies, settings.start_date):
        base = visit.base
        data_hash = ex.visit_data_hash(df, visit.study, visit.number, visit.day)
        if not data_hash:
            continue
        known = state.visits.get(base)
        reason = REASON_NEW
        if known and known.get("hash") == data_hash:
            fmt = state.format(base)
            if fmt >= ex.BUNDLE_FORMAT:
                continue
            try:
                upgrade = needs_format_upgrade(v2, df, visit, fmt)
            except Exception:                       # noqa: BLE001
                log.exception("Could not check %s for a format upgrade", base)
                continue
            if not upgrade:
                format_current.append(base)
                continue
            reason = REASON_FORMAT_UPGRADE
        elif known and int(known.get("version", 0) or 0) > 0:
            reason = REASON_CHANGED
        if not known:
            have = ex.existing_versions(Path(settings.outbox_dir), base) + \
                ex.existing_versions(Path(settings.receipts_dir), base)
            if have:                    # state was lost but the visit was exported: do not flood
                plan.adopt.append((base, data_hash, max(have)))
                continue
        if state.attempts(base, data_hash) >= MAX_ATTEMPTS:
            continue                    # waits for its data to change (or Resend a visit...)
        if len(plan.visits) >= MAX_BUNDLES_PER_SEND:
            plan.later += 1
            continue
        plan.visits.append(PlannedVisit(visit=visit, reason=reason, data_hash=data_hash))
    plan._format_current = format_current           # type: ignore[attr-defined]  (read by send)
    return plan


def plan_send(archive_csv: Path, settings: TmsSettings, df=None) -> SendPlan:
    """Steps b-c: load *archive_csv* with V2's ``load_existing_csv`` (or use *df* if given, already loaded
    from that file) and list the visits on/after ``settings.start_date`` in ``settings.studies`` that are
    new, changed or need a format upgrade, newest first, capped at MAX_BUNDLES_PER_SEND (rest in
    ``later``). Writes nothing (no state, no outbox). Not configured / unreadable -> ``plan.problem``."""
    archive_csv = Path(archive_csv) if archive_csv else None
    if not settings.configured:
        return _problem_plan(MSG_NOT_SET_UP, TODO_NOT_SET_UP, archive_csv=archive_csv)
    try:
        if df is None:
            if archive_csv is None:
                return _problem_plan(MSG_NO_ARCHIVE, TODO_NO_ARCHIVE)
            df = _v2().load_existing_csv(archive_csv)
        return _plan_from_frame(df, settings, archive_csv)
    except Exception:                               # noqa: BLE001
        log.exception("Could not read the archive %s", archive_csv.name if archive_csv else "(none)")
        return _problem_plan(MSG_ARCHIVE_UNREADABLE, TODO_SUPPORT, archive_csv=archive_csv)


# ----------------------------------------------------------------------------- sending (steps d-f)

_send_lock = threading.Lock()       # one send at a time (Export All and Send now share the state file)


def _call(progress: Optional[Progress], text: str, done: int, total: int) -> None:
    if progress is None:
        return
    try:
        progress(text, done, total)
    except Exception:                               # noqa: BLE001 (a GUI callback must not stop a send)
        log.debug("Progress callback failed", exc_info=True)


def _red(result: SendResult, headline: str, what_to_do: str) -> SendResult:
    result.level, result.headline, result.what_to_do = LEVEL_ERROR, headline, what_to_do
    return result


def _outbox_problem(outbox: Optional[Path]) -> str:
    if outbox is None or not Path(outbox).is_dir():
        return MSG_OUTBOX_MISSING
    if not os.access(str(outbox), os.W_OK):
        return MSG_OUTBOX_UNWRITABLE
    return ""


def _failure_text(result: SendResult) -> Tuple[str, str]:
    failed = result.failed
    if len(failed) == 1:
        headline = MSG_VISIT_FAILED.format(label=failed[0].visit.label)
    else:
        headline = MSG_VISITS_FAILED.format(count=len(failed),
                                            labels=", ".join(f.visit.label for f in failed))
    if result.sent:
        n = len(result.sent)
        headline += MSG_OTHERS_SENT.format(count=n, visits=_plural(n, "visit", "visits"),
                                           were=_plural(n, "was", "were"))
    gave_up = any(f.attempts >= MAX_ATTEMPTS for f in failed)
    return headline, (TODO_VISIT_GAVE_UP if gave_up else TODO_VISIT_FAILED)


def _already_sent(state: State, pv: PlannedVisit) -> bool:
    """A planned visit that a send since the plan was made already covered (same data, current format)."""
    if pv.reason == REASON_RESEND:
        return False
    known = state.visits.get(pv.visit.base) or {}
    return (known.get("hash") == pv.data_hash and int(known.get("version", 0) or 0) > 0
            and state.format(pv.visit.base) >= ex.BUNDLE_FORMAT)


def _send(plan: SendPlan, settings: TmsSettings, progress: Optional[Progress],
          now: Optional[dt.datetime], result: SendResult) -> SendResult:
    if plan.problem:
        return _red(result, plan.problem, plan.what_to_do)
    if not settings.configured:
        return _red(result, MSG_NOT_SET_UP, TODO_NOT_SET_UP)
    outbox, receipts = Path(settings.outbox_dir), Path(settings.receipts_dir)
    problem = _outbox_problem(outbox)
    if problem:
        log.warning("Outbox %s is missing or not writable; nothing sent", outbox)
        return _red(result, problem, TODO_OUTBOX)
    if plan.visits and plan.df is None:
        return _red(result, MSG_ARCHIVE_UNREADABLE, TODO_SUPPORT)

    stamp = _now(now)
    total = len(plan.visits)
    _call(progress, PROGRESS_CLEANUP, 0, total)
    try:
        result.removed = cleanup_outbox(outbox, receipts, RETENTION_DAYS, now=stamp.timestamp())
    except Exception:                               # noqa: BLE001
        log.exception("Outbox clean-up failed")

    state = State()
    for base, data_hash, version in plan.adopt:
        if base in state.visits:
            continue
        # Recorded at the current BUNDLE_FORMAT, not 1 as the old exporter did: every bundle on this
        # computer was made by tms_send (SNBR_TMS_Export never ran here), so a lost state must not
        # re-send adopted visits once more as a "format upgrade".
        state.record(base, data_hash, version, ex.bundle_name(base, version), ex.BUNDLE_FORMAT)
        result.adopted.append(base)
        log.info("Recorded %s as already sent (found in the outbox or receipts)", ex.bundle_name(base, version))
    for base in getattr(plan, "_format_current", []):
        if base in state.visits:
            state.visits[base]["format"] = ex.BUNDLE_FORMAT
    archive_name = plan.archive_csv.name if plan.archive_csv else ""
    if plan.archive_csv is not None and plan.participants is not None:
        if (state.archive.get("file"), state.archive_participants) != (archive_name, plan.participants):
            log.info("Using archive %s (%s participants)", archive_name, plan.participants)
        state.archive = {"file": archive_name, "participants": plan.participants}

    v2 = _v2() if plan.visits else None
    for i, pv in enumerate(plan.visits):
        visit = pv.visit
        base = visit.base
        if _already_sent(state, pv):
            log.info("%s was already sent with this data; skipped", base)
            continue
        _call(progress, PROGRESS_BUILDING.format(id=ex.label_for(visit.study, visit.number), n=i + 1,
                                                 total=total), i, total)
        try:
            built = ex.export_bundle_result(
                plan.df, f"{visit.study}-{visit.number}", visit.day, outbox, None,
                receipts=receipts, min_version=state.version(base), v2=v2, archive_name=archive_name)
        except Exception as exc:                    # noqa: BLE001 (counted as a failure, never raised)
            n = state.record_failure(base, pv.data_hash)
            expected = isinstance(exc, ex.ExportError)
            # ExportError texts name only bundles, study IDs, dates and folders; anything else gets its
            # class name here and its traceback (log file only).
            log.error("Export of %s failed (attempt %d of %d): %s%s", base, n, MAX_ATTEMPTS,
                      exc.__class__.__name__, f": {exc}" if expected else "", exc_info=not expected)
            result.failed.append(FailedVisit(
                visit=visit, attempts=n,
                message=MSG_FAILED_VISIT_LINE.format(label=visit.label, attempt=min(n, MAX_ATTEMPTS),
                                                     max_attempts=MAX_ATTEMPTS)))
        else:
            state.record(base, pv.data_hash, built.version, built.path.name, ex.BUNDLE_FORMAT)
            result.sent.append(SentVisit(visit=visit, bundle=built.path.name, version=built.version,
                                         slide_errors=list(built.errors)))
            log.info("Sent %s (version %d, %s)%s", built.path.name, built.version, pv.reason,
                     "; slides drawn as 'could not be generated': %s"
                     % ", ".join(e.split(":")[0] for e in built.errors) if built.errors else "")
        try:
            state.save()                            # after every visit: a crash never loses a record
        except OSError:
            log.exception("Could not save state.json")
    _call(progress, PROGRESS_DONE, total, total)

    state.last_send = {"at": stamp.isoformat(timespec="seconds"),
                       "visits": [s.visit.label for s in result.sent],
                       "failed": [f.visit.label for f in result.failed],
                       "archive": archive_name}
    try:
        state.save()
    except OSError:
        log.exception("Could not save state.json")

    if result.failed:
        headline, todo = _failure_text(result)
        _red(result, headline, todo)
    elif result.sent:
        result.level, result.headline, result.what_to_do = LEVEL_OK, sent_headline(len(result.sent)), ""
    else:
        result.level, result.headline, result.what_to_do = LEVEL_INFO, MSG_NOTHING_NEW_NOW, ""
    log.info("Send finished: sent %d, failed %d, removed %d, adopted %d, later %d", len(result.sent),
             len(result.failed), len(result.removed), len(result.adopted), result.later)
    return result


def send(plan: SendPlan, settings: TmsSettings, progress: Optional[Progress] = None,
         now: Optional[dt.datetime] = None) -> SendResult:
    """Steps d-f: clean up the outbox (receipts, RETENTION_DAYS), record ``plan.adopt``, build one bundle
    per planned visit into ``settings.outbox_dir`` (MAX_ATTEMPTS per visit+hash), save the state, return
    the result with display-ready headline / what_to_do. Never raises for an expected problem."""
    result = SendResult(archive_csv=plan.archive_csv, later=plan.later, log_path=setup_logging())
    with _send_lock:
        try:
            _send(plan, settings, progress, now, result)
        except Exception:                           # noqa: BLE001 (never raise into the GUI)
            log.exception("Send failed")
            _red(result, MSG_UNEXPECTED_SOME if result.sent else MSG_UNEXPECTED, TODO_SUPPORT)
    result.finished_at = _now(now)
    return result


def _red_result(headline: str, what_to_do: str, now: Optional[dt.datetime] = None, **kw) -> SendResult:
    return SendResult(level=LEVEL_ERROR, headline=headline, what_to_do=what_to_do, log_path=setup_logging(),
                      finished_at=_now(now), **kw)


def export_all_send(df, settings: TmsSettings, progress: Optional[Progress] = None,
                    now: Optional[dt.datetime] = None) -> SendResult:
    """The Export page row: save_archive -> plan_send(saved file) -> send. Refusals come back as a red
    SendResult, never an exception."""
    setup_logging()
    try:
        if not settings.configured:
            return _red_result(MSG_NOT_SET_UP, TODO_NOT_SET_UP, now)
        saved = save_archive(df, settings, now)
        if saved.path is None:
            return _red_result(saved.refused, saved.what_to_do, now)
        plan = plan_send(saved.path, settings)          # reload the saved file (plan step b)
        result = send(plan, settings, progress, now)
    except Exception:                                   # noqa: BLE001
        log.exception("Export All send failed")
        return _red_result(MSG_UNEXPECTED, TODO_SUPPORT, now)
    if result.level == LEVEL_INFO:
        result.headline = MSG_NOTHING_NEW
    return result


def send_now(settings: TmsSettings, progress: Optional[Progress] = None,
             now: Optional[dt.datetime] = None) -> SendResult:
    """Settings tab "Send now": pick_archive(settings.archive_dir) -> plan_send -> send."""
    setup_logging()
    try:
        if not settings.configured:
            return _red_result(MSG_NOT_SET_UP, TODO_NOT_SET_UP, now)
        choice = pick_archive(settings.archive_dir)
        if choice.path is None:
            log.warning("Send now: no usable archive (%s)", choice.reason)
            return _red_result(MSG_NO_ARCHIVE, TODO_NO_ARCHIVE, now)
        plan = plan_send(choice.path, settings, df=choice.df)
        return send(plan, settings, progress, now)
    except Exception:                                   # noqa: BLE001
        log.exception("Send now failed")
        return _red_result(MSG_UNEXPECTED, TODO_SUPPORT, now)


def resend_visit(settings: TmsSettings, participant_id: str, day: dt.date,
                 progress: Optional[Progress] = None, now: Optional[dt.datetime] = None) -> SendResult:
    """Settings tab "Resend a visit...": a new ``_vN`` for one visit from the newest full archive,
    regardless of the start date and the state's hash. *participant_id*: "SNBR-195", "AA-CNP-012", "195"."""
    setup_logging()
    try:
        if not settings.configured:
            return _red_result(MSG_NOT_SET_UP, TODO_NOT_SET_UP, now)
        try:
            study, number = ex.parse_participant(participant_id)
            visit_day = ex.parse_visit_date(day)
        except ValueError:
            log.warning("Resend: the study ID or date typed could not be read")   # never log what was typed
            return _red_result(MSG_RESEND_BAD_ID, TODO_RESEND_BAD_ID, now)
        visit = Visit(study, number, visit_day)
        choice = pick_archive(settings.archive_dir)
        if choice.path is None:
            log.warning("Resend %s: no usable archive (%s)", visit.base, choice.reason)
            return _red_result(MSG_NO_ARCHIVE, TODO_NO_ARCHIVE, now)
        data_hash = ex.visit_data_hash(choice.df, study, number, visit_day)
        if not data_hash:
            log.warning("Resend %s: not in %s", visit.base, choice.path.name)
            return _red_result(MSG_RESEND_NOT_FOUND.format(label=visit.label), TODO_RESEND_NOT_FOUND, now)
        log.info("Resend of %s requested", visit.base)
        plan = SendPlan(archive_csv=choice.path, participants=choice.participants, df=choice.df,
                        visits=[PlannedVisit(visit=visit, reason=REASON_RESEND, data_hash=data_hash)])
        return send(plan, settings, progress, now)
    except Exception:                                   # noqa: BLE001
        log.exception("Resend failed")
        return _red_result(MSG_UNEXPECTED, TODO_SUPPORT, now)


def plan_for_export_page(settings: TmsSettings, df=None) -> SendPlan:
    """The "Will send: ..." line shown before Export All. With *df* (the in-memory export frame) the
    plan is made from it without saving; otherwise from the newest full archive. Writes nothing.

    With *df*, the frame goes through the same CSV round trip as Export All (written to a temporary
    file outside the archive folder, reloaded with ``load_existing_csv``, deleted), so the line lists
    what Export All will send. A frame that would fail the partial-data guard gets that problem. The
    plan returned for *df* has ``df`` None: it is a preview, ``send`` refuses it.
    """
    if not settings.configured:
        return _problem_plan(MSG_NOT_SET_UP, TODO_NOT_SET_UP)
    try:
        if df is None:
            choice = pick_archive(settings.archive_dir)
            if choice.path is None:
                return _problem_plan(MSG_NO_ARCHIVE, TODO_NO_ARCHIVE)
            return plan_send(choice.path, settings, df=choice.df)
        n, refused, todo = partial_guard(df)
        if refused:
            return _problem_plan(refused, todo, participants=n)
        fd, tmp = tempfile.mkstemp(prefix="tms_send_preview_", suffix=".csv")
        os.close(fd)
        try:
            df.to_csv(tmp, index=False)
            loaded = _v2().load_existing_csv(tmp)
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        plan = _plan_from_frame(loaded, settings, None)
        plan.df = None
        return plan
    except Exception:                                   # noqa: BLE001
        log.exception("Could not work out what will be sent")
        return _problem_plan(MSG_ARCHIVE_UNREADABLE, TODO_SUPPORT)
