"""TMS Results settings: the ``tms_*`` keys of ``core/user_settings.py`` (saved_defaults.json).

Keys: ``tms_send_enabled`` (default true), ``tms_archive_dir``, ``tms_outbox_dir``,
``tms_receipts_dir``, ``tms_start_date`` (ISO date), ``tms_studies`` (default ["SNBR", "CNP"]),
``tms_folders_saved`` (true once a user saved the folders).

The start date
--------------
It stops the first send from bundling every old visit in the archive. ``save_folders`` sets it to the day
of the FIRST successful save (visits on/after it are sent, so that day's visits are included). Later
saves keep it unless a start date is passed explicitly. Nothing here ever clears it (and
``core.user_settings.clear_all_defaults`` keeps every ``tms_*`` key). Every send also records it in the
sender's state.json, so when the settings file was lost or damaged, saving the folders again reuses the
state's start date (or the day of the first bundle sent) instead of starting from today. Until it is
set, ``TmsSettings.configured`` is False and nothing is sent.

Read-only / never raising: ``defaults``, ``load``. Writing: ``save_enabled``, ``save_folders``.
Python 3.10 compatible.
"""

from __future__ import annotations

import datetime as dt
import os
import tempfile
from pathlib import Path
from typing import List, Optional

from core import user_settings as _us

from . import DEFAULT_STUDIES, OUTBOX_FOLDER_NAME, RECEIPTS_FOLDER_NAME
from .model import CheckItem, TmsSettings


# ----------------------------------------------------------------------------- environment helpers


def onedrive_root() -> Optional[Path]:
    """%OneDriveConsumer%, else %OneDrive%, else None."""
    for var in ("OneDriveConsumer", "OneDrive"):
        value = (os.environ.get(var) or "").strip()
        if value:
            return Path(value)
    return None


def onedrive_roots() -> List[Path]:
    """Every OneDrive folder the environment names (consumer, generic, business). A folder inside any of
    them counts as "inside OneDrive"."""
    roots: List[Path] = []
    for var in ("OneDriveConsumer", "OneDrive", "OneDriveCommercial"):
        value = (os.environ.get(var) or "").strip()
        if value and Path(value) not in roots:
            roots.append(Path(value))
    return roots


def default_archive_dir() -> Path:
    """V2's archive folder: ``core.config.MEM_DIR.parent / "SNBR_CSV_Archive"`` (as gui/controller.py)."""
    from core.config import MEM_DIR

    return MEM_DIR.parent / "SNBR_CSV_Archive"


def as_path(value) -> Optional[Path]:
    """A non-empty str/Path as a Path, else None (never raises)."""
    if isinstance(value, Path):
        return value if str(value) not in ("", ".") else None
    if isinstance(value, str) and value.strip():
        return Path(value.strip())
    return None


def _norm(path: Path) -> str:
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path.absolute()
    return os.path.normcase(str(resolved)).rstrip("\\/")


def same_folder(a: Optional[Path], b: Optional[Path]) -> bool:
    return a is not None and b is not None and _norm(a) == _norm(b)


def inside_onedrive(path: Path) -> bool:
    """True when *path* is a OneDrive folder or inside one (case-insensitive on Windows)."""
    target = _norm(path)
    for root in onedrive_roots():
        base = _norm(root)
        if target == base or target.startswith(base + os.sep):
            return True
    return False


def is_writable(folder: Path) -> bool:
    """True when a file can really be created in *folder* (a probe file is made and removed at once;
    ``os.access`` is unreliable on Windows). Never raises."""
    try:
        fd, name = tempfile.mkstemp(prefix=".snbr_write_test_", dir=str(folder))
    except OSError:
        return False
    try:
        os.close(fd)
    except OSError:
        pass
    try:
        os.unlink(name)
    except OSError:
        pass
    return True


# ----------------------------------------------------------------------------- load


def defaults() -> TmsSettings:
    """First-run values (nothing saved yet): archive = default_archive_dir(), outbox/receipts =
    <OneDrive>/SNBR_TMS_Outbox and /SNBR_TMS_Receipts (None without OneDrive), start_date None,
    saved False."""
    root = onedrive_root()
    return TmsSettings(
        enabled=True,
        archive_dir=default_archive_dir(),
        outbox_dir=(root / OUTBOX_FOLDER_NAME) if root else None,
        receipts_dir=(root / RECEIPTS_FOLDER_NAME) if root else None,
        start_date=None,
        studies=list(DEFAULT_STUDIES),
        saved=False,
    )


def _parse_bool(value, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("1", "true", "yes", "on"):
            return True
        if text in ("0", "false", "no", "off"):
            return False
    return default


def _parse_date(value) -> Optional[dt.date]:
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return dt.date.fromisoformat(value.strip()[:10])
        except ValueError:
            return None
    return None


def _parse_studies(value, default: List[str]) -> List[str]:
    if isinstance(value, str):
        value = [p for p in value.replace(";", ",").split(",")]
    if not isinstance(value, (list, tuple)):
        return default
    studies: List[str] = []
    for item in value:
        if isinstance(item, str) and item.strip():
            code = item.strip().upper()
            if code not in studies:
                studies.append(code)
    return studies or default


def load() -> TmsSettings:
    """Saved values over defaults(). Malformed values fall back to the default (never raise).

    ``saved`` is True only when the folders were saved AND all three saved folder values are usable; a
    damaged settings file therefore reads as "not set up" rather than sending to default folders."""
    result = defaults()
    try:
        raw = _us.load_defaults()
    except Exception:
        return result
    result.enabled = _parse_bool(raw.get(_us.KEY_TMS_SEND_ENABLED), True)
    archive = as_path(raw.get(_us.KEY_TMS_ARCHIVE_DIR))
    outbox = as_path(raw.get(_us.KEY_TMS_OUTBOX_DIR))
    receipts = as_path(raw.get(_us.KEY_TMS_RECEIPTS_DIR))
    if archive:
        result.archive_dir = archive
    if outbox:
        result.outbox_dir = outbox
    if receipts:
        result.receipts_dir = receipts
    result.start_date = _parse_date(raw.get(_us.KEY_TMS_START_DATE))
    result.studies = _parse_studies(raw.get(_us.KEY_TMS_STUDIES), list(DEFAULT_STUDIES))
    result.saved = bool(_parse_bool(raw.get(_us.KEY_TMS_FOLDERS_SAVED), False)
                        and archive and outbox and receipts)
    return result


# ----------------------------------------------------------------------------- save


def save_enabled(enabled: bool) -> None:
    """The Export row's "save as default". Stored as an explicit boolean (False survives)."""
    _us.save_flag(_us.KEY_TMS_SEND_ENABLED, bool(enabled))


def validate_folders(archive_dir, outbox_dir, receipts_dir) -> List[CheckItem]:
    """Checks for the Change folders... Save button (no OneDrive-running / delivery checks). Any
    CHECK_FAIL item means Save is refused.

    Items: "Archive folder", "Outbox", "Receipts" (in that order), plus one more "Folders" item when two
    of the folders are the same. Whether the archive folder holds a full CSV is *not* judged here (a
    brand-new archive folder is fine); ``checks.run_checks`` reports that."""
    from . import checks

    archive, outbox, receipts = as_path(archive_dir), as_path(outbox_dir), as_path(receipts_dir)
    items = [
        checks.check_archive_folder(archive, look_for_csv=False),
        checks.check_outbox_folder(outbox),
        checks.check_receipts_folder(receipts),
    ]
    items.extend(checks.check_distinct(archive, outbox, receipts))
    return items


def _has_fail(items: List[CheckItem]) -> bool:
    from .model import CHECK_FAIL

    return any(i.level == CHECK_FAIL for i in items)


def _stored_start_date() -> Optional[dt.date]:
    try:
        return _parse_date(_us.load_defaults().get(_us.KEY_TMS_START_DATE))
    except Exception:
        return None


def _state_start_date() -> Optional[dt.date]:
    """The start date the sender's state.json remembers (or the day of its first bundle), else None."""
    try:
        from .sender import State

        return State().known_start_date()
    except Exception:                                    # noqa: BLE001
        return None


def save_folders(archive_dir, outbox_dir, receipts_dir, start_date: Optional[dt.date] = None,
                 create_missing: bool = False, today: Optional[dt.date] = None) -> List[CheckItem]:
    """Save after validate_folders passes (returns its items; nothing saved if any fails). Creates
    missing folders only with create_missing=True (the user confirmed). The first save sets
    tms_start_date = *today* (visits on/after it are sent, so today's visits are included); later saves
    keep the existing start date unless *start_date* is passed. When the settings have no start date
    but the sender's state.json has one (or has sent visits), that one is reused, not today.

    All keys are written in one atomic file write, so the folders and the start date appear together.
    """
    from . import checks

    archive, outbox, receipts = as_path(archive_dir), as_path(outbox_dir), as_path(receipts_dir)
    items = validate_folders(archive, outbox, receipts)
    if create_missing and not any(i.item == checks.ITEM_FOLDERS and i.level == "fail" for i in items):
        created = False
        for folder in (archive, outbox, receipts):
            if folder is not None and not folder.exists():
                try:
                    folder.mkdir(parents=True, exist_ok=True)
                    created = True
                except OSError:
                    pass
        if created:
            items = validate_folders(archive, outbox, receipts)
    if _has_fail(items):
        return items

    when = start_date or _stored_start_date() or _state_start_date() or (today or dt.date.today())
    _us.save_defaults(**{
        _us.KEY_TMS_ARCHIVE_DIR: str(archive),
        _us.KEY_TMS_OUTBOX_DIR: str(outbox),
        _us.KEY_TMS_RECEIPTS_DIR: str(receipts),
        _us.KEY_TMS_START_DATE: when.isoformat(),
        _us.KEY_TMS_FOLDERS_SAVED: True,
    })
    return items
