"""Plan and send TMS result bundles (stub; agent A fills it from outreach ``tms_export/auto.py``).

Everything here is called from a worker thread or a test: no Tk, never blocks on the GUI. All writes go
to ``home_dir()`` (state + log), the archive folder (``save_archive`` only) and the outbox. The receipts
folder is only read.

State file ``home_dir()/state.json``: the exporter's format (``{"schema": 1, "visits": {...},
"archive": {"file", "participants"}}``) plus one new key written by ``send``:
``"last_send": {"at": ISO seconds, "visits": [labels], "archive": file name}``. ``status.py`` reads it.

Log ``home_dir()/tms_send.log``: rotating (1 MB x 3), study IDs, dates, file names only; never data
values, never names.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional

from .model import SendPlan, SendResult, TmsSettings, Visit

HOME_ENV = "SNBR_TMS_SEND_HOME"     # overrides home_dir() (tests)
STATE_NAME = "state.json"
LOG_NAME = "tms_send.log"

#: progress(text, done, total), e.g. ("Building slides for SNBR-195 (1 of 2)...", 0, 2)
Progress = Callable[[str, int, int], None]


def home_dir() -> Path:
    """``%APPDATA%\\SNBR_TMS_App\\tms_send`` (same base as core.user_settings); $SNBR_TMS_SEND_HOME wins."""
    raise NotImplementedError


def log_path() -> Path:
    raise NotImplementedError


def setup_logging() -> Path:
    """Attach the rotating file handler to the ``tms_send`` logger once (idempotent). Returns the path."""
    raise NotImplementedError


@dataclass
class ArchiveChoice:
    path: Optional[Path] = None
    participants: Optional[int] = None
    df: object = None
    reason: str = ""          # no usable archive: why (plain words)


def pick_archive(archive_dir: Path) -> ArchiveChoice:
    """Newest *full* CSV in *archive_dir* (V2's ``find_latest_csv`` order; >= MIN_ARCHIVE_PARTICIPANTS and
    >= ARCHIVE_SHARE of the last accepted archive's participants). Also used by the File page."""
    raise NotImplementedError


@dataclass
class ArchiveSave:
    path: Optional[Path] = None       # the CSV written, or None when refused
    participants: Optional[int] = None
    refused: str = ""                 # partial-data guard message (shown as the red headline)
    what_to_do: str = ""


def save_archive(df, settings: TmsSettings, now: Optional[dt.datetime] = None) -> ArchiveSave:
    """Step a: write *df* (the frame the Export page's CSV row writes, ``controller.get_export_dataframe()``)
    as ``<archive_dir>/df_<YYYYMMDDHHMMSS>.csv`` (``to_csv(index=False)``, written to a .tmp then renamed),
    unless it fails the partial-data guard. Refusal message (exact wording):
    "This data has only 3 participants, so it was not sent." / what_to_do:
    "Use 'Add today's visits to the previous data frame' and export again."
    """
    raise NotImplementedError


def plan_send(archive_csv: Path, settings: TmsSettings, df=None) -> SendPlan:
    """Steps b-c: load *archive_csv* with V2's ``load_existing_csv`` (or use *df* if given, already loaded
    from that file) and list the visits on/after ``settings.start_date`` in ``settings.studies`` that are
    new, changed or need a format upgrade, newest first, capped at MAX_BUNDLES_PER_SEND (rest in
    ``later``). Writes nothing (no state, no outbox). Not configured / unreadable -> ``plan.problem``."""
    raise NotImplementedError


def send(plan: SendPlan, settings: TmsSettings, progress: Optional[Progress] = None,
         now: Optional[dt.datetime] = None) -> SendResult:
    """Steps d-f: clean up the outbox (receipts, RETENTION_DAYS), record ``plan.adopt``, build one bundle
    per planned visit into ``settings.outbox_dir`` (MAX_ATTEMPTS per visit+hash), save the state, return
    the result with display-ready headline / what_to_do. Never raises for an expected problem."""
    raise NotImplementedError


def export_all_send(df, settings: TmsSettings, progress: Optional[Progress] = None,
                    now: Optional[dt.datetime] = None) -> SendResult:
    """The Export page row: save_archive -> plan_send(saved file) -> send. Refusals come back as a red
    SendResult, never an exception."""
    raise NotImplementedError


def send_now(settings: TmsSettings, progress: Optional[Progress] = None,
             now: Optional[dt.datetime] = None) -> SendResult:
    """Settings tab "Send now": pick_archive(settings.archive_dir) -> plan_send -> send."""
    raise NotImplementedError


def resend_visit(settings: TmsSettings, participant_id: str, day: dt.date,
                 progress: Optional[Progress] = None, now: Optional[dt.datetime] = None) -> SendResult:
    """Settings tab "Resend a visit...": a new ``_vN`` for one visit from the newest full archive,
    regardless of the start date and the state's hash. *participant_id*: "SNBR-195", "AA-CNP-012", "195"."""
    raise NotImplementedError


def plan_for_export_page(settings: TmsSettings, df=None) -> SendPlan:
    """The "Will send: ..." line shown before Export All. With *df* (the in-memory export frame) the
    plan is made from it without saving; otherwise from the newest full archive. Writes nothing."""
    raise NotImplementedError
