"""Persist user-selected default paths across sessions.

Settings are stored as a small JSON file in the app's own directory
so they travel with the project folder on lab machines.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

_APP_NAME = "SNBR_TMS_App"


def _resolve_settings_file() -> Path:
    """Return where user settings are read from / written to.

    In development the file lives next to this module (repo-local). In a frozen
    PyInstaller build ``__file__`` points inside the bundle — which for a
    ``--onefile`` exe is a temporary directory that is wiped on exit — so
    settings would never persist. When frozen we therefore write to a stable,
    per-user, writable location instead:

    * Windows: ``%APPDATA%\\SNBR_TMS_App\\saved_defaults.json``
    * macOS:   ``~/Library/Application Support/SNBR_TMS_App/saved_defaults.json``
    * Linux:   ``$XDG_CONFIG_HOME/SNBR_TMS_App/saved_defaults.json``
    """
    if not getattr(sys, "frozen", False):
        return Path(__file__).resolve().parent / "saved_defaults.json"

    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or os.environ.get("LOCALAPPDATA") or str(Path.home())
        return Path(base) / _APP_NAME / "saved_defaults.json"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / _APP_NAME / "saved_defaults.json"
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / _APP_NAME / "saved_defaults.json"


_SETTINGS_FILE = _resolve_settings_file()

# Keys used in the JSON file.
KEY_MEM_DIR = "mem_dir"
KEY_CSP_DIR = "csp_dir"
KEY_CMAP_DIR = "cmap_dir"
KEY_CSV_FILE = "csv_file"
# Per-field "scan subfolders" toggle. Saved when the user ticks "Save as
# default" for that section. Default OFF — only the selected folders are
# scanned; the user opts in to recursing into subdirectories.
KEY_MEM_RECURSIVE = "mem_recursive"
KEY_CSP_RECURSIVE = "csp_recursive"
KEY_CMAP_RECURSIVE = "cmap_recursive"
# QtracP per-stimulus Excel exports (one .xlsx per recording, matched to its
# .MEM by the acquisition token). Optional: they only add the individual
# pulses behind the profile graphs. Same shape as the other folder fields.
KEY_XLSX_DIR = "xlsx_dir"
KEY_XLSX_RECURSIVE = "xlsx_recursive"
# Whether the profile graphs draw those individual pulses. Saved from the
# Visualization page's "Save as default"; unset means off. A saved "on" with
# no matching workbook falls back to the .MEM values alone.
KEY_PLOT_PULSES = "plot_pulse_variability"
KEY_EXPORT_CSV = "export_csv_path"
KEY_EXPORT_PDF = "export_pdf_path"
KEY_SYNC_PAIRS = "sync_pairs"
# Per-participant tests excluded from cohort averages (and blanked in the
# exported CSV). Stored as a mapping of participant ID (string) -> list of
# test keys, e.g. {"123": ["t_sicf", "rmt"]}.
KEY_EXCLUDED_MEASUREMENTS = "excluded_measurements"
# Legacy whole-participant exclusion list (kept for one-way migration into
# KEY_EXCLUDED_MEASUREMENTS). Stored as a list of integers.
KEY_EXCLUDED_PARTICIPANTS = "excluded_participants"
# Cohort-wide outlier cutoffs per measure. Any participant-visit whose average
# for a measure falls outside the [lower, upper] range is excluded from the
# cohort averages (and blanked in the exported CSV), cohort-wide. Stored as a
# mapping of measure key -> {"lower": float|None, "upper": float|None}, e.g.
# {"rmt": {"lower": 30, "upper": 90}, "t_sici": {"lower": null, "upper": 2.5}}.
KEY_OUTLIER_BOUNDS = "outlier_bounds"
# Optional workflow pages the user has chosen to skip in the linear Next/Back
# flow ("Skip this page in future runs"). Stored as a list of page-name
# strings, e.g. ["exclusion"]. Skipped pages stay reachable from the toolbar
# page-jump dropdown.
KEY_SKIPPED_PAGES = "skipped_pages"
# Which Data Import mode Quick Start (and Complete All) should use. Stored as
# one of the DATA_MODE_* slugs below rather than the page's radio value, which
# is a UI detail. Unset means "keep the historical behaviour": load the archive
# .csv, re-parsing instead when its schema is out of date.
KEY_DATA_MODE = "data_mode"
DATA_MODE_ARCHIVE_AS_IS = "archive_as_is"
DATA_MODE_ARCHIVE_PLUS_NEW = "archive_plus_new"
DATA_MODE_FULL_PARSE = "full_parse"
# The archive .csv plus a parse of the visits recorded on the day the app runs.
DATA_MODE_TODAY_ONLY = "today_only"
DATA_MODES = (
    DATA_MODE_ARCHIVE_AS_IS,
    DATA_MODE_ARCHIVE_PLUS_NEW,
    DATA_MODE_FULL_PARSE,
    DATA_MODE_TODAY_ONLY,
)

# Optional Quick Start steps the user has turned off, as a list of the STEP_*
# slugs below. A step is turned off by ticking its "save as default" control
# with the path field left empty: there is no folder to write to, so the step
# has nothing to do. Only these five are optional — the rest build the report.
KEY_SKIPPED_STEPS = "skipped_quick_start_steps"
STEP_EXPORT_CSV = "export_csv"
STEP_EXPORT_PDF = "export_pdf"
STEP_EMAIL = "email"
STEP_REDCAP = "redcap"
STEP_SYNC = "sync"
QUICK_START_STEPS = (
    STEP_EXPORT_CSV,
    STEP_EXPORT_PDF,
    STEP_EMAIL,
    STEP_REDCAP,
    STEP_SYNC,
)

# Graphs Quick Start puts in the report, as a list of GRAPH_REGISTRY keys.
# Unset means "every graph the participant has data for", the original rule.
KEY_SELECTED_GRAPHS = "selected_graphs"

# "Prepare reports for new visits" -- the hand-off to SRI (see handoff/).
# Folders, not files: the two list files have fixed names. This app writes
# exported_by_lab.jsonl into the export folder and reads SRI's
# sent_by_sri.jsonl from the import folder; the reports go to their own folder.
KEY_HANDOFF_LIST_EXPORT_DIR = "handoff_list_export_dir"
KEY_HANDOFF_LIST_IMPORT_DIR = "handoff_list_import_dir"
KEY_HANDOFF_REPORTS_DIR = "handoff_reports_dir"
# The graphs a new-visit report carries, as GRAPH_REGISTRY keys, chosen apart
# for a participant's first visit and for a follow-up. Unset means the
# defaults in AppController.default_handoff_graphs.
KEY_HANDOFF_GRAPHS_ONE_VISIT = "handoff_graphs_one_visit"
KEY_HANDOFF_GRAPHS_MULTI_VISIT = "handoff_graphs_multi_visit"

KEY_REDCAP_DATA_DIR = "redcap_data_dir"
KEY_REDCAP_DICT_DIR = "redcap_dict_dir"
KEY_REDCAP_TEMPLATE_DIR = "redcap_template_dir"
KEY_REDCAP_EXPORT_DIR = "redcap_export_dir"
KEY_REDCAP_XLSX_DIR = "redcap_xlsx_dir"

# Email defaults
KEY_SMTP_HOST = "smtp_host"
KEY_SMTP_PORT = "smtp_port"
KEY_EMAIL_USERNAME = "email_username"
KEY_EMAIL_FROM = "email_from"
KEY_EMAIL_DEFAULT_TO = "email_default_to"
KEY_EMAIL_DEFAULT_CC = "email_default_cc"
KEY_EMAIL_DEFAULT_BCC = "email_default_bcc"
KEY_EMAIL_SUBJECT = "email_subject"
KEY_EMAIL_BODY = "email_body"
KEY_EMAIL_REMEMBER_PASSWORD = "email_remember_password"

# "Send TMS results to the clinic" (tms_send/). Folders are plain strings; the start date is an ISO
# date (YYYY-MM-DD) that tms_send.settings sets on the first save and never clears; studies is a list.
# The two booleans are stored as real JSON booleans through ``save_flag`` below, because
# ``save_defaults`` drops falsy values (a saved False would read back as the default).
KEY_TMS_SEND_ENABLED = "tms_send_enabled"
KEY_TMS_ARCHIVE_DIR = "tms_archive_dir"
KEY_TMS_OUTBOX_DIR = "tms_outbox_dir"
KEY_TMS_RECEIPTS_DIR = "tms_receipts_dir"
KEY_TMS_START_DATE = "tms_start_date"
KEY_TMS_STUDIES = "tms_studies"
KEY_TMS_FOLDERS_SAVED = "tms_folders_saved"


def _read() -> dict:
    if _SETTINGS_FILE.exists():
        try:
            data = json.loads(_SETTINGS_FILE.read_text(encoding="utf-8"))
        except (ValueError, OSError):       # JSONDecodeError / UnicodeDecodeError are ValueErrors
            return {}                       # (_write keeps a copy of an unparseable file first)
        return data if isinstance(data, dict) else {}
    return {}


def _keep_unreadable_copy() -> None:
    """Before a write replaces a settings file that cannot be parsed, copy it to
    ``saved_defaults.json.corrupt-<YYYYMMDD-HHMMSS>`` so its contents (folders, the TMS start date) can
    still be recovered by hand. A file that parses, or is missing, is left alone."""
    try:
        if not _SETTINGS_FILE.exists():
            return
        json.loads(_SETTINGS_FILE.read_text(encoding="utf-8"))
        return
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        pass
    except OSError:
        return
    from datetime import datetime

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = _SETTINGS_FILE.with_name(f"{_SETTINGS_FILE.name}.corrupt-{stamp}")
    try:
        if not target.exists():
            import shutil

            shutil.copyfile(_SETTINGS_FILE, target)
    except OSError:
        pass


def _write(data: dict) -> None:
    _SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    _keep_unreadable_copy()
    # Atomic write: write to temp file, then rename.
    fd, tmp = tempfile.mkstemp(
        dir=str(_SETTINGS_FILE.parent), suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.replace(tmp, str(_SETTINGS_FILE))
    except BaseException:
        os.unlink(tmp)
        raise


def load_defaults() -> dict[str, str]:
    """Return all saved default paths (empty string for unset keys)."""
    raw = _read()
    return {
        KEY_MEM_DIR: raw.get(KEY_MEM_DIR, ""),
        KEY_CSP_DIR: raw.get(KEY_CSP_DIR, ""),
        KEY_CMAP_DIR: raw.get(KEY_CMAP_DIR, ""),
        KEY_CSV_FILE: raw.get(KEY_CSV_FILE, ""),
        KEY_MEM_RECURSIVE: raw.get(KEY_MEM_RECURSIVE, False),
        KEY_CSP_RECURSIVE: raw.get(KEY_CSP_RECURSIVE, False),
        KEY_CMAP_RECURSIVE: raw.get(KEY_CMAP_RECURSIVE, False),
        KEY_XLSX_DIR: raw.get(KEY_XLSX_DIR, ""),
        KEY_XLSX_RECURSIVE: raw.get(KEY_XLSX_RECURSIVE, False),
        KEY_PLOT_PULSES: raw.get(KEY_PLOT_PULSES, False),
        KEY_EXPORT_CSV: raw.get(KEY_EXPORT_CSV, ""),
        KEY_EXPORT_PDF: raw.get(KEY_EXPORT_PDF, ""),
        KEY_SYNC_PAIRS: raw.get(KEY_SYNC_PAIRS, []),
        KEY_EXCLUDED_MEASUREMENTS: raw.get(KEY_EXCLUDED_MEASUREMENTS, {}),
        KEY_EXCLUDED_PARTICIPANTS: raw.get(KEY_EXCLUDED_PARTICIPANTS, []),
        KEY_OUTLIER_BOUNDS: raw.get(KEY_OUTLIER_BOUNDS, {}),
        KEY_SKIPPED_PAGES: raw.get(KEY_SKIPPED_PAGES, []),
        KEY_DATA_MODE: raw.get(KEY_DATA_MODE, ""),
        KEY_SELECTED_GRAPHS: raw.get(KEY_SELECTED_GRAPHS, []),
        KEY_SKIPPED_STEPS: raw.get(KEY_SKIPPED_STEPS, []),
        KEY_HANDOFF_LIST_EXPORT_DIR: raw.get(KEY_HANDOFF_LIST_EXPORT_DIR, ""),
        KEY_HANDOFF_LIST_IMPORT_DIR: raw.get(KEY_HANDOFF_LIST_IMPORT_DIR, ""),
        KEY_HANDOFF_REPORTS_DIR: raw.get(KEY_HANDOFF_REPORTS_DIR, ""),
        KEY_HANDOFF_GRAPHS_ONE_VISIT: raw.get(KEY_HANDOFF_GRAPHS_ONE_VISIT, []),
        KEY_HANDOFF_GRAPHS_MULTI_VISIT: raw.get(KEY_HANDOFF_GRAPHS_MULTI_VISIT, []),
        KEY_REDCAP_DATA_DIR: raw.get(KEY_REDCAP_DATA_DIR, ""),
        KEY_REDCAP_DICT_DIR: raw.get(KEY_REDCAP_DICT_DIR, ""),
        KEY_REDCAP_TEMPLATE_DIR: raw.get(KEY_REDCAP_TEMPLATE_DIR, ""),
        KEY_REDCAP_EXPORT_DIR: raw.get(KEY_REDCAP_EXPORT_DIR, ""),
        KEY_REDCAP_XLSX_DIR: raw.get(KEY_REDCAP_XLSX_DIR, ""),
        KEY_SMTP_HOST: raw.get(KEY_SMTP_HOST, ""),
        KEY_SMTP_PORT: raw.get(KEY_SMTP_PORT, ""),
        KEY_EMAIL_USERNAME: raw.get(KEY_EMAIL_USERNAME, ""),
        KEY_EMAIL_FROM: raw.get(KEY_EMAIL_FROM, ""),
        KEY_EMAIL_DEFAULT_TO: raw.get(KEY_EMAIL_DEFAULT_TO, ""),
        KEY_EMAIL_DEFAULT_CC: raw.get(KEY_EMAIL_DEFAULT_CC, ""),
        KEY_EMAIL_DEFAULT_BCC: raw.get(KEY_EMAIL_DEFAULT_BCC, ""),
        KEY_EMAIL_SUBJECT: raw.get(KEY_EMAIL_SUBJECT, ""),
        KEY_EMAIL_BODY: raw.get(KEY_EMAIL_BODY, ""),
        KEY_EMAIL_REMEMBER_PASSWORD: raw.get(KEY_EMAIL_REMEMBER_PASSWORD, ""),
        # "" / [] when never saved; tms_send.settings applies the real defaults and validates.
        KEY_TMS_SEND_ENABLED: raw.get(KEY_TMS_SEND_ENABLED, ""),
        KEY_TMS_ARCHIVE_DIR: raw.get(KEY_TMS_ARCHIVE_DIR, ""),
        KEY_TMS_OUTBOX_DIR: raw.get(KEY_TMS_OUTBOX_DIR, ""),
        KEY_TMS_RECEIPTS_DIR: raw.get(KEY_TMS_RECEIPTS_DIR, ""),
        KEY_TMS_START_DATE: raw.get(KEY_TMS_START_DATE, ""),
        KEY_TMS_STUDIES: raw.get(KEY_TMS_STUDIES, []),
        KEY_TMS_FOLDERS_SAVED: raw.get(KEY_TMS_FOLDERS_SAVED, False),
    }


def save_defaults(**kwargs: str) -> None:
    """Merge the given key=value pairs into the saved defaults.

    Only the keys passed are updated; others are left unchanged.
    Pass an empty string to clear a saved default.
    """
    data = _read()
    for key, value in kwargs.items():
        if value:
            data[key] = value
        else:
            data.pop(key, None)
    _write(data)


def save_flag(key: str, value: bool) -> None:
    """Store a boolean explicitly, ``False`` included.

    ``save_defaults`` treats any falsy value as "clear this key", so a saved ``False`` would vanish and
    read back as the setting's default. Use this for settings whose default is True.
    """
    data = _read()
    data[key] = bool(value)
    _write(data)


#: Keys ``clear_all_defaults`` keeps: the TMS Results settings (folders, start date) are set up once by
#: an administrator, and losing the start date would make the next send bundle every old visit.
KEEP_ON_CLEAR_PREFIX = "tms_"


def clear_all_defaults() -> None:
    """Remove all saved defaults, except the TMS Results ones (keys starting with ``tms_``)."""
    kept = {k: v for k, v in _read().items() if str(k).startswith(KEEP_ON_CLEAR_PREFIX)}
    _write(kept)
