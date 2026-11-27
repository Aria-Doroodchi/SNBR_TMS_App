"""Shared data types of ``tms_send`` (the contract between sender, settings, checks, status and the GUI).

Owned by the lead. Agents may *add* optional fields with defaults at the end of a dataclass if they
must, and say so in their report; never rename or remove one.

Python 3.10 compatible.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Tuple

# ----------------------------------------------------------------------------- settings


@dataclass
class TmsSettings:
    """The TMS Results settings (``core/user_settings.py`` keys ``tms_*``), already with defaults applied."""

    enabled: bool = True                       # tms_send_enabled: the Export page row's default tick
    archive_dir: Optional[Path] = None         # tms_archive_dir
    outbox_dir: Optional[Path] = None          # tms_outbox_dir
    receipts_dir: Optional[Path] = None        # tms_receipts_dir
    start_date: Optional[dt.date] = None       # tms_start_date; None until the folders are first saved
    studies: List[str] = field(default_factory=lambda: ["SNBR", "CNP"])   # tms_studies
    saved: bool = False                        # True once the folders were saved (confirmed) by a user

    @property
    def configured(self) -> bool:
        """Folders saved and a start date set: sending is possible."""
        return bool(self.saved and self.archive_dir and self.outbox_dir and self.receipts_dir
                    and self.start_date)


# ----------------------------------------------------------------------------- visits and plans


@dataclass(frozen=True)
class Visit:
    study: str          # "SNBR", "CNP"
    number: int         # 195
    day: dt.date

    @property
    def base(self) -> str:
        """Bundle base name, e.g. ``SNBR-195_20261127`` (same rule as ``exporter.bundle_base_name``)."""
        return f"{self.study}-{self.number:03d}_{self.day:%Y%m%d}"

    @property
    def label(self) -> str:
        """What techs read: ``SNBR-195 (27 Nov 2026)``."""
        return f"{self.study}-{self.number:03d} ({self.day.day} {self.day:%b %Y})"


#: Why a visit is in a plan.
REASON_NEW = "new"
REASON_CHANGED = "changed"                # rows changed since the last bundle -> next _vN
REASON_FORMAT_UPGRADE = "format_upgrade"  # sent with an older BUNDLE_FORMAT that lacks something it has
REASON_RESEND = "resend"                  # Resend a visit... (always a new _vN)


@dataclass
class PlannedVisit:
    visit: Visit
    reason: str                 # one of REASON_*
    data_hash: str


@dataclass
class SendPlan:
    """What a send would do. ``plan_send`` builds it without writing anything."""

    archive_csv: Optional[Path] = None
    participants: Optional[int] = None
    visits: List[PlannedVisit] = field(default_factory=list)    # at most MAX_BUNDLES_PER_SEND
    later: int = 0               # further visits that wait for the next send (over the per-click cap)
    adopt: List[Tuple[str, str, int]] = field(default_factory=list)
    # ^ (base, data_hash, version) of visits already in the outbox/receipts but missing from the state
    #   (state file lost): recorded as sent by ``send``, never re-bundled.
    problem: str = ""            # non-empty: nothing can be sent; one plain sentence for the tech
    what_to_do: str = ""         # with ``problem``: the fix, in plain words
    df: object = field(default=None, repr=False)   # the loaded archive frame (pandas), for ``send``
    unreadable: int = 0          # visits that could not be read (skipped; the send result says how many)

    @property
    def nothing_to_send(self) -> bool:
        return not self.problem and not self.visits

    @property
    def summary(self) -> str:
        """The Export page line: ``Will send: SNBR-195 (27 Nov 2026), CNP-012 (27 Nov 2026)`` or
        ``Nothing new to send`` (or the problem)."""
        if self.problem:
            return self.problem
        if not self.visits:
            return "Nothing new to send"
        text = "Will send: " + ", ".join(p.visit.label for p in self.visits)
        if self.later:
            text += f" (and {self.later} more on the next send)"
        return text


# ----------------------------------------------------------------------------- results

LEVEL_OK = "ok"          # green
LEVEL_INFO = "info"      # amber: saved, nothing new to send
LEVEL_ERROR = "error"    # red


@dataclass
class SentVisit:
    visit: Visit
    bundle: str                 # folder name written to the outbox, e.g. SNBR-195_20261127_v2
    version: int
    slide_errors: List[str] = field(default_factory=list)   # slides drawn as "could not draw" (logged)


@dataclass
class FailedVisit:
    visit: Visit
    message: str                # one plain sentence (no data values)
    attempts: int = 1


@dataclass
class SendResult:
    """The outcome the GUI shows. ``headline`` + ``what_to_do`` are ready to display as they are."""

    level: str = LEVEL_INFO                  # LEVEL_OK / LEVEL_INFO / LEVEL_ERROR
    headline: str = ""                       # "Sent 2 visits. They reach the fellow app in about 15 minutes."
    what_to_do: str = ""                     # empty for green
    sent: List[SentVisit] = field(default_factory=list)
    failed: List[FailedVisit] = field(default_factory=list)
    removed: List[str] = field(default_factory=list)       # bundles cleaned up (receipt / expired)
    adopted: List[str] = field(default_factory=list)       # bases recorded as sent from outbox/receipts
    archive_csv: Optional[Path] = None
    later: int = 0
    log_path: Optional[Path] = None
    finished_at: Optional[dt.datetime] = None


# ----------------------------------------------------------------------------- checks and status

CHECK_OK = "ok"
CHECK_WARN = "warn"
CHECK_FAIL = "fail"


@dataclass
class CheckItem:
    item: str            # "Archive folder", "Outbox", "Receipts", "OneDrive", "Delivery", "Disk space"
    level: str           # CHECK_OK / CHECK_WARN / CHECK_FAIL
    message: str         # what was found, plain words
    what_to_do: str = ""  # empty when ok


@dataclass
class WaitingBundle:
    bundle: str
    age_days: float


@dataclass
class DeliveryStatus:
    last_send_at: Optional[dt.datetime] = None
    last_send_visits: List[str] = field(default_factory=list)    # labels, e.g. "SNBR-195 (27 Nov 2026)"
    waiting: List[WaitingBundle] = field(default_factory=list)   # in the outbox, no receipt yet
    delivered_7d: int = 0                                        # receipts in the last 7 days
    failed: List[str] = field(default_factory=list)              # labels that hit MAX_ATTEMPTS
    expired: List[str] = field(default_factory=list)             # labels never delivered: their bundle
    #                                                              was removed after RETENTION_DAYS

    @property
    def oldest_waiting_days(self) -> float:
        return max((w.age_days for w in self.waiting), default=0.0)
