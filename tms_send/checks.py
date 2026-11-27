"""Check setup (Settings -> TMS Results). Items and wording follow docs/TMS_APP_SEND_RESULTS_PLAN.md
(outreach repo), "Check setup items". Every ``what_to_do`` that needs a person names
``tms_send.CONTACT_NAME``.

All user-facing text is a module-level constant below, so the tech guide's troubleshooting table can be
built from this file. Templates use ``str.format`` fields (``{path}``, ``{count}`` ...).

Read-only apart from a probe file that is created and removed at once in each folder to prove it can be
written to (see ``settings.is_writable``). Nothing here raises; Windows-only parts take injected
functions so they are testable anywhere.
"""

from __future__ import annotations

import datetime as dt
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable, List, Optional

from . import CONTACT_NAME, MIN_FREE_BYTES, WAITING_WARN_DAYS
from . import settings as _settings
from .model import (CHECK_FAIL, CHECK_OK, CHECK_WARN, CheckItem, DeliveryStatus, TmsSettings)

# ----------------------------------------------------------------------------- item names

ITEM_ARCHIVE = "Archive folder"
ITEM_OUTBOX = "Outbox"
ITEM_RECEIPTS = "Receipts"
ITEM_ONEDRIVE = "OneDrive"
ITEM_DELIVERY = "Delivery"
ITEM_DISK = "Disk space"
ITEM_FOLDERS = "Folders"        # only appears when two folders are the same one

# ----------------------------------------------------------------------------- what to do

WHAT_ARCHIVE = f"Ask {CONTACT_NAME} to set the archive folder in Settings → TMS Results"
WHAT_ONEDRIVE_SIGNED_IN = "Check OneDrive is signed in"
WHAT_FOLDER_MOVED = "Folder moved: Settings → TMS Results"
WHAT_SET_OUTBOX = f"Ask {CONTACT_NAME} to set the outbox folder in Settings → TMS Results"
WHAT_SET_RECEIPTS = f"Ask {CONTACT_NAME} to set the receipts folder in Settings → TMS Results"
WHAT_START_ONEDRIVE = "Start OneDrive from the Start menu and sign in"
WHAT_DELIVERY = f"The bridge computer may be off or Z: not mapped. Tell {CONTACT_NAME}."
WHAT_FREE_SPACE = "Free up space"
WHAT_DISTINCT = "Choose three different folders"

# ----------------------------------------------------------------------------- what was found

ARCHIVE_NOT_SET = "No archive folder is chosen."
ARCHIVE_MISSING = "The archive folder was not found: {path}"
ARCHIVE_NOT_WRITABLE = "The archive folder cannot be written to: {path}"
ARCHIVE_NO_FULL_CSV = "The archive folder has no complete data file yet: {path}"
ARCHIVE_OK = "Archive folder found: {path}"
ARCHIVE_OK_NOT_CHECKED = "Archive folder found and writable: {path}"

OUTBOX_NOT_SET = "No outbox folder is chosen."
OUTBOX_MISSING = "The outbox folder was not found: {path}"
OUTBOX_NOT_WRITABLE = "The outbox folder cannot be written to: {path}"
OUTBOX_NOT_IN_ONEDRIVE = "The outbox folder is not inside OneDrive: {path}"
OUTBOX_OK = "Outbox folder found: {path}"

RECEIPTS_NOT_SET = "No receipts folder is chosen."
RECEIPTS_MISSING = "The receipts folder was not found: {path}"
RECEIPTS_OK = "Receipts folder found: {path}"

FOLDERS_SAME = "{first} and {second} are the same folder."

ONEDRIVE_NOT_RUNNING = "OneDrive does not seem to be running."
ONEDRIVE_RUNNING = "OneDrive is running."
ONEDRIVE_UNKNOWN = "Not checked on this computer."

DELIVERY_NONE = "No visits are waiting for delivery."
DELIVERY_WAITING_OK = "{count} {visits} waiting for delivery, the oldest since {since}."
DELIVERY_STUCK = "{count} {visits} waiting for delivery since {since}."

DISK_OK = "{free} free on the outbox drive."
DISK_LOW = "Only {free} free on the outbox drive."
DISK_UNKNOWN = "Free space could not be read."
DISK_NO_OUTBOX = "No outbox folder to check."

# Names shown for FOLDERS_SAME.
_FOLDER_NAMES = {"archive": "Archive folder", "outbox": "Outbox", "receipts": "Receipts"}


def _ok(item: str, message: str) -> CheckItem:
    return CheckItem(item, CHECK_OK, message, "")


# ----------------------------------------------------------------------------- folder checks


def _any_csv(folder: Path) -> bool:
    try:
        return any(p.is_file() for p in folder.glob("*.csv"))
    except OSError:
        return False


def _has_full_csv(folder: Path, pick_archive_fn: Optional[Callable] = None) -> bool:
    """True when the folder holds a CSV that counts as a full archive. Uses sender.pick_archive; until it
    exists (or if it fails) falls back to "any *.csv present"."""
    try:
        if pick_archive_fn is None:
            from .sender import pick_archive as pick_archive_fn
        return pick_archive_fn(folder).path is not None
    except (NotImplementedError, ImportError):
        return _any_csv(folder)
    except Exception:
        return _any_csv(folder)


def check_archive_folder(archive: Optional[Path], look_for_csv: bool = True,
                         pick_archive_fn: Optional[Callable] = None) -> CheckItem:
    if archive is None:
        return CheckItem(ITEM_ARCHIVE, CHECK_FAIL, ARCHIVE_NOT_SET, WHAT_ARCHIVE)
    if not archive.is_dir():
        return CheckItem(ITEM_ARCHIVE, CHECK_FAIL, ARCHIVE_MISSING.format(path=archive), WHAT_ARCHIVE)
    if not _settings.is_writable(archive):
        return CheckItem(ITEM_ARCHIVE, CHECK_FAIL, ARCHIVE_NOT_WRITABLE.format(path=archive), WHAT_ARCHIVE)
    if not look_for_csv:
        return _ok(ITEM_ARCHIVE, ARCHIVE_OK_NOT_CHECKED.format(path=archive))
    if not _has_full_csv(archive, pick_archive_fn):
        return CheckItem(ITEM_ARCHIVE, CHECK_WARN, ARCHIVE_NO_FULL_CSV.format(path=archive), WHAT_ARCHIVE)
    return _ok(ITEM_ARCHIVE, ARCHIVE_OK.format(path=archive))


def check_outbox_folder(outbox: Optional[Path]) -> CheckItem:
    if outbox is None:
        return CheckItem(ITEM_OUTBOX, CHECK_FAIL, OUTBOX_NOT_SET, WHAT_SET_OUTBOX)
    if not outbox.is_dir():
        return CheckItem(ITEM_OUTBOX, CHECK_FAIL, OUTBOX_MISSING.format(path=outbox), WHAT_ONEDRIVE_SIGNED_IN)
    if not _settings.is_writable(outbox):
        return CheckItem(ITEM_OUTBOX, CHECK_FAIL, OUTBOX_NOT_WRITABLE.format(path=outbox),
                         WHAT_ONEDRIVE_SIGNED_IN)
    if not _settings.inside_onedrive(outbox):
        return CheckItem(ITEM_OUTBOX, CHECK_WARN, OUTBOX_NOT_IN_ONEDRIVE.format(path=outbox),
                         WHAT_FOLDER_MOVED)
    return _ok(ITEM_OUTBOX, OUTBOX_OK.format(path=outbox))


def check_receipts_folder(receipts: Optional[Path]) -> CheckItem:
    if receipts is None:
        return CheckItem(ITEM_RECEIPTS, CHECK_FAIL, RECEIPTS_NOT_SET, WHAT_SET_RECEIPTS)
    if not receipts.is_dir():
        return CheckItem(ITEM_RECEIPTS, CHECK_FAIL, RECEIPTS_MISSING.format(path=receipts),
                         WHAT_ONEDRIVE_SIGNED_IN)
    return _ok(ITEM_RECEIPTS, RECEIPTS_OK.format(path=receipts))


def check_distinct(archive: Optional[Path], outbox: Optional[Path],
                   receipts: Optional[Path]) -> List[CheckItem]:
    """One failing item per pair of chosen folders that are the same folder (normally none)."""
    named = (("archive", archive), ("outbox", outbox), ("receipts", receipts))
    items: List[CheckItem] = []
    for i in range(len(named)):
        for j in range(i + 1, len(named)):
            (name_a, path_a), (name_b, path_b) = named[i], named[j]
            if _settings.same_folder(path_a, path_b):
                items.append(CheckItem(
                    ITEM_FOLDERS, CHECK_FAIL,
                    FOLDERS_SAME.format(first=_FOLDER_NAMES[name_a], second=_FOLDER_NAMES[name_b]),
                    WHAT_DISTINCT))
    return items


# ----------------------------------------------------------------------------- OneDrive


def onedrive_running(platform: Optional[str] = None,
                     runner: Optional[Callable[[], str]] = None) -> Optional[bool]:
    """True/False on Windows (OneDrive.exe in the process list); None where it can't be told.

    *platform* (default ``sys.platform``) and *runner* (returns the ``tasklist`` text) are injectable so
    this is testable on any OS. The real runner hides the console window (no flash on the TMS PC)."""
    if (platform or sys.platform) != "win32":
        return None
    try:
        if runner is None:
            runner = _tasklist
        return "onedrive.exe" in (runner() or "").lower()
    except Exception:
        return None


def _tasklist() -> str:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    out = subprocess.run(
        ["tasklist", "/FI", "IMAGENAME eq OneDrive.exe", "/NH"],
        capture_output=True, text=True, timeout=15, creationflags=flags, check=False)
    return out.stdout or ""


def check_onedrive(running: Optional[bool]) -> CheckItem:
    if running is None:
        return _ok(ITEM_ONEDRIVE, ONEDRIVE_UNKNOWN)
    if running:
        return _ok(ITEM_ONEDRIVE, ONEDRIVE_RUNNING)
    return CheckItem(ITEM_ONEDRIVE, CHECK_WARN, ONEDRIVE_NOT_RUNNING, WHAT_START_ONEDRIVE)


# ----------------------------------------------------------------------------- delivery, disk


def _since(now: dt.datetime, age_days: float) -> str:
    when = now - dt.timedelta(days=age_days)
    return f"{when.day} {when:%b}"


def check_delivery(status: DeliveryStatus, now: dt.datetime) -> CheckItem:
    waiting = status.waiting
    if not waiting:
        return _ok(ITEM_DELIVERY, DELIVERY_NONE)
    count = len(waiting)
    fields = dict(count=count, visits="visit" if count == 1 else "visits",
                  since=_since(now, status.oldest_waiting_days))
    if status.oldest_waiting_days > WAITING_WARN_DAYS:
        return CheckItem(ITEM_DELIVERY, CHECK_WARN, DELIVERY_STUCK.format(**fields), WHAT_DELIVERY)
    return _ok(ITEM_DELIVERY, DELIVERY_WAITING_OK.format(**fields))


def _free_text(size: int) -> str:
    if size >= 1024 ** 3:
        return f"{size / 1024 ** 3:.1f} GB"
    return f"{size / 1024 ** 2:.0f} MB"


def _existing_ancestor(path: Path) -> Optional[Path]:
    probe = path
    for _ in range(64):
        try:
            if probe.exists():
                return probe
        except OSError:
            return None
        if probe.parent == probe:
            return None
        probe = probe.parent
    return None


def _disk_free(path: Path) -> int:
    return shutil.disk_usage(str(path)).free


def check_disk(outbox: Optional[Path], disk_free_fn: Optional[Callable[[Path], int]] = None) -> CheckItem:
    if outbox is None:
        return _ok(ITEM_DISK, DISK_NO_OUTBOX)
    where = _existing_ancestor(outbox)
    if where is None:
        return _ok(ITEM_DISK, DISK_UNKNOWN)
    try:
        free = int((disk_free_fn or _disk_free)(where))
    except Exception:
        return _ok(ITEM_DISK, DISK_UNKNOWN)
    if free < MIN_FREE_BYTES:
        return CheckItem(ITEM_DISK, CHECK_WARN, DISK_LOW.format(free=_free_text(free)), WHAT_FREE_SPACE)
    return _ok(ITEM_DISK, DISK_OK.format(free=_free_text(free)))


# ----------------------------------------------------------------------------- the checklist


def run_checks(settings: TmsSettings, now: Optional[dt.datetime] = None, *,
               onedrive_running_fn: Optional[Callable[[], Optional[bool]]] = None,
               disk_free_fn: Optional[Callable[[Path], int]] = None,
               pick_archive_fn: Optional[Callable] = None) -> List[CheckItem]:
    """Archive folder, Outbox, Receipts, OneDrive, Delivery, Disk space, in that order (plus a "Folders"
    item straight after Receipts only when two folders are the same one). The keyword arguments are for
    tests."""
    from . import status as _status

    now = now or dt.datetime.now()
    items: List[CheckItem] = [
        check_archive_folder(settings.archive_dir, True, pick_archive_fn),
        check_outbox_folder(settings.outbox_dir),
        check_receipts_folder(settings.receipts_dir),
    ]
    items.extend(check_distinct(settings.archive_dir, settings.outbox_dir, settings.receipts_dir))
    running = (onedrive_running_fn or onedrive_running)()
    items.append(check_onedrive(running))
    items.append(check_delivery(_status.delivery_status(settings, now), now))
    items.append(check_disk(settings.outbox_dir, disk_free_fn))
    return items
