"""Every folder the app remembers, in one table: what it is, which saved key holds it, how to check it.

Settings > Folders edits these through the controller. The keys and value shapes are exactly the ones the
workflow pages already save (``core.user_settings``), so there is no new storage: a change made on the
Folders tab is a change to the page's own default, and the other way round.

Headless (no GUI imports). The checks touch the disk and may be slow on a network drive, so the GUI calls
them from a worker thread; nothing here holds state.

Value shapes, by ``kind``:

* ``KIND_DIRS``  a list of folders (MEM, CSP, CMAP, Qtrac Excel exports), optionally with a "scan
  subfolders" flag saved under ``recursive_key``;
* ``KIND_DIR``   one folder (a string);
* ``KIND_FILE``  one file (the archive CSV);
* ``KIND_PAIRS`` backup pairs, ``[{"source": ..., "destination": ...}]``.
"""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

from core import user_settings as us

KIND_DIRS = "dirs"
KIND_DIR = "dir"
KIND_FILE = "file"
KIND_PAIRS = "pairs"

LEVEL_OK = "ok"
LEVEL_WARN = "warn"
LEVEL_FAIL = "fail"
LEVEL_NONE = "none"

STATUS_FOUND = "Found"
STATUS_NOT_FOUND = "Not found"
STATUS_CANT_WRITE = "Can't write here"
STATUS_NOT_SET = "Not set"
STATUS_WILL_BE_CREATED = "Not there yet (it is made when the backup runs)"

PROBE_PREFIX = ".snbr_write_test_"

# Step headings, in workflow order (the pages' own order).
STEP_IMPORT = "Import data"
STEP_EXPORT = "Export"
STEP_REDCAP = "REDCap export"
STEP_NEW_VISITS = "New-visit reports (hand-off to SRI)"
STEP_BACKUP = "Backup & Sync"
STEPS = (STEP_IMPORT, STEP_EXPORT, STEP_REDCAP, STEP_NEW_VISITS, STEP_BACKUP)


@dataclass(frozen=True)
class FolderStatus:
    """The one-line answer to "is this path usable?"."""

    level: str
    text: str

    @property
    def usable(self) -> bool:
        return self.level == LEVEL_OK


@dataclass(frozen=True)
class FolderField:
    """One saved path (or list of paths) and how it is checked."""

    slug: str
    step: str
    label: str
    hint: str
    key: str
    kind: str
    writes: bool = False          # the app writes into it, so "Can't write here" applies
    recursive_key: str = ""       # the "scan subfolders" flag, when there is one
    note: str = ""                # a short warning about what else a change affects
    quick_start_step: str = ""    # the optional Quick Start step a saved value turns back on


FIELDS: tuple[FolderField, ...] = (
    # ── Import data (the Import Settings page) ──
    FolderField(
        "mem", STEP_IMPORT, "MEM folders",
        "Folders holding the .MEM files from Qtrack sessions. Add as many as you need.",
        us.KEY_MEM_DIR, KIND_DIRS, recursive_key=us.KEY_MEM_RECURSIVE,
        note="Also used by Quick Start and by Prepare reports for new visits.",
    ),
    FolderField(
        "xlsx", STEP_IMPORT, "Qtrac Excel export folders",
        "Folders holding the per-stimulus .xlsx exports from QtracP (optional).",
        us.KEY_XLSX_DIR, KIND_DIRS, recursive_key=us.KEY_XLSX_RECURSIVE,
    ),
    FolderField(
        "csp", STEP_IMPORT, "CSP MEM folders",
        "Folders holding the CSP-specific .MEM files (optional).",
        us.KEY_CSP_DIR, KIND_DIRS, recursive_key=us.KEY_CSP_RECURSIVE,
    ),
    FolderField(
        "cmap", STEP_IMPORT, "CMAP folders",
        "Folders holding the nerve-conduction .pdf or .docx files (optional).",
        us.KEY_CMAP_DIR, KIND_DIRS, recursive_key=us.KEY_CMAP_RECURSIVE,
    ),
    FolderField(
        "csv", STEP_IMPORT, "Archive CSV (full data frame)",
        "The .csv this app exported on a previous run, to build on instead of re-parsing everything.",
        us.KEY_CSV_FILE, KIND_FILE,
        note="The TMS results archive folder is set separately in TMS Results.",
    ),
    # ── Export ──
    FolderField(
        "export_csv", STEP_EXPORT, "CSV export folder",
        "Where exported .csv files are saved.",
        us.KEY_EXPORT_CSV, KIND_DIR, writes=True, quick_start_step=us.STEP_EXPORT_CSV,
    ),
    FolderField(
        "export_pdf", STEP_EXPORT, "PDF export folder",
        "Where exported .pdf reports are saved.",
        us.KEY_EXPORT_PDF, KIND_DIR, writes=True, quick_start_step=us.STEP_EXPORT_PDF,
    ),
    # ── REDCap export ──
    FolderField(
        "redcap_data", STEP_REDCAP, "REDCap data folder",
        "Holds the REDCap data export (SNBR_DATA_<date>.csv).",
        us.KEY_REDCAP_DATA_DIR, KIND_DIR, quick_start_step=us.STEP_REDCAP,
    ),
    FolderField(
        "redcap_dict", STEP_REDCAP, "REDCap dictionary folder",
        "Holds the REDCap data dictionary.",
        us.KEY_REDCAP_DICT_DIR, KIND_DIR, quick_start_step=us.STEP_REDCAP,
    ),
    FolderField(
        "redcap_template", STEP_REDCAP, "REDCap template folder",
        "Holds the REDCap import template.",
        us.KEY_REDCAP_TEMPLATE_DIR, KIND_DIR, quick_start_step=us.STEP_REDCAP,
    ),
    FolderField(
        "redcap_export", STEP_REDCAP, "REDCap export folder",
        "Where the REDCap import file is saved.",
        us.KEY_REDCAP_EXPORT_DIR, KIND_DIR, writes=True, quick_start_step=us.STEP_REDCAP,
    ),
    FolderField(
        "redcap_xlsx", STEP_REDCAP, "REDCap change-report folder",
        "Where the .xlsx report of what changed is saved (optional).",
        us.KEY_REDCAP_XLSX_DIR, KIND_DIR, writes=True,
    ),
    # ── New-visit reports ──
    FolderField(
        "handoff_export", STEP_NEW_VISITS, "This app writes its list to",
        "Folder for exported_by_lab.jsonl.",
        us.KEY_HANDOFF_LIST_EXPORT_DIR, KIND_DIR, writes=True,
        note="The dispatch app reads this folder too; change it there to match.",
    ),
    FolderField(
        "handoff_import", STEP_NEW_VISITS, "This app reads SRI's list from",
        "Folder holding sent_by_sri.jsonl.",
        us.KEY_HANDOFF_LIST_IMPORT_DIR, KIND_DIR,
        note="The dispatch app writes to this folder; change it there to match.",
    ),
    FolderField(
        "handoff_reports", STEP_NEW_VISITS, "Export new-visit reports to",
        "One report_<Study>_<ID>_<date>.pdf per visit.",
        us.KEY_HANDOFF_REPORTS_DIR, KIND_DIR, writes=True,
        note="The dispatch app reads the reports from this folder; change it there to match.",
    ),
    # ── Backup & Sync ──
    FolderField(
        "sync", STEP_BACKUP, "Backup pairs",
        "Each pair copies new files from the source folder to the destination folder.",
        us.KEY_SYNC_PAIRS, KIND_PAIRS, writes=True, quick_start_step=us.STEP_SYNC,
    ),
)

_BY_SLUG = {f.slug: f for f in FIELDS}


def field(slug: str) -> FolderField:
    return _BY_SLUG[slug]


def fields_by_step() -> list[tuple[str, list[FolderField]]]:
    """``[(step heading, [fields])]`` in workflow order."""
    return [(step, [f for f in FIELDS if f.step == step]) for step in STEPS]


# ── Reading and writing the saved values ─────────────────────────────────────────────────────────


def _clean(text) -> str:
    return str(text).strip() if text is not None else ""


def normalise(f: FolderField, value):
    """*value* in the shape the page saves (strings stripped, empties and repeats dropped)."""
    if f.kind == KIND_DIRS:
        if isinstance(value, str):
            value = [value]
        seen: list[str] = []
        for item in value or []:
            text = _clean(item)
            if text and text not in seen:
                seen.append(text)
        return seen
    if f.kind == KIND_PAIRS:
        pairs = []
        for item in value or []:
            if isinstance(item, dict):
                src, dst = _clean(item.get("source")), _clean(item.get("destination"))
            else:
                src, dst = _clean(item[0]), _clean(item[1])
            if src and dst:
                pairs.append({"source": src, "destination": dst})
        return pairs
    return _clean(value)


def read_value(f: FolderField, defaults: dict | None = None):
    """The saved value of *f* (``[]`` or ``""`` when unset)."""
    saved = us.load_defaults() if defaults is None else defaults
    raw = saved.get(f.key, [] if f.kind in (KIND_DIRS, KIND_PAIRS) else "")
    if f.kind == KIND_PAIRS and not isinstance(raw, list):
        raw = []
    return normalise(f, raw)


def read_recursive(f: FolderField, defaults: dict | None = None) -> bool:
    if not f.recursive_key:
        return False
    saved = us.load_defaults() if defaults is None else defaults
    return bool(saved.get(f.recursive_key, False))


def save_value(f: FolderField, value, recursive: bool = False) -> None:
    """Persist *value* under the page's own key (an empty one clears it)."""
    value = normalise(f, value)
    to_save = {f.key: value}
    if f.recursive_key:
        # save_defaults drops a falsy value, which is how an unticked box reads back as "off".
        to_save[f.recursive_key] = bool(recursive) and bool(value)
    us.save_defaults(**to_save)


def clear_value(f: FolderField) -> None:
    us.save_defaults(**{f.key: ""} | ({f.recursive_key: False} if f.recursive_key else {}))


# ── Checking a path ──────────────────────────────────────────────────────────────────────────────


def can_write(folder: Path) -> bool:
    """True when a file can really be created in *folder* (made and removed at once).

    ``os.access`` is not used: it says nothing reliable about a network share or a OneDrive folder.
    """
    try:
        fd, name = tempfile.mkstemp(prefix=PROBE_PREFIX, dir=str(folder))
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


def folder_part(value: str) -> str:
    """The folder of an export default: older versions saved a whole file name there."""
    value = _clean(value)
    if value and Path(value).suffix.lower() in (".csv", ".pdf") and not Path(value).is_dir():
        return str(Path(value).parent)
    return value


def check_dir(path: str, writes: bool = False) -> FolderStatus:
    path = _clean(path)
    if not path:
        return FolderStatus(LEVEL_NONE, STATUS_NOT_SET)
    try:
        folder = Path(path)
        if not folder.is_dir():
            return FolderStatus(LEVEL_FAIL, STATUS_NOT_FOUND)
        if writes and not can_write(folder):
            return FolderStatus(LEVEL_FAIL, STATUS_CANT_WRITE)
    except OSError:
        return FolderStatus(LEVEL_FAIL, STATUS_NOT_FOUND)
    return FolderStatus(LEVEL_OK, STATUS_FOUND)


def check_file(path: str) -> FolderStatus:
    path = _clean(path)
    if not path:
        return FolderStatus(LEVEL_NONE, STATUS_NOT_SET)
    try:
        found = Path(path).is_file()
    except OSError:
        found = False
    return FolderStatus(LEVEL_OK if found else LEVEL_FAIL, STATUS_FOUND if found else STATUS_NOT_FOUND)


def check_destination(path: str) -> FolderStatus:
    """A backup destination: the backup makes it when it is missing, so a missing one with a folder
    above it that can be written to is fine."""
    path = _clean(path)
    if not path:
        return FolderStatus(LEVEL_NONE, STATUS_NOT_SET)
    try:
        folder = Path(path)
        if folder.is_dir():
            return check_dir(path, writes=True)
        parent = folder.parent
        if parent != folder and parent.is_dir() and can_write(parent):
            return FolderStatus(LEVEL_WARN, STATUS_WILL_BE_CREATED)
    except OSError:
        pass
    return FolderStatus(LEVEL_FAIL, STATUS_NOT_FOUND)


def check_pair(source: str, destination: str) -> FolderStatus:
    src = check_dir(source)
    dst = check_destination(destination)
    level = LEVEL_OK
    for status in (src, dst):
        if status.level == LEVEL_FAIL:
            level = LEVEL_FAIL
        elif status.level == LEVEL_NONE and level != LEVEL_FAIL:
            level = LEVEL_FAIL
        elif status.level == LEVEL_WARN and level == LEVEL_OK:
            level = LEVEL_WARN
    return FolderStatus(level, f"Source: {src.text} · Destination: {dst.text}")


def check_item(f: FolderField, item) -> FolderStatus:
    """The status of one row of *f*: a folder or file string, or a ``(source, destination)`` pair."""
    if f.kind == KIND_PAIRS:
        source, destination = item
        return check_pair(source, destination)
    if f.kind == KIND_FILE:
        return check_file(item)
    if f.slug in ("export_csv", "export_pdf"):
        item = folder_part(item)
    return check_dir(item, writes=f.writes)


def problems(f: FolderField, value) -> list[str]:
    """Why *value* cannot be saved for *f* (empty list = fine; an empty value is always fine, it clears)."""
    found: list[str] = []
    if f.kind == KIND_PAIRS:
        for item in value or []:
            src = _clean(item.get("source") if isinstance(item, dict) else item[0])
            dst = _clean(item.get("destination") if isinstance(item, dict) else item[1])
            if bool(src) != bool(dst):
                found.append(f"{f.label}: each pair needs both a source and a destination.")
    value = normalise(f, value)
    if f.kind == KIND_PAIRS:
        rows = [(p["source"], p["destination"]) for p in value]
    elif f.kind == KIND_DIRS:
        rows = list(value)
    else:
        rows = [value] if value else []
    for row in rows:
        status = check_item(f, row)
        if status.level != LEVEL_FAIL:
            continue
        shown = f"{row[0]} -> {row[1]}" if f.kind == KIND_PAIRS else row
        found.append(f"{f.label}: {status.text}: {shown}")
    return found
