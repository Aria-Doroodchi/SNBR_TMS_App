"""TMS Results settings (stub; agent B fills it).

Keys in ``core/user_settings.py`` (saved_defaults.json): ``tms_send_enabled`` (default true),
``tms_archive_dir``, ``tms_outbox_dir``, ``tms_receipts_dir``, ``tms_start_date`` (ISO date),
``tms_studies`` (default ["SNBR", "CNP"]), ``tms_folders_saved`` (true once a user saved the folders).
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Dict, List, Optional

from .model import CheckItem, TmsSettings


def onedrive_root() -> Optional[Path]:
    """%OneDriveConsumer%, else %OneDrive%, else None."""
    raise NotImplementedError


def default_archive_dir() -> Path:
    """V2's archive folder: ``core.config.MEM_DIR.parent / "SNBR_CSV_Archive"`` (as gui/controller.py)."""
    raise NotImplementedError


def defaults() -> TmsSettings:
    """First-run values (nothing saved yet): archive = default_archive_dir(), outbox/receipts =
    <OneDrive>/SNBR_TMS_Outbox and /SNBR_TMS_Receipts (None without OneDrive), start_date None,
    saved False."""
    raise NotImplementedError


def load() -> TmsSettings:
    """Saved values over defaults(). Malformed values fall back to the default (never raise)."""
    raise NotImplementedError


def save_enabled(enabled: bool) -> None:
    """The Export row's "save as default"."""
    raise NotImplementedError


def validate_folders(archive_dir, outbox_dir, receipts_dir) -> List[CheckItem]:
    """Checks for the Change folders... Save button (no OneDrive-running / delivery checks). Any
    CHECK_FAIL item means Save is refused."""
    raise NotImplementedError


def save_folders(archive_dir, outbox_dir, receipts_dir, start_date: Optional[dt.date] = None,
                 create_missing: bool = False, today: Optional[dt.date] = None) -> List[CheckItem]:
    """Save after validate_folders passes (returns its items; nothing saved if any fails). Creates
    missing folders only with create_missing=True (the user confirmed). The first save sets
    tms_start_date = *today* (visits on/after it are sent, so today's visits are included); later saves
    keep the existing start date unless *start_date* is passed."""
    raise NotImplementedError
