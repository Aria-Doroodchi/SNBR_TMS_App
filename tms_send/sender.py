"""Plan and send TMS result bundles (ported from the outreach repo's ``tms_export/auto.py``).

Everything here is called from a worker thread or a test: no Tk, never blocks on the GUI. All writes go
to ``home_dir()`` (state, log, lock), the archive folder (``save_archive`` only) and the outbox. The
receipts folder is only read.

Flow of the Export page row (``export_all_send``), docs/TMS_APP_SEND_RESULTS_PLAN.md (outreach repo):

  a. ``save_archive``: the export frame is written to ``<archive_dir>/df_<YYYYMMDDHHMMSS>.csv``, unless it
     fails the partial-data guard (fewer than MIN_ARCHIVE_PARTICIPANTS participants, under ARCHIVE_SHARE
     of the last accepted archive's, or ending before the last accepted archive's newest visit): then
     nothing is written and nothing is sent. ``accept_archive`` (Settings, behind a warning) makes a
     smaller or older archive the accepted one when the data really is right;
  b. ``plan_send`` reloads that file with the app's own ``load_existing_csv`` (exactly what the old
     exporter read: the bundles are built from the saved file, not the in-memory frame);
  c. ... and lists the visits on/after the start date that are new, changed since their last bundle
     (-> ``_v2``, ``_v3``, ...), need a format upgrade (``needs_format_upgrade``) or had slides that could
     not be drawn (one more try, REASON_SLIDE_RETRY);
  d. ``send`` cleans up the outbox (bundles whose receipt arrived; unreceipted ones after RETENTION_DAYS,
     which the state then remembers as ``expired_undelivered``), records visits already in the
     outbox/receipts but missing from the state (adoption: a lost state file never floods the outbox),
     and builds one bundle per planned visit (``exporter``);
  e. the result comes back as a ``SendResult`` with display-ready text (the ``MSG_*`` constants below).

One send at a time, across app windows: ``exclusive()`` holds a lock file in ``home_dir()`` (created
with O_EXCL; stale after LOCK_STALE_SECONDS or when its process is gone) for the whole save + plan + send.
A second window gets MSG_BUSY. The state is re-read under the lock before each visit.

State file ``home_dir()/state.json`` (previous good copy: ``state.json.bak``, used when the file cannot
be parsed): the exporter's format (``{"schema": 1, "visits": {...}, "archive": {"file", "participants"}}``)
plus, written by this module:

* ``"last_send": {"at": ISO seconds, "visits": [labels], "failed": [labels], "archive": file name}``
  (``status.py`` reads it);
* ``"hash_spec"``: the ``exporter.HASH_SPEC`` the stored hashes use (absent = 1, the old every-column
  hash). On a change, a visit whose stored hash is the old-spec hash of the current data gets the new
  hash (no re-send); any other is genuinely changed;
* ``"start_date"``: the settings' start date, so a lost settings file does not move it
  (``settings.save_folders`` reuses it);
* ``"archive"``: also ``"newest"`` (the newest visit date of the accepted archive, for the recency
  check) and ``"accepted"`` (when ``accept_archive`` set it);
* per visit: ``"slide_errors"`` / ``"slide_retries"`` (some slides could not be drawn: tried once more),
  ``"expired_undelivered"`` (an ISO date: the bundle was deleted after RETENTION_DAYS without a receipt;
  Resend a visit... sends it again).

Log ``home_dir()/tms_send.log``: rotating (1 MB x 3), study IDs, dates, safe file names only; never data
values, never names. Archive file names other than the app's own (``exporter.log_archive_name``) are
logged as "(other file)". Failures log the exception class and where it was raised, never its message
or a traceback (both can quote a cell value).

Identity audit
    Every bundle is audited before it is written (``exporter.audit_text``): text with a long digit run
    (MRN / health card, also grouped or after an MRN/HCN/OHIP keyword) always blocks the export. No list
    of forbidden names is built here, deliberately: the app does not keep patient names in its archive.
    The archive schema (``output_column_order()``) has no name, MRN or DOB column and
    ``load_existing_csv`` drops any unknown column. The per-row free text that can reach a slide is
    neutralised before anything is drawn: ``source_file`` is relabelled "Recording N" / "Cohort
    recording N"; ``Muscle``, ``Stimulated_cortex``, ``Recorded_side`` and the CMAP table's
    ``nerve_site`` / ``muscle`` cells are allow-listed (known words only, anything else "Other"). The
    test ``test_archive_rows_carry_no_names_so_there_is_nothing_to_forbid`` fails if a name column ever
    appears; the list should then be built per visit from those rows.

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
import warnings
from contextlib import contextmanager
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
from .settings import is_writable

log = logging.getLogger("tms_send.sender")

HOME_ENV = "SNBR_TMS_SEND_HOME"     # overrides home_dir() (tests)
STATE_NAME = "state.json"
STATE_BACKUP_SUFFIX = ".bak"
LOG_NAME = "tms_send.log"
LOCK_NAME = "send.lock"
LOCK_STALE_SECONDS = 30 * 60        # a lock older than this is a leftover of a crashed window
LOGGER_NAME = "tms_send"
APP_DIR_NAME = "SNBR_TMS_App"       # same per-user folder as core.user_settings when frozen
HOME_SUBDIR = "tms_send"
LOG_MAX_BYTES = 1024 * 1024
LOG_BACKUPS = 3
KEY_COLUMNS = ("Study", "ID", "Date")
SLIDE_RETRIES = 1                   # a visit whose slides partly failed is tried once more
#: ``.<bundle>[.<pid>][.deleting].partial``: our build folders (and folders being deleted by clean-up).
PARTIAL_RE = re.compile(r"^\.(?P<name>[^.]+)(?:\.(?P<pid>\d+))?(?P<deleting>\.deleting)?\.partial$")

#: PlannedVisit.reason for a visit sent with slides that could not be drawn (one more try).
REASON_SLIDE_RETRY = "slide_retry"

#: progress(text, done, total), e.g. ("Building slides for SNBR-195 (1 of 2)…", 0, 2)
Progress = Callable[[str, int, int], None]

# ----------------------------------------------------------------------------- messages
# Every text a technician can see. Kept as constants: the techs' troubleshooting table
# (docs/TMS_RESULTS_FOR_TECHS.md) is written from them. Plain words; no data values, no names.

SUPPORT_REPORT = "Settings → TMS Results → Copy support report"
ACCEPT_HINT = f"If this data is right, ask {CONTACT_NAME} to accept it in Settings → TMS Results."

#: green. {count} {visits}: "2 visits" / "1 visit".
MSG_SENT = "Sent {count} {visits}. {they} the fellow app in about {minutes} minutes."
#: amber, Export All (the archive CSV was saved).
MSG_NOTHING_NEW = "Saved, nothing new to send."
#: amber, Send now / Resend a visit (nothing was saved).
MSG_NOTHING_NEW_NOW = "Nothing new to send."
#: amber: another app window is sending (the lock file is held). Nothing was saved or sent.
MSG_BUSY = "TMS results are being sent from another window. Try again in a minute."

#: red: the TMS Results folders were never saved.
MSG_NOT_SET_UP = "TMS results are not set up yet, so nothing was sent."
TODO_NOT_SET_UP = f"Ask {CONTACT_NAME} to set the folders in Settings → TMS Results."

#: red: partial-data guard ({count} {participants}: "3 participants" / "1 participant").
MSG_PARTIAL = "This data has only {count} {participants}, so it was not sent."
TODO_PARTIAL = "Use 'Add today's visits to the previous data frame' and export again."
#: red: at least MIN_ARCHIVE_PARTICIPANTS but under ARCHIVE_SHARE of the last accepted archive ({last}).
MSG_SHRUNK = ("This data has only {count} {participants}, far fewer than the {last} used before, "
              "so it was not sent.")
TODO_SHRUNK = f"Check that all the data is loaded and export again. {ACCEPT_HINT}"
#: red: the data's newest visit is older than the last accepted archive's ({date}, {last}: "20 Nov 2026").
MSG_OLDER = "This data ends on {date}, before the newest visit already used ({last}), so it was not sent."
TODO_OLDER = f"Load the newest data and export again. {ACCEPT_HINT}"
#: red: the frame has no Study / ID / Date columns.
MSG_NOT_TMS_DATA = "This data is not a TMS data frame, so it was not sent."

#: The Export page line before anything is attempted (plan_for_export_page): present tense.
MSG_PLAN_NOT_SET_UP = "TMS results are not set up yet, so nothing will be sent."
MSG_PLAN_NO_DATA = "There is no data to send."
TODO_PLAN_NO_DATA = "Go back and load the data first, then export again."
MSG_PLAN_PARTIAL = "This data has only {count} {participants}, so it will not be sent."
MSG_PLAN_SHRUNK = ("This data has only {count} {participants}, far fewer than the {last} used before, "
                   "so it will not be sent.")
MSG_PLAN_OLDER = ("This data ends on {date}, before the newest visit already used ({last}), "
                  "so it will not be sent.")
MSG_PLAN_NOT_TMS_DATA = "This data is not a TMS data frame, so it will not be sent."
MSG_PLAN_UNREADABLE = "The data could not be read, so it will not be sent."

#: red: outbox.
MSG_OUTBOX_MISSING = "The OneDrive outbox folder is missing, so nothing was sent."
MSG_OUTBOX_UNWRITABLE = "The OneDrive outbox folder cannot be written to, so nothing was sent."
#: red: the outbox stopped working part-way through a send.
MSG_OUTBOX_LOST = "The OneDrive outbox folder stopped working, so not every visit was sent."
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

#: red: the state file (the record of what was sent) cannot be saved.
MSG_STATE_UNSAVED = "The app could not save its record of sent visits, so nothing was sent."
MSG_STATE_UNSAVED_SOME = "The app could not save its record of sent visits, so it stopped sending."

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
#: FailedVisit.message for a folder / disk problem (not counted as a try).
MSG_FAILED_VISIT_RETRY = "{label} could not be sent; it will be tried again on the next send."
#: appended to every later headline while visits that gave up are waiting ({count} {visits}).
MSG_GAVE_UP_NOTE = " {count} earlier {visits} could not be sent, see Settings → TMS Results."
#: appended when some visits of the data could not be read at all.
MSG_UNREADABLE_NOTE = " {count} {visits} could not be read."

#: red: anything unexpected (details in the log).
MSG_UNEXPECTED = "Something went wrong, so nothing was sent."
MSG_UNEXPECTED_SOME = "Something went wrong, so not every visit was sent."
TODO_SUPPORT = f"Copy the support report ({SUPPORT_REPORT}) and send it to {CONTACT_NAME}."

#: red: Resend a visit...
MSG_RESEND_BAD_ID = "That is not a study ID, so nothing was sent."
TODO_RESEND_BAD_ID = "Type the study ID like SNBR-195 or AA-CNP-012, and the visit date."
MSG_RESEND_NOT_FOUND = "{label} is not in the saved data, so nothing was sent."
TODO_RESEND_NOT_FOUND = "Check the study ID and the visit date, then try again."

#: accept_archive (Settings → TMS Results, behind a warning).
MSG_ACCEPTED = ("This data ({count} {participants}, newest visit {date}) is now the accepted data. "
                "Nothing was sent yet.")
MSG_ACCEPT_TOO_FEW = "This data has only {count} {participants}, so it was not accepted."
MSG_ACCEPT_NOT_TMS = "This data is not a TMS data frame, so it was not accepted."
MSG_ACCEPT_UNREADABLE = "The data file could not be read, so it was not accepted."
MSG_ACCEPT_UNSAVED = "The app could not save its record, so the data was not accepted."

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


def _day_text(day: Optional[dt.date]) -> str:
    return f"{day.day} {day:%b %Y}" if day else ""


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


def lock_path() -> Path:
    return home_dir() / LOCK_NAME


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


def close_logging() -> None:
    """Close the log file and detach its handler; the next ``setup_logging`` opens it again.

    An open file cannot be deleted on Windows, so anything that removes the home folder (tests that
    simulate a lost state) closes the log first.
    """
    root = logging.getLogger(LOGGER_NAME)
    with _log_lock:
        for h in [h for h in root.handlers if getattr(h, "_tms_send", False)]:
            root.removeHandler(h)
            try:
                h.close()
            except Exception:                      # noqa: BLE001
                pass


def _log_failure(what: str, exc: BaseException, level: int = logging.ERROR) -> None:
    """Log *what* with the exception's class and location only (no message, no traceback)."""
    log.log(level, "%s: %s", what, ex.error_location(exc))


# ----------------------------------------------------------------------------- one send at a time

class LockBusy(Exception):
    """Another app window holds the send lock."""


_process_lock = threading.RLock()     # threads of this process queue here; windows meet at the file
_tls = threading.local()


def _pid_alive(pid: int) -> bool:
    """Whether process *pid* still runs. On Windows only the lock's age is used (True here)."""
    if pid <= 0 or pid == os.getpid():
        return False                      # our own leftover: this process holds _process_lock
    if os.name == "nt":
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _lock_is_stale(path: Path, now: Optional[float] = None) -> bool:
    """A lock older than LOCK_STALE_SECONDS, or whose process is gone (not judged on Windows)."""
    now = time.time() if now is None else now
    pid, at = 0, None
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(body, dict):
            pid = int(body.get("pid", 0) or 0)
            at = float(body.get("at", 0) or 0) or None
    except (OSError, ValueError, TypeError):
        pass
    if at is None:
        try:
            at = path.stat().st_mtime
        except OSError:
            return True                   # gone already
    if now - at > LOCK_STALE_SECONDS:
        return True
    return bool(pid) and not _pid_alive(pid)


def _acquire_file_lock() -> Optional[Path]:
    """Create the lock file (O_EXCL, holding pid and time). Returns its path; raises LockBusy when another
    window holds it; None when the home folder cannot be written (the state probe then refuses)."""
    path = lock_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    for _ in range(3):
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            if _lock_is_stale(path):
                log.warning("Removed a stale send lock")
                try:
                    os.unlink(path)
                except FileNotFoundError:
                    pass
                except OSError:
                    raise LockBusy() from None
                continue
            raise LockBusy() from None
        except OSError:
            return None
        try:
            os.write(fd, json.dumps({"pid": os.getpid(), "at": time.time()}).encode("utf-8"))
        finally:
            os.close(fd)
        return path
    raise LockBusy()


@contextmanager
def exclusive():
    """Hold the send lock (this process's threads queue; another app window gets LockBusy at entry).
    Re-entrant in one thread."""
    if getattr(_tls, "depth", 0):
        _tls.depth += 1
        try:
            yield
        finally:
            _tls.depth -= 1
        return
    with _process_lock:
        path = _acquire_file_lock()
        _tls.depth = 1
        try:
            yield
        finally:
            _tls.depth = 0
            if path is not None:
                try:
                    os.unlink(path)
                except OSError:
                    pass


def _busy_result(now: Optional[dt.datetime] = None, **kw) -> SendResult:
    log.info("Another window is sending; nothing done")
    return SendResult(level=LEVEL_INFO, headline=MSG_BUSY, what_to_do="", log_path=setup_logging(),
                      finished_at=_now(now), **kw)


# ----------------------------------------------------------------------------- state

def _parse_day(value) -> Optional[dt.date]:
    if isinstance(value, str) and value.strip():
        try:
            return dt.date.fromisoformat(value.strip()[:10])
        except ValueError:
            return None
    return None


class State:
    """What was exported, per visit base name (``SNBR-195_20261120``): data hash + last version.

    Same file format as the outreach exporter's state.json, plus the keys in the module docstring. A
    file that cannot be parsed is replaced by its ``.bak`` copy (the previous good state) when there is
    one (``recovered`` True).
    """

    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path) if path is not None else state_path()
        self.visits: Dict[str, dict] = {}
        self.archive: dict = {}          # last accepted archive: {"file", "participants", "newest"}
        self.last_send: dict = {}        # {"at", "visits", "failed", "archive"}
        self.hash_spec: int = ex.HASH_SPEC
        self.start_date: str = ""
        self.recovered = False
        self._load()

    @property
    def backup_path(self) -> Path:
        return self.path.with_name(self.path.name + STATE_BACKUP_SUFFIX)

    @staticmethod
    def _read(path: Path) -> Optional[dict]:
        """The parsed file; None when missing; ValueError when it cannot be read or parsed."""
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise ValueError("unreadable") from exc
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError("not a JSON object")
        return data

    def _load(self) -> None:
        try:
            data = self._read(self.path)
        except ValueError:
            try:
                data = self._read(self.backup_path)
            except ValueError:
                data = None
            if data is not None:
                self.recovered = True
                log.warning("state.json could not be read; using its previous copy (state.json.bak)")
            else:
                log.warning("state.json could not be read and there is no usable copy")
        if not data:
            return
        if isinstance(data.get("visits"), dict):
            self.visits = data["visits"]
        if isinstance(data.get("archive"), dict):
            self.archive = data["archive"]
        if isinstance(data.get("last_send"), dict):
            self.last_send = data["last_send"]
        try:
            self.hash_spec = int(data.get("hash_spec", 1) or 1)
        except (TypeError, ValueError):
            self.hash_spec = 1
        if not self.visits:
            self.hash_spec = ex.HASH_SPEC       # nothing stored: nothing to migrate
        if isinstance(data.get("start_date"), str):
            self.start_date = data["start_date"]

    @property
    def archive_participants(self) -> int:
        try:
            return int(self.archive.get("participants", 0) or 0)
        except (TypeError, ValueError):
            return 0

    @property
    def archive_newest(self) -> Optional[dt.date]:
        """The newest visit date of the last accepted archive (None before one was recorded)."""
        return _parse_day(self.archive.get("newest"))

    def known_start_date(self) -> Optional[dt.date]:
        """The start date recorded here, else the day of the first bundle sent (None: never sent)."""
        day = _parse_day(self.start_date)
        if day is not None:
            return day
        days = []
        for entry in self.visits.values():
            if isinstance(entry, dict) and int(entry.get("version", 0) or 0) > 0:
                sent = _parse_day(entry.get("exported_at"))
                if sent is not None:
                    days.append(sent)
        return min(days) if days else None

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".state-", suffix=".tmp", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                body = {"schema": 1, "visits": self.visits, "archive": self.archive,
                        "hash_spec": self.hash_spec}
                if self.last_send:
                    body["last_send"] = self.last_send
                if self.start_date:
                    body["start_date"] = self.start_date
                json.dump(body, fh, indent=1, sort_keys=True)
            self._keep_backup()
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _keep_backup(self) -> None:
        """Copy the current file to state.json.bak when it parses (the previous good copy)."""
        try:
            if self._read(self.path) is not None:
                shutil.copyfile(self.path, self.backup_path)
        except (ValueError, OSError):
            pass

    def record(self, base: str, data_hash: str, version: int, bundle: str, fmt: int = 1,
               slide_errors: bool = False) -> None:
        """``fmt``: the exporter's BUNDLE_FORMAT the bundle was made with (1 = before formats existed,
        also used for bundles adopted after the state was lost: their format is unknown).
        ``slide_errors``: some slides were drawn as "could not be generated" (tried SLIDE_RETRIES more)."""
        old = self.visits.get(base) or {}
        entry = {"hash": data_hash, "version": version, "bundle": bundle,
                 "exported_at": dt.datetime.now().isoformat(timespec="seconds"),
                 "fail_hash": "", "fail_count": 0, "format": fmt}
        if slide_errors:
            retries = 0
            if isinstance(old, dict) and old.get("hash") == data_hash and old.get("slide_errors"):
                retries = int(old.get("slide_retries", 0) or 0) + 1
            entry["slide_errors"] = True
            entry["slide_retries"] = retries
        self.visits[base] = entry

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

    def gave_up(self) -> List[str]:
        """Bases of visits that failed MAX_ATTEMPTS times (not tried again until their data changes)."""
        out = []
        for base, entry in sorted(self.visits.items()):
            try:
                if isinstance(entry, dict) and int(entry.get("fail_count", 0) or 0) >= MAX_ATTEMPTS:
                    out.append(base)
            except (TypeError, ValueError):
                continue
        return out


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


def receipt_matches(receipt: Path, bundle: Path) -> bool:
    """Whether *receipt* is the clinic's receipt for *bundle* as it is now: a JSON object (what
    ``snbr_core.tms_results.ResultsInbox._receipt_body`` writes) whose ``bundle`` is the folder's name
    and whose ``manifest_sha256`` is the sha256 of the bundle's manifest.json."""
    try:
        body = json.loads(receipt.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return False
    if not isinstance(body, dict):
        return False
    wanted = body.get("manifest_sha256")
    if not isinstance(wanted, str) or not wanted or body.get("bundle") != bundle.name:
        return False
    return wanted == _manifest_sha(bundle)


def _remove_dir(entry: Path) -> Tuple[bool, bool]:
    """Rename *entry* to ``.<name>.<pid>.deleting.partial`` (the bridge skips ``.*.partial``; a
    half-deleted folder is recognised and finished next time), then delete it.
    ``(moved, gone)``: *moved* False when the rename failed (folder locked: the bundle stays complete
    and the next send tries again); *gone* only when nothing is left."""
    target = entry.parent / f".{entry.name}.{os.getpid()}.deleting.partial"
    try:
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)
        os.rename(entry, target)
    except OSError:
        return False, False
    shutil.rmtree(target, ignore_errors=True)
    if target.exists():
        log.warning("Could not delete %s completely; the next send tries again", entry.name)
        return True, False
    return True, True


def cleanup_outbox(outbox: Path, receipts: Path, retention_days: int = RETENTION_DAYS,
                   now: Optional[float] = None, partial_max_age: float = 3600.0,
                   expired: Optional[List[str]] = None) -> List[str]:
    """Delete delivered bundles from *outbox*. Returns the names removed (gone from their place).

    Touches only direct children of *outbox* named like a bundle (``SNBR-195_20261120[_vN]``) or like
    one of our own leftover ``.<bundle>[.<pid>][.deleting].partial`` folders (build folders after
    *partial_max_age* seconds, interrupted deletes at once). A bundle is delivered when its receipt
    matches (:func:`receipt_matches`); an unreceipted one is deleted after *retention_days* and its
    name is appended to *expired* (when given). Never writes to *receipts*.
    """
    now = time.time() if now is None else now
    removed: List[str] = []
    outbox, receipts = Path(outbox), Path(receipts)
    if not outbox.is_dir():
        return removed
    receipts_ok = receipts.is_dir()
    for entry in sorted(outbox.iterdir()):
        try:
            if not entry.is_dir() or not _inside(entry, outbox):
                continue
        except OSError:
            continue
        name = entry.name
        pm = PARTIAL_RE.match(name)
        if pm:
            if not ex.BUNDLE_NAME_RE.match(pm.group("name")):
                continue
            try:
                old = now - entry.stat().st_mtime > partial_max_age
            except OSError:
                continue
            if pm.group("deleting") or old:
                shutil.rmtree(entry, ignore_errors=True)
                if not entry.exists():
                    removed.append(name)
                    log.info("Removed leftover folder %s", name)
            continue
        if not ex.BUNDLE_NAME_RE.match(name):
            continue
        manifest = entry / ex.MANIFEST_NAME
        if not manifest.is_file():
            continue                                          # not ours (we rename complete bundles)
        receipt = receipts / f"{name}.json"
        delete, why, is_expired = False, "", False
        if receipts_ok and receipt.is_file():
            if receipt_matches(receipt, entry):
                delete, why = True, "receipt received"
            else:
                log.warning("Receipt for %s does not match its manifest; keeping the bundle", name)
        if not delete:
            try:
                age_days = (now - manifest.stat().st_mtime) / 86400.0
            except OSError:
                continue
            if age_days > retention_days:
                delete, why, is_expired = True, f"older than {retention_days} days without a receipt", True
        if delete:
            moved, gone = _remove_dir(entry)
            if moved and is_expired and expired is not None:
                expired.append(name)                          # out of the outbox: never delivered
            if gone:
                removed.append(name)
                log.info("Removed bundle %s (%s)", name, why)
    return removed


# ----------------------------------------------------------------------------- visits

def _study_labels(tokens, studies: List[str]) -> List[str]:
    """The study label(s) a visit's Study cells map to, given the configured studies. A blank cell is
    the default study (``exporter.study_matches``); with the wildcard a cell names its own study
    (``exporter.canonical_study``; letters only, so it can be a bundle name)."""
    out: List[str] = []
    wildcard = "*" in studies
    for tok in tokens:
        label = ""
        if wildcard:
            code = ex.canonical_study(tok)
            label = code if code.isalpha() else ""
        else:
            for s in studies:
                if ex.study_matches(tok, s):
                    label = s
                    break
        if label and label not in out:
            out.append(label)
    return out


def _list_visits(df, studies: List[str], start_date: Optional[dt.date]) -> Tuple[List[Visit], int]:
    """``(visits, refused)``: the visits (see :func:`list_visits`) and how many were refused because the
    participant number has more than ``exporter.MAX_PARTICIPANT_DIGITS`` digits (maybe an MRN)."""
    import pandas as pd

    if df is None or df.empty or "ID" not in df.columns or "Date" not in df.columns:
        return [], 0
    work = df[[c for c in ("ID", "Date", "Study") if c in df.columns]].copy()
    work["_id"] = pd.to_numeric(work["ID"], errors="coerce")
    work["_date"] = ex._normalised_dates(work)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        work["_day"] = pd.to_datetime(work["_date"], format="%d/%m/%Y", errors="coerce")
    work = work[work["_id"].notna() & work["_day"].notna()]
    if start_date is not None:
        work = work[work["_day"] >= pd.Timestamp(start_date)]
    wanted = [str(s).strip().upper() for s in studies]
    visits = set()
    refused = 0
    for (pid, day), group in work.groupby(["_id", "_day"]):
        if pid != int(pid) or not ex.valid_participant_number(pid):
            refused += 1
            continue
        tokens = group["Study"].tolist() if "Study" in group.columns else [""]
        for label in _study_labels(tokens, wanted):
            visits.add(Visit(label, int(pid), day.date()))
    return sorted(visits, key=lambda v: (v.day, v.study, v.number), reverse=True), refused


def list_visits(df, studies: List[str], start_date: dt.date) -> List[Visit]:
    """Distinct (study, ID, visit date) with date ON or AFTER *start_date*, newest first. Participant
    numbers with more than 4 digits are never listed."""
    return _list_visits(df, studies, start_date)[0]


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
    """Distinct participants (study as study matching reads it + numeric ID) in an archive, or None
    without the key columns. "SNBR", "AASNBR", "AA-SNBR" and a blank Study cell are one study."""
    import pandas as pd

    if df is None or any(c not in df.columns for c in KEY_COLUMNS):
        return None
    ids = pd.to_numeric(df["ID"], errors="coerce")
    mask = ids.notna()
    studies = df["Study"].map(ex.canonical_study)
    return len(set(zip(studies[mask], ids[mask].astype(int))))


def newest_visit_date(df) -> Optional[dt.date]:
    """The newest visit date in an archive frame (None without a readable Date)."""
    import pandas as pd

    if df is None or "Date" not in df.columns or df.empty:
        return None
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        parsed = pd.to_datetime(ex._normalised_dates(df), format="%d/%m/%Y", errors="coerce")
    newest = parsed.max()
    return None if pd.isna(newest) else newest.date()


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


def _older_reason(newest: Optional[dt.date], last: Optional[dt.date]) -> str:
    return (f"its newest visit ({newest.isoformat() if newest else 'none'}) is older than the last "
            f"accepted archive's ({last.isoformat() if last else ''})")


@dataclass
class ArchiveChoice:
    path: Optional[Path] = None
    participants: Optional[int] = None
    df: object = None
    reason: str = ""          # no usable archive: why (plain words)
    newest: Optional[dt.date] = None


# (path, mtime_ns, size) -> (participants, newest ISO) or why it is unusable (str); files already warned
# about. Only verdicts on a file's content are cached, never "could not be loaded" (a file OneDrive held
# a moment ago is tried again).
_verdicts: Dict[tuple, object] = {}
_warned: set = set()
_pick_lock = threading.Lock()


def _v2():
    from ._v2 import load_v2

    return load_v2()


def _too_old(newest: Optional[dt.date], last: Optional[dt.date]) -> bool:
    return last is not None and (newest is None or newest < last)


def pick_archive(archive_dir: Path) -> ArchiveChoice:
    """Newest *full* CSV in *archive_dir* (the app's ``find_latest_csv`` order; >= MIN_ARCHIVE_PARTICIPANTS,
    >= ARCHIVE_SHARE of the last accepted archive's participants, and a newest visit not older than the
    last accepted archive's). Also used by the File page.

    A newer CSV that fails is skipped with one warning in the log (once per file and process: a partial
    "today only" export would otherwise make slide 4 compare against a near-empty cohort). Reads only;
    never raises.
    """
    if not archive_dir or not Path(archive_dir).is_dir():
        return ArchiveChoice(reason=REASON_NO_FOLDER)
    folder = Path(archive_dir)
    try:
        v2 = _v2()
    except Exception as exc:                        # noqa: BLE001
        _log_failure("The analysis modules could not be loaded", exc)
        return ArchiveChoice(reason=REASON_NO_FULL_CSV)
    try:
        candidates = archive_candidates(folder, getattr(v2, "csv_sort_key", None))
    except OSError as exc:
        log.warning("The archive folder is not readable: %s", exc.__class__.__name__)
        return ArchiveChoice(reason=REASON_FOLDER_UNREADABLE)
    if not candidates:
        return ArchiveChoice(reason=REASON_NO_CSV)
    state = State()
    last, last_newest = state.archive_participants, state.archive_newest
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
            cache = True
            try:
                df = v2.load_existing_csv(path)
                n = count_participants(df)
                if n is None:
                    verdict = "it is not a TMS archive (no Study / ID / Date columns)"
                else:
                    newest = newest_visit_date(df)
                    verdict = (n, newest.isoformat() if newest else "")
            except Exception as exc:                # noqa: BLE001 (any unreadable file is skipped)
                verdict = f"could not be loaded ({exc.__class__.__name__})"
                cache = False
            if cache:
                with _pick_lock:
                    _verdicts[sig] = verdict
        if isinstance(verdict, tuple):
            n, newest = verdict[0], _parse_day(verdict[1])
            if n >= need and not _too_old(newest, last_newest):
                if df is None:
                    try:
                        df = v2.load_existing_csv(path)
                    except Exception as exc:        # noqa: BLE001 (changed under us)
                        log.warning("Skipping %s: could not be loaded (%s)", ex.log_archive_name(path),
                                    exc.__class__.__name__)
                        continue
                for bad, why, warned in skipped:
                    if not warned:
                        log.warning("Skipping %s: %s; using %s", ex.log_archive_name(bad), why,
                                    ex.log_archive_name(path))
                return ArchiveChoice(path=path, participants=n, df=df, newest=newest)
            why = _partial_reason(n, last) if n < need else _older_reason(newest, last_newest)
        else:
            why = str(verdict)
        with _pick_lock:
            warned = sig in _warned
            _warned.add(sig)
        skipped.append((path, why, warned))
    for bad, why, warned in skipped:
        if not warned:
            log.warning("Skipping %s: %s; no full archive in the folder yet", ex.log_archive_name(bad), why)
    return ArchiveChoice(reason=REASON_NO_FULL_CSV)


# ----------------------------------------------------------------------------- the partial-data guard

@dataclass
class ArchiveSave:
    path: Optional[Path] = None       # the CSV written, or None when refused
    participants: Optional[int] = None
    refused: str = ""                 # partial-data guard message (shown as the red headline)
    what_to_do: str = ""


def _now(now: Optional[dt.datetime]) -> dt.datetime:
    return now if now is not None else dt.datetime.now()


GUARD_OK = ""
GUARD_NOT_TMS = "not_tms"
GUARD_TOO_FEW = "too_few"
GUARD_SHRUNK = "shrunk"
GUARD_OLDER = "older"


def _guard(df, state: Optional[State] = None) -> Tuple[str, Optional[int], Optional[dt.date], State]:
    """``(verdict, participants, newest, state)`` of the partial-data guard (one of GUARD_*)."""
    state = state or State()
    n = count_participants(df) if df is not None else 0
    if n is None:
        return GUARD_NOT_TMS, None, None, state
    newest = newest_visit_date(df)
    if n < MIN_ARCHIVE_PARTICIPANTS:
        return GUARD_TOO_FEW, n, newest, state
    if n < required_participants(state.archive_participants):
        return GUARD_SHRUNK, n, newest, state
    if _too_old(newest, state.archive_newest):
        return GUARD_OLDER, n, newest, state
    return GUARD_OK, n, newest, state


def _guard_text(verdict: str, n: Optional[int], newest: Optional[dt.date], state: State,
                preview: bool = False) -> Tuple[str, str]:
    """``(headline, what_to_do)`` for a refused guard verdict; present tense when *preview*."""
    who = _plural(n or 0, "participant", "participants")
    if verdict == GUARD_NOT_TMS:
        return (MSG_PLAN_NOT_TMS_DATA if preview else MSG_NOT_TMS_DATA), TODO_PARTIAL
    if verdict == GUARD_TOO_FEW:
        return (MSG_PLAN_PARTIAL if preview else MSG_PARTIAL).format(count=n, participants=who), TODO_PARTIAL
    if verdict == GUARD_SHRUNK:
        return ((MSG_PLAN_SHRUNK if preview else MSG_SHRUNK).format(
            count=n, participants=who, last=state.archive_participants), TODO_SHRUNK)
    if verdict == GUARD_OLDER:
        return ((MSG_PLAN_OLDER if preview else MSG_OLDER).format(
            date=_day_text(newest) or "no date", last=_day_text(state.archive_newest)), TODO_OLDER)
    return "", ""


def partial_guard(df) -> Tuple[Optional[int], str, str]:
    """``(participants, refused, what_to_do)``: *refused* is "" when *df* counts as a full archive
    (>= MIN_ARCHIVE_PARTICIPANTS, >= ARCHIVE_SHARE of the last accepted archive's participants, and a
    newest visit not older than the last accepted archive's)."""
    verdict, n, newest, state = _guard(df)
    refused, todo = _guard_text(verdict, n, newest, state)
    return n, refused, todo


def _replace_with_retry(src, dst, attempts: int = 5) -> None:
    """``os.replace`` with a few retries (OneDrive / antivirus can hold a new file for a moment)."""
    for i in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == attempts - 1:
                raise
            time.sleep(0.5 * (i + 1))


def save_archive(df, settings: TmsSettings, now: Optional[dt.datetime] = None) -> ArchiveSave:
    """Step a: write *df* (the frame the Export page sends) as ``<archive_dir>/df_<YYYYMMDDHHMMSS>.csv``
    (``to_csv(index=False)``, written to a .tmp then renamed), unless it fails the partial-data guard
    (e.g. "This data has only 3 participants, so it was not sent." / "Use 'Add today's visits to the
    previous data frame' and export again."). Never creates the archive folder (a missing folder is
    refused).
    """
    if not settings.configured:
        return ArchiveSave(refused=MSG_NOT_SET_UP, what_to_do=TODO_NOT_SET_UP)
    n, refused, todo = partial_guard(df)
    if refused:
        log.warning("Not saved or sent: the data frame failed the partial-data guard (%s participants)", n)
        return ArchiveSave(participants=n, refused=refused, what_to_do=todo)
    folder = Path(settings.archive_dir)
    if not folder.is_dir():
        log.warning("The archive folder is missing; nothing saved or sent")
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
        _replace_with_retry(tmp, final)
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


def _bundle_manifest_hash(outbox: Path, base: str, versions: List[int]) -> Tuple[int, str]:
    """``(spec, hash)`` from the manifest of the newest version of *base* still in the outbox, or
    ``(0, "")`` (no bundle there, or one made before manifests carried ``data_hash``)."""
    for ver in sorted(set(versions), reverse=True):
        manifest = Path(outbox) / ex.bundle_name(base, ver) / ex.MANIFEST_NAME
        try:
            body = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        return ex.split_manifest_data_hash(body.get("data_hash")) if isinstance(body, dict) else (0, "")
    return 0, ""


def _plan_from_frame(df, settings: TmsSettings, archive_csv: Optional[Path]) -> SendPlan:
    """The visit selection of the outreach exporter's pass, without any write."""
    v2 = _v2()
    state = State()
    plan = SendPlan(archive_csv=archive_csv, participants=count_participants(df), df=df)
    format_current: List[str] = []          # same hash, older format, nothing new to show: marked by send
    migrations: Dict[str, Tuple[str, str]] = {}     # base -> (old-spec hash, new hash): see "hash_spec"
    migrate = state.hash_spec != ex.HASH_SPEC
    visits, refused = _list_visits(df, settings.studies, settings.start_date)
    unreadable = refused
    if refused:
        log.warning("%d visit(s) skipped: the participant number has more than %d digits",
                    refused, ex.MAX_PARTICIPANT_DIGITS)
    for visit in visits:
        base = visit.base
        try:
            data_hash = ex.visit_data_hash(df, visit.study, visit.number, visit.day)
            if not data_hash:
                continue
            known = state.visits.get(base)
            known = dict(known) if isinstance(known, dict) else None
            if known and migrate:
                old = ex.visit_data_hash(df, visit.study, visit.number, visit.day, spec=state.hash_spec)
                if old and old in (known.get("hash"), known.get("fail_hash")):
                    migrations[base] = (old, data_hash)
                    if known.get("hash") == old:
                        known["hash"] = data_hash
                    if known.get("fail_hash") == old:
                        known["fail_hash"] = data_hash
            reason = REASON_NEW
            if known and known.get("hash") == data_hash:
                fmt = state.format(base)
                if known.get("slide_errors") and int(known.get("slide_retries", 0) or 0) < SLIDE_RETRIES:
                    reason = REASON_SLIDE_RETRY
                elif fmt >= ex.BUNDLE_FORMAT:
                    continue
                else:
                    try:
                        upgrade = needs_format_upgrade(v2, df, visit, fmt)
                    except Exception as exc:        # noqa: BLE001
                        _log_failure(f"Could not check {base} for a format upgrade", exc)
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
                if have:
                    # The state was lost but the visit was exported: adopt it (do not flood the outbox),
                    # unless the bundle's manifest says it was made from other data: then it is sent
                    # again as the next version.
                    spec, sent_hash = _bundle_manifest_hash(Path(settings.outbox_dir), base, have)
                    if spec == ex.HASH_SPEC and sent_hash and sent_hash != data_hash:
                        reason = REASON_CHANGED
                    else:
                        plan.adopt.append((base, data_hash, max(have)))
                        continue
            if known and known.get("fail_hash") == data_hash and \
                    int(known.get("fail_count", 0) or 0) >= MAX_ATTEMPTS:
                continue                    # waits for its data to change (or Resend a visit...)
        except Exception as exc:            # noqa: BLE001 (one unreadable visit must not block the rest)
            unreadable += 1
            _log_failure(f"Could not read the visit {base}", exc)
            continue
        if len(plan.visits) >= MAX_BUNDLES_PER_SEND:
            plan.later += 1
            continue
        plan.visits.append(PlannedVisit(visit=visit, reason=reason, data_hash=data_hash))
    plan.unreadable = unreadable
    plan._format_current = format_current           # type: ignore[attr-defined]  (read by send)
    plan._migrations = migrations                   # type: ignore[attr-defined]
    plan._spec_checked = True                       # type: ignore[attr-defined]
    plan._newest = newest_visit_date(df)            # type: ignore[attr-defined]
    return plan


def plan_send(archive_csv: Path, settings: TmsSettings, df=None) -> SendPlan:
    """Steps b-c: load *archive_csv* with V2's ``load_existing_csv`` (or use *df* if given, already loaded
    from that file) and list the visits on/after ``settings.start_date`` in ``settings.studies`` that are
    new, changed, need a format upgrade or a slide retry, newest first, capped at MAX_BUNDLES_PER_SEND
    (rest in ``later``). A visit that cannot be read is counted in ``plan.unreadable`` and skipped.
    Writes nothing (no state, no outbox). Not configured / unreadable -> ``plan.problem``."""
    archive_csv = Path(archive_csv) if archive_csv else None
    if not settings.configured:
        return _problem_plan(MSG_NOT_SET_UP, TODO_NOT_SET_UP, archive_csv=archive_csv)
    try:
        if df is None:
            if archive_csv is None:
                return _problem_plan(MSG_NO_ARCHIVE, TODO_NO_ARCHIVE)
            df = _v2().load_existing_csv(archive_csv)
        return _plan_from_frame(df, settings, archive_csv)
    except Exception as exc:                        # noqa: BLE001
        name = ex.log_archive_name(archive_csv) if archive_csv else "(none)"
        _log_failure(f"Could not read the archive {name}", exc)
        return _problem_plan(MSG_ARCHIVE_UNREADABLE, TODO_SUPPORT, archive_csv=archive_csv)


# ----------------------------------------------------------------------------- sending (steps d-f)

def _call(progress: Optional[Progress], text: str, done: int, total: int) -> None:
    if progress is None:
        return
    try:
        progress(text, done, total)
    except Exception:                               # noqa: BLE001 (a GUI callback must not stop a send)
        log.debug("Progress callback failed")


def _red(result: SendResult, headline: str, what_to_do: str) -> SendResult:
    result.level, result.headline, result.what_to_do = LEVEL_ERROR, headline, what_to_do
    return result


def _outbox_problem(outbox: Optional[Path]) -> str:
    """"" when the outbox exists and a file can really be created in it (a probe file is made and
    removed: ``settings.is_writable``; ``os.access`` is unreliable on Windows / OneDrive)."""
    try:
        if outbox is None or not Path(outbox).is_dir():
            return MSG_OUTBOX_MISSING
    except OSError:
        return MSG_OUTBOX_MISSING
    if not is_writable(Path(outbox)):
        return MSG_OUTBOX_UNWRITABLE
    return ""


def _others_sent(result: SendResult) -> str:
    if not result.sent:
        return ""
    n = len(result.sent)
    return MSG_OTHERS_SENT.format(count=n, visits=_plural(n, "visit", "visits"), were=_plural(n, "was", "were"))


def _failure_text(result: SendResult) -> Tuple[str, str]:
    failed = result.failed
    if len(failed) == 1:
        headline = MSG_VISIT_FAILED.format(label=failed[0].visit.label)
    else:
        headline = MSG_VISITS_FAILED.format(count=len(failed),
                                            labels=", ".join(f.visit.label for f in failed))
    headline += _others_sent(result)
    gave_up = any(f.attempts >= MAX_ATTEMPTS for f in failed)
    return headline, (TODO_VISIT_GAVE_UP if gave_up else TODO_VISIT_FAILED)


def _already_sent(state: State, pv: PlannedVisit) -> bool:
    """A planned visit that a send since the plan was made already covered (same data, current format,
    no slide retry still due)."""
    if pv.reason == REASON_RESEND:
        return False
    known = state.visits.get(pv.visit.base) or {}
    if not (known.get("hash") == pv.data_hash and int(known.get("version", 0) or 0) > 0
            and state.format(pv.visit.base) >= ex.BUNDLE_FORMAT):
        return False
    if pv.reason == REASON_SLIDE_RETRY:
        return not (known.get("slide_errors") and int(known.get("slide_retries", 0) or 0) < SLIDE_RETRIES)
    return True


def _is_environment_error(exc: BaseException) -> bool:
    """A folder / disk problem (OneDrive signed out, file locked, disk full): not the visit's fault, so
    not counted towards MAX_ATTEMPTS."""
    return isinstance(exc, (OSError, ex.OutboxUnavailable))


def _newer_archive(plan: SendPlan, settings: TmsSettings) -> Optional[ArchiveChoice]:
    """A full archive newer than the plan's in the archive folder (another window saved one since the
    plan was made), else None. Cheap when nothing newer is there."""
    if plan.archive_csv is None or settings.archive_dir is None:
        return None
    from .settings import same_folder

    if not same_folder(Path(plan.archive_csv).parent, Path(settings.archive_dir)):
        return None
    try:
        candidates = archive_candidates(Path(settings.archive_dir), getattr(_v2(), "csv_sort_key", None))
    except Exception:                               # noqa: BLE001
        return None
    names = [str(p) for p in candidates]
    position = names.index(str(plan.archive_csv)) if str(plan.archive_csv) in names else len(names)
    if position == 0:
        return None
    choice = pick_archive(Path(settings.archive_dir))
    if choice.path is None or str(choice.path) not in names[:position]:
        return None
    return choice


def _apply_notes(result: SendResult, state: State, unreadable: int) -> None:
    """Add the standing notes to the headline: visits that gave up earlier (not in this result's
    failures) and visits that could not be read. A green result becomes amber, with what to do."""
    shown = {f.visit.base for f in result.failed}
    gave_up = [b for b in state.gave_up() if b not in shown]
    notes, todo = [], ""
    if gave_up:
        notes.append(MSG_GAVE_UP_NOTE.format(count=len(gave_up), visits=_plural(len(gave_up), "visit", "visits")))
        todo = TODO_VISIT_GAVE_UP
    if unreadable:
        notes.append(MSG_UNREADABLE_NOTE.format(count=unreadable, visits=_plural(unreadable, "visit", "visits")))
        todo = todo or TODO_SUPPORT
    if not notes:
        return
    result.headline += "".join(notes)
    if result.level == LEVEL_OK:
        result.level = LEVEL_INFO
    if not result.what_to_do:
        result.what_to_do = todo


def _mark_expired(state: State, names: List[str], today: dt.date) -> None:
    """Remember bundles deleted after RETENTION_DAYS without a receipt (the visit's latest bundle only)."""
    for name in names:
        m = ex.BUNDLE_NAME_RE.match(name)
        if not m:
            continue
        base = f"{m.group('study')}-{m.group('num')}_{m.group('date')}"
        entry = state.visits.get(base)
        if isinstance(entry, dict) and entry.get("bundle") == name:
            entry["expired_undelivered"] = today.isoformat()
            log.warning("%s was never delivered; removed from the outbox after %d days", name, RETENTION_DAYS)


def _exclusions():
    """The saved outlier bounds and manual exclusions (tms_send.exclusions); empty when unreadable."""
    try:
        from . import exclusions

        return exclusions.load_saved()
    except Exception as exc:                        # noqa: BLE001
        _log_failure("Could not read the saved exclusions", exc, logging.WARNING)
        return {}, {}


def _send(plan: SendPlan, settings: TmsSettings, progress: Optional[Progress],
          now: Optional[dt.datetime], result: SendResult) -> SendResult:
    from . import exclusions

    if plan.problem:
        return _red(result, plan.problem, plan.what_to_do)
    if not settings.configured:
        return _red(result, MSG_NOT_SET_UP, TODO_NOT_SET_UP)
    outbox, receipts = Path(settings.outbox_dir), Path(settings.receipts_dir)
    problem = _outbox_problem(outbox)
    if problem:
        log.warning("The outbox is missing or not writable; nothing sent")
        return _red(result, problem, TODO_OUTBOX)
    if plan.visits and plan.df is None:
        return _red(result, MSG_ARCHIVE_UNREADABLE, TODO_SUPPORT)
    if not any(pv.reason == REASON_RESEND for pv in plan.visits):
        newer = _newer_archive(plan, settings)
        if newer is not None:
            log.info("A newer archive %s appeared since the plan was made; planning again",
                     ex.log_archive_name(newer.path))
            plan = plan_send(newer.path, settings, df=newer.df)
            if plan.problem:
                return _red(result, plan.problem, plan.what_to_do)
            result.archive_csv, result.later = plan.archive_csv, plan.later

    stamp = _now(now)
    state = State()
    try:
        state.save()                                # probe: the record of what is sent must be savable
    except Exception as exc:                        # noqa: BLE001
        _log_failure("Could not save state.json; nothing sent", exc)
        return _red(result, MSG_STATE_UNSAVED, TODO_SUPPORT)

    total = len(plan.visits)
    _call(progress, PROGRESS_CLEANUP, 0, total)
    expired: List[str] = []
    try:
        result.removed = cleanup_outbox(outbox, receipts, RETENTION_DAYS, now=stamp.timestamp(),
                                        expired=expired)
    except Exception as exc:                        # noqa: BLE001
        _log_failure("Outbox clean-up failed", exc)
    _mark_expired(state, expired, stamp.date())

    migrations = getattr(plan, "_migrations", {}) or {}
    for base, (old, new) in migrations.items():
        entry = state.visits.get(base)
        if isinstance(entry, dict):
            if entry.get("hash") == old:
                entry["hash"] = new
            if entry.get("fail_hash") == old:
                entry["fail_hash"] = new
    if getattr(plan, "_spec_checked", False) and state.hash_spec != ex.HASH_SPEC:
        log.info("Stored visit hashes moved to spec %d (%d unchanged visits kept)", ex.HASH_SPEC,
                 len(migrations))
        state.hash_spec = ex.HASH_SPEC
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
    if not state.start_date and settings.start_date:
        state.start_date = settings.start_date.isoformat()
    archive_name = plan.archive_csv.name if plan.archive_csv else ""
    if plan.archive_csv is not None and plan.participants is not None:
        if (state.archive.get("file"), state.archive_participants) != (archive_name, plan.participants):
            log.info("Using archive %s (%s participants)", ex.log_archive_name(archive_name), plan.participants)
        newest, kept = getattr(plan, "_newest", None), state.archive_newest
        if newest is None or (kept is not None and kept > newest):
            newest = kept
        state.archive = {"file": archive_name, "participants": plan.participants,
                         "newest": newest.isoformat() if newest else ""}
    try:
        state.save()
    except Exception as exc:                        # noqa: BLE001
        _log_failure("Could not save state.json; nothing sent", exc)
        return _red(result, MSG_STATE_UNSAVED, TODO_SUPPORT)

    saved_this_run = bool(getattr(plan, "_saved_this_run", False))
    bounds, excluded = _exclusions() if plan.visits else ({}, {})
    v2 = _v2() if plan.visits else None
    stopped = ""                                    # the headline when the loop had to stop
    for i, pv in enumerate(plan.visits):
        visit = pv.visit
        base = visit.base
        state = State()                             # re-read under the lock: another send may have run
        if _already_sent(state, pv):
            log.info("%s was already sent with this data; skipped", base)
            continue
        _call(progress, PROGRESS_BUILDING.format(id=ex.label_for(visit.study, visit.number), n=i + 1,
                                                 total=total), i, total)
        try:
            built = ex.export_bundle_result(
                plan.df, f"{visit.study}-{visit.number}", visit.day, outbox, None,
                receipts=receipts, min_version=state.version(base), v2=v2, archive_name=archive_name,
                archive_saved_this_run=saved_this_run, data_hash=pv.data_hash, outlier_bounds=bounds,
                excluded_measures=exclusions.excluded_for(excluded, visit.number))
        except Exception as exc:                    # noqa: BLE001 (counted as a failure, never raised)
            if _is_environment_error(exc):
                _log_failure(f"Export of {base} failed (folder problem, not counted as a try)", exc)
                result.failed.append(FailedVisit(visit=visit, attempts=0,
                                                 message=MSG_FAILED_VISIT_RETRY.format(label=visit.label)))
                if _outbox_problem(outbox):
                    stopped = MSG_OUTBOX_LOST
                    break
                continue
            n = state.record_failure(base, pv.data_hash)
            _log_failure(f"Export of {base} failed (attempt {n} of {MAX_ATTEMPTS})", exc)
            result.failed.append(FailedVisit(
                visit=visit, attempts=n,
                message=MSG_FAILED_VISIT_LINE.format(label=visit.label, attempt=min(n, MAX_ATTEMPTS),
                                                     max_attempts=MAX_ATTEMPTS)))
        else:
            state.record(base, pv.data_hash, built.version, built.path.name, ex.BUNDLE_FORMAT,
                         slide_errors=bool(built.errors))
            result.sent.append(SentVisit(visit=visit, bundle=built.path.name, version=built.version,
                                         slide_errors=list(built.errors)))
            log.info("Sent %s (version %d, %s)%s", built.path.name, built.version, pv.reason,
                     "; slides drawn as 'could not be generated': %s"
                     % ", ".join(e.split(":")[0] for e in built.errors) if built.errors else "")
        try:
            state.save()                            # after every visit: a crash never loses a record
        except Exception as exc:                    # noqa: BLE001
            _log_failure("Could not save state.json; sending stopped", exc)
            stopped = MSG_STATE_UNSAVED_SOME
            break
    _call(progress, PROGRESS_DONE, total, total)

    if stopped != MSG_STATE_UNSAVED_SOME:
        state = State()
    state.last_send = {"at": stamp.isoformat(timespec="seconds"),
                       "visits": [s.visit.label for s in result.sent],
                       "failed": [f.visit.label for f in result.failed],
                       "archive": archive_name}
    try:
        state.save()
    except Exception as exc:                        # noqa: BLE001
        _log_failure("Could not save state.json", exc)
        stopped = stopped or MSG_STATE_UNSAVED_SOME

    if stopped:
        _red(result, stopped + _others_sent(result),
             TODO_OUTBOX if stopped == MSG_OUTBOX_LOST else TODO_SUPPORT)
    elif result.failed:
        headline, todo = _failure_text(result)
        _red(result, headline, todo)
    elif result.sent:
        result.level, result.headline, result.what_to_do = LEVEL_OK, sent_headline(len(result.sent)), ""
    else:
        result.level, result.headline, result.what_to_do = LEVEL_INFO, MSG_NOTHING_NEW_NOW, ""
    _apply_notes(result, state, int(getattr(plan, "unreadable", 0) or 0))
    log.info("Send finished: sent %d, failed %d, removed %d, adopted %d, later %d", len(result.sent),
             len(result.failed), len(result.removed), len(result.adopted), result.later)
    return result


def send(plan: SendPlan, settings: TmsSettings, progress: Optional[Progress] = None,
         now: Optional[dt.datetime] = None) -> SendResult:
    """Steps d-f: clean up the outbox (receipts, RETENTION_DAYS), record ``plan.adopt``, build one bundle
    per planned visit into ``settings.outbox_dir`` (MAX_ATTEMPTS per visit+hash), save the state, return
    the result with display-ready headline / what_to_do. Holds the send lock (another window is
    sending: amber MSG_BUSY). Never raises for an expected problem."""
    result = SendResult(archive_csv=plan.archive_csv, later=plan.later, log_path=setup_logging())
    try:
        with exclusive():
            try:
                _send(plan, settings, progress, now, result)
            except Exception as exc:                # noqa: BLE001 (never raise into the GUI)
                _log_failure("Send failed", exc)
                _red(result, MSG_UNEXPECTED_SOME if result.sent else MSG_UNEXPECTED, TODO_SUPPORT)
    except LockBusy:
        return _busy_result(now, archive_csv=plan.archive_csv)
    result.finished_at = _now(now)
    return result


def _red_result(headline: str, what_to_do: str, now: Optional[dt.datetime] = None, **kw) -> SendResult:
    return SendResult(level=LEVEL_ERROR, headline=headline, what_to_do=what_to_do, log_path=setup_logging(),
                      finished_at=_now(now), **kw)


def export_all_send(df, settings: TmsSettings, progress: Optional[Progress] = None,
                    now: Optional[dt.datetime] = None) -> SendResult:
    """The Export page row: save_archive -> plan_send(saved file) -> send, all under the send lock.
    Refusals come back as a red SendResult (another window sending: amber MSG_BUSY, nothing saved),
    never an exception."""
    setup_logging()
    try:
        if not settings.configured:
            return _red_result(MSG_NOT_SET_UP, TODO_NOT_SET_UP, now)
        with exclusive():
            saved = save_archive(df, settings, now)
            if saved.path is None:
                return _red_result(saved.refused, saved.what_to_do, now)
            plan = plan_send(saved.path, settings)          # reload the saved file (plan step b)
            plan._saved_this_run = True                     # type: ignore[attr-defined]
            result = send(plan, settings, progress, now)
    except LockBusy:
        return _busy_result(now)
    except Exception as exc:                                # noqa: BLE001
        _log_failure("Export All send failed", exc)
        return _red_result(MSG_UNEXPECTED, TODO_SUPPORT, now)
    if result.headline.startswith(MSG_NOTHING_NEW_NOW):
        result.headline = MSG_NOTHING_NEW + result.headline[len(MSG_NOTHING_NEW_NOW):]
    return result


def send_now(settings: TmsSettings, progress: Optional[Progress] = None,
             now: Optional[dt.datetime] = None) -> SendResult:
    """Settings tab "Send now": pick_archive(settings.archive_dir) -> plan_send -> send (under the lock)."""
    setup_logging()
    try:
        if not settings.configured:
            return _red_result(MSG_NOT_SET_UP, TODO_NOT_SET_UP, now)
        with exclusive():
            choice = pick_archive(settings.archive_dir)
            if choice.path is None:
                log.warning("Send now: no usable archive (%s)", choice.reason)
                return _red_result(MSG_NO_ARCHIVE, TODO_NO_ARCHIVE, now)
            plan = plan_send(choice.path, settings, df=choice.df)
            return send(plan, settings, progress, now)
    except LockBusy:
        return _busy_result(now)
    except Exception as exc:                                # noqa: BLE001
        _log_failure("Send now failed", exc)
        return _red_result(MSG_UNEXPECTED, TODO_SUPPORT, now)


def resend_visit(settings: TmsSettings, participant_id: str, day: dt.date,
                 progress: Optional[Progress] = None, now: Optional[dt.datetime] = None) -> SendResult:
    """Settings tab "Resend a visit...": a new ``_vN`` for one visit from the newest full archive,
    regardless of the start date and the state's hash. *participant_id*: "SNBR-195", "AA-CNP-012", "195".
    Only rows of that study are used: "CNP-195" is not found when the archive has only SNBR-195."""
    setup_logging()
    try:
        if not settings.configured:
            return _red_result(MSG_NOT_SET_UP, TODO_NOT_SET_UP, now)
        try:
            study, number = ex.parse_participant(participant_id)
            visit_day = ex.parse_visit_date(day)
            if not ex.valid_participant_number(number):
                raise ValueError("participant number too long")
        except ValueError:
            log.warning("Resend: the study ID or date typed could not be read")   # never log what was typed
            return _red_result(MSG_RESEND_BAD_ID, TODO_RESEND_BAD_ID, now)
        visit = Visit(study, number, visit_day)
        with exclusive():
            choice = pick_archive(settings.archive_dir)
            if choice.path is None:
                log.warning("Resend %s: no usable archive (%s)", visit.base, choice.reason)
                return _red_result(MSG_NO_ARCHIVE, TODO_NO_ARCHIVE, now)
            data_hash = ex.visit_data_hash(choice.df, study, number, visit_day)
            if not data_hash:
                log.warning("Resend %s: not in %s", visit.base, ex.log_archive_name(choice.path))
                return _red_result(MSG_RESEND_NOT_FOUND.format(label=visit.label), TODO_RESEND_NOT_FOUND, now)
            log.info("Resend of %s requested", visit.base)
            plan = SendPlan(archive_csv=choice.path, participants=choice.participants, df=choice.df,
                            visits=[PlannedVisit(visit=visit, reason=REASON_RESEND, data_hash=data_hash)])
            plan._newest = choice.newest                    # type: ignore[attr-defined]
            return send(plan, settings, progress, now)
    except LockBusy:
        return _busy_result(now)
    except Exception as exc:                                # noqa: BLE001
        _log_failure("Resend failed", exc)
        return _red_result(MSG_UNEXPECTED, TODO_SUPPORT, now)


def accept_archive(path_or_df, settings: TmsSettings, now: Optional[dt.datetime] = None) -> SendResult:
    """Settings → TMS Results, behind a warning (admin override): record this archive (a CSV path, or a
    data frame) as the accepted one - its participant count and newest visit date become the baseline
    of the partial-data guard - WITHOUT sending anything. For data that is right although it is much
    smaller or older than the last accepted archive. Still refused below MIN_ARCHIVE_PARTICIPANTS.
    Green on success; amber MSG_BUSY while another window sends; never raises."""
    setup_logging()
    try:
        if not settings.configured:
            return _red_result(MSG_NOT_SET_UP, TODO_NOT_SET_UP, now)
        name = ""
        if isinstance(path_or_df, (str, Path)):
            path = Path(path_or_df)
            name = path.name
            try:
                df = _v2().load_existing_csv(path)
            except Exception as exc:                        # noqa: BLE001
                _log_failure(f"Accept: could not read {ex.log_archive_name(path)}", exc)
                return _red_result(MSG_ACCEPT_UNREADABLE, TODO_SUPPORT, now)
        else:
            df = path_or_df
        n = count_participants(df) if df is not None else None
        if n is None:
            return _red_result(MSG_ACCEPT_NOT_TMS, TODO_PARTIAL, now)
        who = _plural(n, "participant", "participants")
        if n < MIN_ARCHIVE_PARTICIPANTS:
            return _red_result(MSG_ACCEPT_TOO_FEW.format(count=n, participants=who), TODO_PARTIAL, now)
        newest = newest_visit_date(df)
        with exclusive():
            state = State()
            state.archive = {"file": name, "participants": n,
                             "newest": newest.isoformat() if newest else "",
                             "accepted": _now(now).isoformat(timespec="seconds")}
            try:
                state.save()
            except Exception as exc:                        # noqa: BLE001
                _log_failure("Accept: could not save state.json", exc)
                return _red_result(MSG_ACCEPT_UNSAVED, TODO_SUPPORT, now)
        log.warning("Accepted %s by hand as the archive baseline (%d participants, newest visit %s)",
                    ex.log_archive_name(name) if name else "the loaded data", n,
                    newest.isoformat() if newest else "none")
        return SendResult(level=LEVEL_OK, headline=MSG_ACCEPTED.format(
            count=n, participants=who, date=_day_text(newest) or "none"),
            what_to_do="", log_path=setup_logging(), finished_at=_now(now))
    except LockBusy:
        return _busy_result(now)
    except Exception as exc:                                # noqa: BLE001
        _log_failure("Accept failed", exc)
        return _red_result(MSG_UNEXPECTED, TODO_SUPPORT, now)


def plan_for_export_page(settings: TmsSettings, df=None) -> SendPlan:
    """The "Will send: ..." line shown before Export All, made from *df* (the in-memory frame Export All
    will save), like Export All: without a frame there is nothing to send (MSG_PLAN_NO_DATA). Writes
    nothing. Problems are worded in the present tense ("..., so it will not be sent.").

    The frame goes through the same CSV round trip as Export All (written to a temporary file outside
    the archive folder, reloaded with ``load_existing_csv``, deleted), so the line lists what Export All
    will send. A frame that would fail the partial-data guard gets that problem. The plan returned has
    ``df`` None: it is a preview, ``send`` refuses it.
    """
    if not settings.configured:
        return _problem_plan(MSG_PLAN_NOT_SET_UP, TODO_NOT_SET_UP)
    if df is None:
        return _problem_plan(MSG_PLAN_NO_DATA, TODO_PLAN_NO_DATA)
    try:
        verdict, n, newest, state = _guard(df)
        if verdict != GUARD_OK:
            refused, todo = _guard_text(verdict, n, newest, state, preview=True)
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
    except Exception as exc:                                # noqa: BLE001
        _log_failure("Could not work out what will be sent", exc)
        return _problem_plan(MSG_PLAN_UNREADABLE, TODO_SUPPORT)
