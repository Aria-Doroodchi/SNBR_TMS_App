"""GUI-backend bridge. All GUI frames communicate with the backend through this module."""

from __future__ import annotations

import matplotlib
matplotlib.use("Agg")  # noqa: E402 — must precede any pyplot import

import json
import os
from datetime import date, datetime
from pathlib import Path

import numpy as np
import pandas as pd

from core.config import MEM_DIR, CSP_DIR
from core.user_settings import (
    load_defaults,
    save_defaults,
    KEY_MEM_DIR, KEY_CSP_DIR, KEY_CMAP_DIR, KEY_CSV_FILE,
    KEY_MEM_RECURSIVE, KEY_CSP_RECURSIVE, KEY_CMAP_RECURSIVE,
    KEY_XLSX_DIR, KEY_XLSX_RECURSIVE, KEY_PLOT_PULSES,
    KEY_EXPORT_CSV, KEY_EXPORT_PDF, KEY_SYNC_PAIRS,
    KEY_EXCLUDED_MEASUREMENTS, KEY_EXCLUDED_PARTICIPANTS,
    KEY_OUTLIER_BOUNDS,
    KEY_SKIPPED_PAGES,
    KEY_DATA_MODE, DATA_MODES, KEY_SELECTED_GRAPHS,
    KEY_SKIPPED_STEPS, QUICK_START_STEPS,
    STEP_EXPORT_CSV, STEP_EXPORT_PDF, STEP_EMAIL, STEP_REDCAP, STEP_SYNC,
    DATA_MODE_ARCHIVE_AS_IS, DATA_MODE_ARCHIVE_PLUS_NEW, DATA_MODE_FULL_PARSE,
    DATA_MODE_TODAY_ONLY,
    KEY_REDCAP_DATA_DIR, KEY_REDCAP_DICT_DIR,
    KEY_REDCAP_TEMPLATE_DIR, KEY_REDCAP_EXPORT_DIR,
    KEY_REDCAP_XLSX_DIR,
    KEY_SMTP_HOST, KEY_SMTP_PORT,
    KEY_EMAIL_USERNAME, KEY_EMAIL_FROM,
    KEY_EMAIL_DEFAULT_TO, KEY_EMAIL_DEFAULT_CC, KEY_EMAIL_DEFAULT_BCC,
    KEY_EMAIL_SUBJECT, KEY_EMAIL_BODY, KEY_EMAIL_REMEMBER_PASSWORD,
    KEY_HANDOFF_LIST_EXPORT_DIR, KEY_HANDOFF_LIST_IMPORT_DIR, KEY_HANDOFF_REPORTS_DIR,
    KEY_HANDOFF_GRAPHS_ONE_VISIT, KEY_HANDOFF_GRAPHS_MULTI_VISIT,
)
from handoff.visit_list import (
    STATUS_LABELS as HANDOFF_STATUS_LABELS,
    LabList,
    ListAlreadySetUp,
    read_state as read_handoff_state,
)
from handoff.visits import (
    MENU_LABELS,
    MENU_MULTI_VISIT,
    MENU_ONE_VISIT,
    choose_graphs,
    data_visits,
    plan_run,
)
from parser.recording_target import MUSCLE_COLUMN, SIDE_COLUMN, target_key, target_label
from parser.xlsx_parser import (
    PULSE_MEASURES,
    extract_pulse_readings,
    index_workbooks,
    tokens_in,
)
from reports.export_naming import (
    default_dataframe_stem,
    default_graph_stem,
    default_report_stem,
    unique_path,
)
from processing.cohort_filters import (
    analysis_cortex_for,
    cohort_label_bases,
    cohort_scope_label,
    participant_study,
    restrict_cohort_to_analysis_cortex,
    restrict_cohort_to_study,
)
from processing.df_builder import (
    _apply_cmap_merge,
    archive_predates_recording_targets,
    build_combined_dataframe_incremental,
    build_today_dataframe,
    csv_schema_is_current,
    detect_participant_id_mismatches,
    load_existing_csv,
    restrict_participant_to_muscle,
    restrict_participant_to_target,
    target_labels_in,
)
from processing.visualizer import (
    CSP_MEASURE_KEY,
    CSP_MEASURE_LABEL,
    CSP_PROFILE_COLUMNS,
    RMT_COLUMNS,
    WAVEFORM_MEASURE_CONFIGS,
    format_participant_label,
    waveform_measure_config,
    plot_mem_graph,
)
from processing.figure_style import enlarge_result_figures
from reports.csv_exporter import find_latest_csv
from reports.report_builder import build_header_only_figure
from parser.sr_parser import SR_CURVE_COLUMN, SR_MAX_COLUMN
from parser.strength_duration_parser import (
    SD_POINTS_COLUMN,
    SD_RHEOBASE_COLUMN,
    SD_TAU_COLUMN,
)


def _as_path_list(value) -> list[str]:
    """Normalise a stored directory setting (legacy str or list) to list[str]."""
    if value is None:
        return []
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    return [str(v).strip() for v in value if str(v).strip()]


class AppController:
    """Stores user selections and orchestrates backend calls for the GUI."""

    # Default directory to look for archive CSVs (sibling of MEM_DIR).
    _CSV_ARCHIVE_DIR = MEM_DIR.parent / "SNBR_CSV_Archive"

    # Optional workflow pages that may be hidden from the linear Next/Back flow
    # via "Skip this page in future runs". Required pages (paths, data, the
    # participant/visualization/export core) are deliberately excluded so a
    # skip can never strand the user. Skipped pages stay reachable from the
    # toolbar page-jump dropdown.
    SKIPPABLE_PAGES = frozenset({"exclusion", "email", "redcap", "sync"})

    def __init__(self):
        self._mem_paths: list[str] = []
        self._csp_paths: list[str] = []
        self._cmap_paths: list[str] = []
        # Per-field "scan subfolders" toggle. Default OFF — recursion is opt-in.
        self._mem_recursive: bool = False
        self._csp_recursive: bool = False
        self._cmap_recursive: bool = False
        # Memoized {filename: Path} index over the MEM folder(s), rebuilt only
        # when the paths/recursion change. Avoids re-scanning the whole MEM
        # directory on every peripheral (SR/SD) plot that falls back to reading
        # its source file.
        self._mem_file_index: dict | None = None
        self._mem_index_key: tuple | None = None
        # The QtracP per-stimulus Excel exports: optional folders, the same
        # memoized index idea keyed by acquisition token, a per-workbook cache
        # of parsed readings, and the page's on/off choice for drawing them.
        self._xlsx_paths: list[str] = []
        self._xlsx_recursive: bool = False
        self._xlsx_index: dict | None = None
        self._xlsx_index_key: tuple | None = None
        self._xlsx_readings_cache: dict[tuple, dict] = {}
        self._plot_pulse_variability: bool = False
        # Outcome of the last profile graph's overlay request (see
        # _pulse_readings_for_visit), so a run can say why dots are missing.
        self._last_pulse_overlay: dict | None = None
        # True when the working DataFrame was loaded from a schema-stale archive
        # WITHOUT re-parsing (the fast "archive as-is" path), so its newer parser
        # columns (e.g. SR/SD) are present-but-empty. Used to avoid exporting a
        # CSV that looks schema-current but has no SR/SD data. The companion
        # snapshot records that archive's raw columns AT LOAD TIME so the export
        # decision can't drift if the CSV path changes or the file is replaced.
        self._schema_stale: bool = False
        self._stale_raw_cols: set | None = None
        self._csv_path: str = ""  # a *file* path, not a directory
        self._dataframe: pd.DataFrame | None = None
        self._quick_start_message: str = ""
        self._last_exported_pdf: str = ""
        # The newest TMS results send (tms_send.model.SendResult) for the Finish page; None = none yet.
        self._last_send_result = None
        # Per-participant tests excluded from cohort averages and CSV export:
        # {participant_id: {test_key, ...}}. Loaded from saved defaults at
        # startup; mutated in-session by the exclusion panel and only
        # re-persisted when the user saves.
        self._excluded_tests: dict[int, set[str]] = {}

        # Cohort-wide outlier cutoffs per measure: {measure_key: {"lower":
        # float|None, "upper": float|None}}. Any participant-visit whose average
        # for a measure falls outside its range is blanked for that measure
        # (dropped from cohort averages, blanked in the CSV), applied on top of
        # the per-participant exclusions above.
        self._outlier_bounds: dict[str, dict[str, float | None]] = {}

        self._apply_defaults()

    def _archive_csv_default(self, saved_csv) -> str:
        """The archive CSV the app starts with: the saved one, else the newest in the default archive folder.

        One rule for the start-up and for Settings > Folders (Clear goes back to it), so the Import page
        and the Folders tab never disagree.
        """
        saved_csv = str(saved_csv or "")
        if saved_csv:
            return saved_csv
        latest = find_latest_csv(self._CSV_ARCHIVE_DIR)
        return str(latest) if latest is not None else ""

    def _apply_defaults(self):
        """Pre-populate paths from saved user defaults, then fall back to config.py."""
        saved = load_defaults()

        # Import paths — saved defaults take priority over hardcoded config.
        self._mem_paths = _as_path_list(saved.get(KEY_MEM_DIR, ""))
        if not self._mem_paths and MEM_DIR.is_dir():
            self._mem_paths = [str(MEM_DIR)]

        self._csp_paths = _as_path_list(saved.get(KEY_CSP_DIR, ""))
        if not self._csp_paths and CSP_DIR.is_dir():
            self._csp_paths = [str(CSP_DIR)]

        self._cmap_paths = _as_path_list(saved.get(KEY_CMAP_DIR, ""))

        self._mem_recursive = bool(saved.get(KEY_MEM_RECURSIVE, False))
        self._csp_recursive = bool(saved.get(KEY_CSP_RECURSIVE, False))
        self._cmap_recursive = bool(saved.get(KEY_CMAP_RECURSIVE, False))

        self._xlsx_paths = _as_path_list(saved.get(KEY_XLSX_DIR, ""))
        self._xlsx_recursive = bool(saved.get(KEY_XLSX_RECURSIVE, False))

        self._csv_path = self._archive_csv_default(saved.get(KEY_CSV_FILE, ""))

        # Export paths
        self._default_export_csv = saved.get(KEY_EXPORT_CSV, "")
        self._default_export_pdf = saved.get(KEY_EXPORT_PDF, "")

        # Pages the user has chosen to skip in the linear workflow flow.
        self._skipped_pages: set[str] = {
            str(p) for p in saved.get(KEY_SKIPPED_PAGES, [])
            if str(p) in self.SKIPPABLE_PAGES
        }

        # Excluded tests — apply saved defaults to the active session.
        self._excluded_tests = self._coerce_excluded_map(
            saved.get(KEY_EXCLUDED_MEASUREMENTS, {})
        )
        # One-way migration: a legacy whole-participant exclusion list means
        # "exclude every test" for each of those participants.
        if not self._excluded_tests:
            legacy_ids = self._coerce_id_list(
                saved.get(KEY_EXCLUDED_PARTICIPANTS, [])
            )
            if legacy_ids:
                all_tests = set(self.EXCLUDABLE_TEST_KEYS)
                self._excluded_tests = {pid: set(all_tests) for pid in legacy_ids}

        # Cohort-wide outlier bounds — apply saved defaults to the session.
        self._outlier_bounds = self._coerce_outlier_bounds(
            saved.get(KEY_OUTLIER_BOUNDS, {})
        )

    def get_default_export_paths(self) -> dict[str, str]:
        return {
            "csv": getattr(self, "_default_export_csv", ""),
            "pdf": getattr(self, "_default_export_pdf", ""),
        }

    def get_saved_defaults(self) -> dict:
        """Return all saved user defaults (for display in settings)."""
        return load_defaults()

    def clear_all_defaults(self) -> None:
        """Erase every saved default and reset in-memory paths."""
        from core.user_settings import clear_all_defaults
        clear_all_defaults()
        self._mem_paths = []
        self._csp_paths = []
        self._cmap_paths = []
        self._mem_recursive = False
        self._csp_recursive = False
        self._cmap_recursive = False
        self._xlsx_paths = []
        self._xlsx_recursive = False
        self._xlsx_index = None
        self._xlsx_index_key = None
        self._csv_path = ""
        self._default_export_csv = ""
        self._default_export_pdf = ""
        self._excluded_tests = {}
        self._outlier_bounds = {}
        self._skipped_pages = set()

    def set_paths(
        self, mem_path, csp_path="", csv_path: str = "",
        cmap_path="",
        xlsx_path="",
        *,
        mem_recursive: bool | None = None,
        csp_recursive: bool | None = None,
        cmap_recursive: bool | None = None,
        xlsx_recursive: bool | None = None,
    ):
        """Save the user-selected import paths.

        *mem_path*, *csp_path*, *cmap_path* and *xlsx_path* may each be a
        single directory string or a list of directories (the user can pick
        files from several locations).  *csv_path* is always a single archive
        file.  The ``*_recursive`` flags toggle whether subfolders are scanned
        for each field; ``None`` means leave the existing value unchanged.
        """
        self._mem_paths = _as_path_list(mem_path)
        self._csp_paths = _as_path_list(csp_path)
        self._cmap_paths = _as_path_list(cmap_path)
        self._xlsx_paths = _as_path_list(xlsx_path)
        self._csv_path = csv_path
        if mem_recursive is not None:
            self._mem_recursive = bool(mem_recursive)
        if csp_recursive is not None:
            self._csp_recursive = bool(csp_recursive)
        if cmap_recursive is not None:
            self._cmap_recursive = bool(cmap_recursive)
        if xlsx_recursive is not None:
            self._xlsx_recursive = bool(xlsx_recursive)

    def get_paths(self) -> dict:
        """Return the current import paths and per-field recursion flags."""
        return {
            "mem_path": list(self._mem_paths),
            "csp_path": list(self._csp_paths),
            "cmap_path": list(self._cmap_paths),
            "xlsx_path": list(self._xlsx_paths),
            "csv_path": self._csv_path,
            "mem_recursive": self._mem_recursive,
            "csp_recursive": self._csp_recursive,
            "cmap_recursive": self._cmap_recursive,
            "xlsx_recursive": self._xlsx_recursive,
        }

    def validate_paths(self) -> list[str]:
        """Validate paths and return a list of error messages (empty = valid)."""
        errors = []

        if not self._mem_paths:
            errors.append("At least one MEM files directory is required.")
        else:
            for p in self._mem_paths:
                if not Path(p).is_dir():
                    errors.append(f"MEM files directory does not exist:\n{p}")

        for p in self._csp_paths:
            if not Path(p).is_dir():
                errors.append(f"CSP MEM directory does not exist:\n{p}")

        for p in self._cmap_paths:
            if not Path(p).is_dir():
                errors.append(f"CMAP files directory does not exist:\n{p}")

        for p in self._xlsx_paths:
            if not Path(p).is_dir():
                errors.append(f"Qtrac Excel exports directory does not exist:\n{p}")

        if self._csv_path and not Path(self._csv_path).is_file():
            errors.append(f"Archive CSV file does not exist:\n{self._csv_path}")

        return errors

    # ── DataFrame operations ───────────────────────────────

    def load_csv_dataframe(self, *, merge_cmap: bool = True) -> pd.DataFrame:
        """Load the user-selected CSV into a DataFrame.

        When *merge_cmap* is True (the default) and a CMAP folder is
        configured, the CMAP merge is re-applied so users who load a CSV
        exported before CMAP/MUNIX support existed still pick up those fields
        without re-parsing the MEM folder. Pass ``merge_cmap=False`` for the
        fast "use the archive as-is" path, which touches no folders at all.
        """
        df = load_existing_csv(self._csv_path)
        if merge_cmap and self._cmap_paths:
            df = _apply_cmap_merge(
                df, self._cmap_paths, recursive=self._cmap_recursive,
            )
        # Flag when the archive predates newer parser columns (e.g. SR/SD): this
        # "as-is" load does no folder scan, so those columns stay empty and their
        # graphs will be unavailable until a re-parse. The UI surfaces this, and
        # the export path avoids writing a misleadingly schema-current CSV.
        stale = not csv_schema_is_current(self._csv_path)
        df.attrs["schema_stale"] = stale
        self._schema_stale = stale
        # Reported separately from generic staleness: an archive without the
        # muscle/side columns still has multi-muscle visits merged onto a single
        # row, which no amount of column backfilling can undo.
        try:
            df.attrs["targets_stale"] = archive_predates_recording_targets(
                set(pd.read_csv(self._csv_path, nrows=0).columns)
            )
        except Exception:
            df.attrs["targets_stale"] = False
        # Snapshot the archive's raw columns now (the file was just read
        # successfully by load_existing_csv), so the export-time drop compares
        # against the header this frame was actually loaded from — not a later
        # value of self._csv_path or a file replaced on disk.
        if stale:
            try:
                self._stale_raw_cols = set(pd.read_csv(self._csv_path, nrows=0).columns)
            except Exception:
                self._stale_raw_cols = set()  # unreadable → drop empty new cols
        else:
            self._stale_raw_cols = None
        self._dataframe = df
        self._flag_id_mismatches(df)
        return df

    def parse_and_build(self) -> pd.DataFrame:
        """Parse MEM files incrementally and return the combined DataFrame."""
        df = build_combined_dataframe_incremental(
            mem_dir=self._mem_paths,
            csp_dir=self._csp_paths or None,
            existing_csv=self._csv_path or None,
            cmap_dir=self._cmap_paths or None,
            mem_recursive=self._mem_recursive,
            csp_recursive=self._csp_recursive,
            cmap_recursive=self._cmap_recursive,
        )
        # A re-parse populates the current schema (SR/SD backfilled), so the
        # working frame is no longer schema-stale.
        self._schema_stale = False
        self._stale_raw_cols = None
        self._dataframe = df
        return df

    def load_today_dataframe(self, today: date | None = None) -> pd.DataFrame:
        """The archive CSV plus a parse of *today*'s visits only.

        For reporting the patients seen today: every earlier visit (the
        reference cohort, the participant's own history) comes from the
        archive as stored, and only the day's MEM/CSP/CMAP files are parsed.

        An archive whose schema is out of date cannot take this shortcut — its
        older rows would lack the newer columns (SR/SD, muscle/side) — so it
        goes through the incremental build instead and ``today_fallback`` says
        so. Either way ``today_visits`` names the participants seen *today*.
        """
        day = today or date.today()
        if not csv_schema_is_current(self._csv_path):
            df = self.parse_and_build()
            df.attrs["today_fallback"] = True
        else:
            df = build_today_dataframe(
                self._csv_path,
                self._mem_paths,
                csp_dir=self._csp_paths or None,
                cmap_dir=self._cmap_paths or None,
                today=day,
                mem_recursive=self._mem_recursive,
                csp_recursive=self._csp_recursive,
                cmap_recursive=self._cmap_recursive,
            )
            df.attrs["today_fallback"] = False
            self._schema_stale = False
            self._stale_raw_cols = None
            self._dataframe = df

        day_str = day.strftime(self._DATE_FMT)
        df.attrs["today_date"] = day_str
        todays = df[df["Date"].astype(str).str.strip() == day_str]
        visits = []
        for _, row in todays.drop_duplicates(["Study", "ID"]).iterrows():
            study = row.get("Study")
            study = study if isinstance(study, str) and study.strip() else "?"
            try:
                visits.append(f"{study}-{int(row['ID']):03d}")
            except (TypeError, ValueError):
                continue
        df.attrs["today_visits"] = sorted(visits)
        self._flag_id_mismatches(df)
        return df

    def set_dataframe(self, df: pd.DataFrame):
        self._dataframe = df
        self._flag_id_mismatches(df)

    def _flag_id_mismatches(self, df: pd.DataFrame | None) -> None:
        """Record files whose parsed participant contradicts their filename.

        Stored on the frame so whichever import page finished the load can
        surface it. A mislabelled file is otherwise invisible: it files itself
        under the participant its ``Name:`` header claims and simply goes
        missing from the intended one's report.
        """
        if df is None:
            return
        try:
            df.attrs["id_mismatches"] = detect_participant_id_mismatches(df)
        except Exception:
            # Never let a QC check block a load that otherwise succeeded.
            df.attrs["id_mismatches"] = []

    def get_id_mismatches(self) -> list:
        """Files whose parsed participant ID contradicts their filename."""
        df = self._dataframe
        if df is None:
            return []
        return list(getattr(df, "attrs", {}).get("id_mismatches") or [])

    def get_dataframe(self) -> pd.DataFrame | None:
        return self._dataframe

    # ── Participant / date queries ─────────────────────────

    _DATE_FMT = "%d/%m/%Y"

    # Graph types whose data is peripheral / visit-level, not cortex-specific.
    # Their availability must be judged against ALL of a visit's rows, not the
    # cortex-filtered subset: the peripheral .MEM rows (SR/SD/CMAP/MUNIX) carry
    # no Stimulated_cortex, so a single-cortex selection would otherwise grey
    # them out even though they exist and the render path (which ignores cortex)
    # can draw them.
    _CORTEX_INDEPENDENT_GRAPH_TYPES = frozenset({
        "visit_timeline", "visit_table", "cmap_table", "munix_table",
        "stimulus_response", "strength_duration_curve", "charge_duration_weiss",
    })

    # Graph types that describe the whole visit rather than one recording:
    # the visit's date list and the nerve-conduction tables read the same no
    # matter which muscle the user is looking at, so they are rendered once
    # instead of once per selected target. SR/SD are deliberately absent —
    # peripheral recordings ARE per-muscle (an APB stimulus-response curve is
    # not a TA one), and since parsing "S/R sites:" gives those rows a target
    # they now sit on the matching muscle's row.
    _TARGET_INDEPENDENT_GRAPH_TYPES = frozenset({
        "visit_timeline", "visit_table", "cmap_table", "munix_table",
    })

    # Graph types that stay one figure per recorded *side* instead of being
    # grouped per muscle. The cortical protocols run on both hemispheres are
    # the same test on two sides, so they overlay; a peripheral recruitment or
    # strength-duration curve from the left APB is a separate recording from
    # the right APB's, with no hemisphere to label the traces by.
    _PER_SIDE_GRAPH_TYPES = frozenset({
        "stimulus_response", "strength_duration_curve", "charge_duration_weiss",
    })

    def _filter_by_study(self, df: pd.DataFrame, study_filter: str | None) -> pd.DataFrame:
        """Apply a study filter to the DataFrame if provided."""
        if study_filter and "Study" in df.columns:
            df = df[df["Study"].str.upper() == study_filter.upper()]
        return df

    def get_unique_studies(self) -> list[str]:
        """Return sorted unique study names from the DataFrame."""
        df = self._dataframe
        if df is None or "Study" not in df.columns:
            return []
        studies = df["Study"].dropna().unique()
        return sorted(str(s) for s in studies)

    def get_unique_ids(
        self,
        date_filter: datetime | None = None,
        study_filter: str | None = None,
    ) -> list[int]:
        """Return sorted unique participant IDs, optionally filtered by date and/or study."""
        df = self._dataframe
        if df is None or "ID" not in df.columns:
            return []
        df = self._filter_by_study(df, study_filter)
        if date_filter is not None:
            date_str = date_filter.strftime(self._DATE_FMT)
            df = df[df["Date"] == date_str]
        ids = pd.to_numeric(df["ID"], errors="coerce").dropna().unique()
        return sorted(int(i) for i in ids)

    def get_visit_dates(
        self,
        id_filter: int | None = None,
        study_filter: str | None = None,
    ) -> list[datetime]:
        """Return sorted unique visit dates, optionally filtered by ID and/or study."""
        df = self._dataframe
        if df is None or "Date" not in df.columns:
            return []
        df = self._filter_by_study(df, study_filter)
        if id_filter is not None:
            df = df[pd.to_numeric(df["ID"], errors="coerce") == id_filter]
        raw = df["Date"].dropna().unique()
        dates = []
        for d in raw:
            try:
                dates.append(datetime.strptime(str(d), self._DATE_FMT))
            except ValueError:
                continue
        return sorted(dates)

    def get_most_recent_visit(
        self, study_filter: str | None = None,
    ) -> tuple[int | None, datetime | None]:
        """Return the (ID, date) pair for the most recent visit in the DataFrame."""
        dates = self.get_visit_dates(study_filter=study_filter)
        if not dates:
            return None, None
        latest = max(dates)
        ids = self.get_unique_ids(date_filter=latest, study_filter=study_filter)
        return (ids[0] if ids else None, latest)

    def get_subject_type(
        self,
        participant_id: int,
        visit_date: datetime | None = None,
        study_filter: str | None = None,
    ) -> str | None:
        """Return ``"Control"`` / ``"Patient"`` for a participant, or None.

        Read from the chosen visit's rows, since a participant's rows can
        disagree (SNBR-080 is a Control at baseline and a Patient at follow-up).
        With no date, or a date without that participant's visit, the latest
        visit that records a type is used.
        """
        df = self._dataframe
        if df is None or "ID" not in df.columns or "Subject_type" not in df.columns:
            return None
        df = self._filter_by_study(df, study_filter)
        rows = df[pd.to_numeric(df["ID"], errors="coerce") == participant_id]
        if visit_date is not None and "Date" in rows.columns:
            on_date = rows[rows["Date"] == visit_date.strftime(self._DATE_FMT)]
            found = self._first_str(on_date, "Subject_type")
            if found:
                return found
        typed = rows[rows["Subject_type"].notna()]
        if typed.empty:
            return None
        if "Date" in typed.columns:
            # By parsed date, not the dd/mm/yyyy string, which sorts wrongly.
            dates = pd.to_datetime(typed["Date"], format=self._DATE_FMT, errors="coerce")
            if dates.notna().any():
                typed = typed.loc[[dates.idxmax()]]
        return str(typed["Subject_type"].iloc[0]).strip() or None

    def set_selected_participant(self, participant_id: int, visit_date: datetime):
        """Store the user's participant/date selection for downstream use."""
        self._selected_id = participant_id
        self._selected_date = visit_date

    def get_selected_participant(self) -> tuple[int | None, datetime | None]:
        return getattr(self, "_selected_id", None), getattr(self, "_selected_date", None)

    def get_export_suffix(self) -> str:
        """Return '_{Study}_ID{pid}_{YYYYMMDD}' suffix for the selected participant."""
        pid, date = self.get_selected_participant()
        if pid is None or date is None:
            return ""
        date_str = date.strftime("%Y%m%d")

        # Look up study from the dataframe. Keyed on the visit date as well
        # as the number: participant numbers repeat across studies.
        study = participant_study(
            self._dataframe, pid, visit_date=date.strftime(self._DATE_FMT),
        ) or ""

        if study:
            return f"_{study}_ID{pid}_{date_str}"
        return f"_ID{pid}_{date_str}"

    # -- Naming an export the user did not name --------------------------

    def _selected_study(self) -> str | None:
        """The selected participant's study, disambiguated by their visit date.

        Participant numbers repeat across studies, so the date is what tells
        SNBR-003 from NIALS-003 (see processing.cohort_filters).
        """
        pid, date = self.get_selected_participant()
        if pid is None:
            return None
        return participant_study(
            self._dataframe, pid,
            visit_date=date.strftime(self._DATE_FMT) if date is not None else None,
        )

    def default_export_filename(self, kind: str) -> str:
        """The filename to use when the user left the name box empty.

        ``"csv"`` names the dataframe by export date; ``"pdf"`` names the report
        after the participant. See :mod:`reports.export_naming`.
        """
        if kind == "csv":
            return f"{default_dataframe_stem()}.csv"
        pid, date = self.get_selected_participant()
        return f"{default_report_stem(self._selected_study(), pid, date)}.pdf"

    def default_graph_filename(self, graph_label: str) -> str:
        """The filename to offer when saving one figure as a PNG."""
        pid, date = self.get_selected_participant()
        stem = default_graph_stem(
            self._selected_study(), pid, graph_label,
            date.strftime(self._DATE_FMT) if date is not None else None,
        )
        return f"{stem}.png"

    # Extension per export kind. A graph has no saved-default folder of its own,
    # so it borrows the report's — which is where figures were already offered.
    EXPORT_EXTENSIONS = {"csv": ".csv", "pdf": ".pdf", "graph": ".png"}
    _FOLDER_KIND = {"graph": "pdf"}

    def export_extension(self, kind: str) -> str:
        """The file extension for one export kind."""
        return self.EXPORT_EXTENSIONS.get(kind, "")

    def default_export_folder(self, kind: str) -> str:
        """Where an unnamed export goes.

        The folder of that export type's saved default, since it is where the
        user's exports already live. Falling back to the archive CSV's folder
        keeps the outputs beside the data they came from; Documents is the last
        resort, never the install directory, which may not be writable.
        """
        kind = self._FOLDER_KIND.get(kind, kind)
        saved = self.get_default_export_paths().get(kind, "")
        if saved:
            candidate = Path(saved)
            return str(candidate if candidate.is_dir() else candidate.parent)
        if self._csv_path:
            return str(Path(self._csv_path).parent)
        documents = Path.home() / "Documents"
        return str(documents if documents.is_dir() else Path.home())

    def resolve_export_path(self, kind: str, typed_path: str = "") -> str:
        """Return the file to write for one export.

        A name the user typed keeps today's behaviour exactly — including the
        ``_<Study>_ID<n>_<date>`` stamp. An empty box, or a box holding only a
        folder, is filled in from :mod:`reports.export_naming` and made unique,
        so re-exporting never overwrites an earlier auto-named file.
        """
        typed = (typed_path or "").strip()
        if typed:
            candidate = Path(typed)
            if candidate.is_dir() or typed.endswith(("/", "\\")):
                return str(unique_path(candidate / self.default_export_filename(kind)))
            return self.stamp_export_path(typed)
        folder = Path(self.default_export_folder(kind))
        return str(unique_path(folder / self.default_export_filename(kind)))

    def resolve_export_target(
        self, kind: str, folder: str = "", name: str = "", graph_label: str = "",
    ) -> str:
        """Return the file to write, given a chosen folder and an optional name.

        This is what the export pages call now that the folder and the file name
        are separate boxes. The two halves are independent:

        * No *folder* — that export type's default folder (see
          :meth:`default_export_folder`), so the name box alone is enough.
        * No *name* — the automatic name from :mod:`reports.export_naming`, made
          unique with ``_2``/``_3`` so re-exporting never destroys the earlier
          file. Default names already carry study, participant and date, so they
          are used verbatim and not stamped on top.
        * A *name* — kept as typed and given the ``_<Study>_ID<n>_<date>`` stamp,
          exactly as a typed name has always been. A missing extension is filled
          in, since there is no longer a save dialog to add one.

        *graph_label* names the figure when *kind* is ``"graph"``.
        """
        folder = (folder or "").strip()
        name = (name or "").strip()
        base = Path(folder) if folder else Path(self.default_export_folder(kind))

        if not name:
            auto = (
                self.default_graph_filename(graph_label) if kind == "graph"
                else self.default_export_filename(kind)
            )
            return str(unique_path(base / auto))

        chosen = Path(name)
        if not chosen.suffix:
            chosen = chosen.with_suffix(self.export_extension(kind))
        return self.stamp_export_path(str(base / chosen))

    def stamp_export_path(self, path: str) -> str:
        """Insert study, participant ID and date before the file extension.

        Example: 'report.pdf' → 'report_SNBR_ID42_20260315.pdf'
        If the suffix is already present, the path is returned unchanged.
        """
        suffix = self.get_export_suffix()
        if not suffix or not path:
            return path
        p = Path(path)
        if p.stem.endswith(suffix):
            return path
        return str(p.with_stem(p.stem + suffix))

    # ── Excluded tests (from averages & export) ───────────

    # Tests that can be excluded per participant. Waveform measures come from
    # the visualization config; CSP and RMT are appended explicitly.
    EXCLUDABLE_TEST_KEYS: list[str] = list(WAVEFORM_MEASURE_CONFIGS.keys()) + ["csp", "rmt"]

    @staticmethod
    def _coerce_id_list(value) -> set[int]:
        """Coerce a stored/loose list of IDs into a set of ints."""
        out: set[int] = set()
        if isinstance(value, (list, tuple, set)):
            for v in value:
                try:
                    out.add(int(v))
                except (ValueError, TypeError):
                    continue
        return out

    @classmethod
    def _coerce_excluded_map(cls, value) -> dict[int, set[str]]:
        """Coerce a stored {id: [test_key, ...]} mapping into {int: {str}}."""
        out: dict[int, set[str]] = {}
        if isinstance(value, dict):
            valid = set(cls.EXCLUDABLE_TEST_KEYS)
            for k, v in value.items():
                try:
                    pid = int(k)
                except (ValueError, TypeError):
                    continue
                if isinstance(v, (list, tuple, set)):
                    tests = {str(t) for t in v if str(t) in valid}
                    if tests:
                        out[pid] = tests
        return out

    @classmethod
    def _coerce_outlier_bounds(cls, value) -> dict[str, dict[str, float | None]]:
        """Coerce a stored {measure: {"lower":.., "upper":..}} mapping.

        Drops unknown measures and unparseable numbers; omits a measure entirely
        if neither bound is a finite number. A stored lower > upper is kept as
        given (the panel/consumer treats it as "no value passes", which is the
        honest reading of a contradictory range).
        """
        out: dict[str, dict[str, float | None]] = {}
        if not isinstance(value, dict):
            return out
        valid = set(cls.EXCLUDABLE_TEST_KEYS)
        for measure, bounds in value.items():
            key = str(measure)
            if key not in valid or not isinstance(bounds, dict):
                continue
            lower = cls._coerce_bound(bounds.get("lower"))
            upper = cls._coerce_bound(bounds.get("upper"))
            if lower is None and upper is None:
                continue
            out[key] = {"lower": lower, "upper": upper}
        return out

    @staticmethod
    def _coerce_bound(value) -> float | None:
        """Coerce a single bound to a finite float, or None if unset/invalid."""
        if value is None or value == "":
            return None
        try:
            num = float(value)
        except (ValueError, TypeError):
            return None
        return num if np.isfinite(num) else None

    @classmethod
    def _test_label(cls, test_key: str) -> str:
        """Human-readable label for a test key (e.g. 't_sicf' -> 'T-SICF')."""
        if test_key in WAVEFORM_MEASURE_CONFIGS:
            return WAVEFORM_MEASURE_CONFIGS[test_key].get("label", test_key.upper())
        if test_key == "csp":
            return CSP_MEASURE_LABEL
        if test_key == "rmt":
            return "RMT"
        return str(test_key).upper()

    @staticmethod
    def _test_columns(test_key: str) -> list[str]:
        """DataFrame columns that hold the values for a given test."""
        if test_key in WAVEFORM_MEASURE_CONFIGS:
            cfg = WAVEFORM_MEASURE_CONFIGS[test_key]
            cols = [f"{cfg['prefix']}_{isi}" for isi in cfg.get("isis", [])]
            avg = cfg.get("avg_column")
            if avg:
                cols.append(avg)
            return cols
        if test_key == "csp":
            return list(CSP_PROFILE_COLUMNS)
        if test_key == "rmt":
            return list(RMT_COLUMNS)
        return []

    @staticmethod
    def _measure_value_columns(test_key: str) -> list[str]:
        """Sub-value columns whose mean is the measure's per-visit average.

        Unlike :meth:`_test_columns` this excludes the stored ``*_avg`` column
        (that column *is* the mean of these), so the outlier check aggregates
        the raw sub-values: each ISI for SICI/SICF, each %RMT level for CSP, and
        each RMT column.
        """
        if test_key in WAVEFORM_MEASURE_CONFIGS:
            cfg = WAVEFORM_MEASURE_CONFIGS[test_key]
            return [f"{cfg['prefix']}_{isi}" for isi in cfg.get("isis", [])]
        if test_key == "csp":
            return list(CSP_PROFILE_COLUMNS)
        if test_key == "rmt":
            return list(RMT_COLUMNS)
        return []

    @classmethod
    def _measure_aggregate_series(cls, df: pd.DataFrame, test_key: str) -> pd.Series:
        """Per-row average value for *test_key* — the number outlier bounds test.

        For SICI/SICF the parser already stores the across-ISI mean in the
        ``*_avg`` column, so that is used directly; CSP and RMT are averaged
        across their sub-columns on the fly. Missing sub-values are skipped (the
        parser computes the same skip-NaN mean); a row with no data is NaN and so
        never flagged as an outlier.
        """
        nan_series = pd.Series(np.nan, index=df.index, dtype="float64")
        if test_key in WAVEFORM_MEASURE_CONFIGS:
            avg_col = WAVEFORM_MEASURE_CONFIGS[test_key].get("avg_column")
            if avg_col and avg_col in df.columns:
                return pd.to_numeric(df[avg_col], errors="coerce")
        cols = [c for c in cls._measure_value_columns(test_key) if c in df.columns]
        if not cols:
            return nan_series
        numeric = df[cols].apply(pd.to_numeric, errors="coerce")
        return numeric.mean(axis=1, skipna=True)

    @classmethod
    def _test_keys_present(cls, rows: pd.DataFrame) -> list[str]:
        """Return the excludable test keys that have any data in *rows*."""
        present: list[str] = []
        for key in cls.EXCLUDABLE_TEST_KEYS:
            cols = cls._test_columns(key)
            if any(c in rows.columns and rows[c].notna().any() for c in cols):
                present.append(key)
        return present

    # ── Exclusion state (in-session) ──────────────────────

    def is_test_excluded(self, pid, test_key: str) -> bool:
        """True if *test_key* is excluded for participant *pid*."""
        try:
            pid_int = int(pid)
        except (ValueError, TypeError):
            return False
        return test_key in self._excluded_tests.get(pid_int, set())

    def set_test_excluded(self, pid, test_key: str, excluded: bool) -> None:
        """Add or remove one (participant, test) exclusion for this session."""
        try:
            pid_int = int(pid)
        except (ValueError, TypeError):
            return
        if test_key not in self.EXCLUDABLE_TEST_KEYS:
            return
        if excluded:
            self._excluded_tests.setdefault(pid_int, set()).add(test_key)
        elif pid_int in self._excluded_tests:
            self._excluded_tests[pid_int].discard(test_key)
            if not self._excluded_tests[pid_int]:
                del self._excluded_tests[pid_int]

    def is_participant_excluded(self, pid) -> bool:
        """True if the participant has *any* excluded test (for warnings)."""
        try:
            pid_int = int(pid)
        except (ValueError, TypeError):
            return False
        return bool(self._excluded_tests.get(pid_int))

    def get_excluded_test_count(self, pid) -> int:
        """Number of excluded tests for one participant."""
        try:
            pid_int = int(pid)
        except (ValueError, TypeError):
            return 0
        return len(self._excluded_tests.get(pid_int, set()))

    def get_excluded_test_labels(self, pid) -> list[str]:
        """Ordered labels of the excluded tests for one participant."""
        try:
            pid_int = int(pid)
        except (ValueError, TypeError):
            return []
        tests = self._excluded_tests.get(pid_int, set())
        return [self._test_label(k) for k in self.EXCLUDABLE_TEST_KEYS if k in tests]

    def get_excluded_entries(self) -> list[dict]:
        """Flat, ordered list of every exclusion for the bottom-of-page list.

        Each dict has: ``id``, ``test_key``, ``test_label``.
        """
        entries: list[dict] = []
        for pid in sorted(self._excluded_tests):
            for key in self.EXCLUDABLE_TEST_KEYS:
                if key in self._excluded_tests[pid]:
                    entries.append({
                        "id": pid,
                        "test_key": key,
                        "test_label": self._test_label(key),
                    })
        return entries

    def clear_excluded_tests(self) -> None:
        """Drop every exclusion from the in-session map (does not persist)."""
        self._excluded_tests.clear()

    def save_excluded_tests(self) -> None:
        """Persist the current exclusion map to saved defaults."""
        payload = {
            str(pid): sorted(tests)
            for pid, tests in self._excluded_tests.items() if tests
        }
        save_defaults(**{KEY_EXCLUDED_MEASUREMENTS: payload})

    def get_saved_excluded_map(self) -> dict[int, list[str]]:
        """Return the exclusion map currently persisted on disk."""
        saved = load_defaults()
        coerced = self._coerce_excluded_map(saved.get(KEY_EXCLUDED_MEASUREMENTS, {}))
        return {
            pid: sorted(tests) for pid, tests in sorted(coerced.items())
        }

    # ── Cohort-wide outlier bounds ────────────────────────

    def has_outlier_bounds(self) -> bool:
        """True if any measure has a lower or upper cutoff set this session."""
        return bool(self._outlier_bounds)

    def get_outlier_bound(self, measure: str) -> tuple[float | None, float | None]:
        """Return ``(lower, upper)`` for *measure* (``None`` where unset)."""
        bounds = self._outlier_bounds.get(measure) or {}
        return bounds.get("lower"), bounds.get("upper")

    def set_outlier_bound(self, measure: str, lower, upper) -> None:
        """Set (or clear) the cohort-wide cutoffs for one measure this session.

        *lower*/*upper* may be numbers, numeric strings, or ``None``/""; each is
        coerced independently. When both clear, the measure is dropped entirely.
        Unknown measure keys are ignored.
        """
        if measure not in self.EXCLUDABLE_TEST_KEYS:
            return
        low = self._coerce_bound(lower)
        up = self._coerce_bound(upper)
        if low is None and up is None:
            self._outlier_bounds.pop(measure, None)
        else:
            self._outlier_bounds[measure] = {"lower": low, "upper": up}

    def clear_outlier_bounds(self) -> None:
        """Drop every outlier bound from the in-session map (does not persist)."""
        self._outlier_bounds.clear()

    def save_outlier_bounds(self) -> None:
        """Persist the current outlier-bounds map to saved defaults."""
        payload = {
            measure: {"lower": b.get("lower"), "upper": b.get("upper")}
            for measure, b in self._outlier_bounds.items()
            if b.get("lower") is not None or b.get("upper") is not None
        }
        save_defaults(**{KEY_OUTLIER_BOUNDS: payload})

    def get_saved_outlier_bounds(self) -> dict[str, dict[str, float | None]]:
        """Return the outlier-bounds map currently persisted on disk."""
        saved = load_defaults()
        return self._coerce_outlier_bounds(saved.get(KEY_OUTLIER_BOUNDS, {}))

    def suggest_outlier_bounds(
        self, measure: str,
    ) -> tuple[float | None, float | None]:
        """Suggest ``(lower, upper)`` = mean ∓ 2·SD of *measure*'s per-visit
        averages across all loaded participants.

        Returns ``(None, None)`` when there is no data or fewer than two values
        (standard deviation is undefined). The sample standard deviation
        (``ddof=1``) is used, matching numpy/pandas defaults.
        """
        df = self._dataframe
        if df is None or measure not in self.EXCLUDABLE_TEST_KEYS:
            return None, None
        agg = self._measure_aggregate_series(df, measure).dropna()
        if len(agg) < 2:
            return None, None
        mean = float(agg.mean())
        std = float(agg.std(ddof=1))
        if not np.isfinite(mean) or not np.isfinite(std):
            return None, None
        return mean - 2.0 * std, mean + 2.0 * std

    def get_outlier_excluded_count(self, measure: str) -> int:
        """How many participant-visit rows *measure*'s bounds currently exclude.

        Counted over the whole loaded frame (no participant is exempted), for
        display next to the bounds fields.
        """
        df = self._dataframe
        if df is None or "ID" not in df.columns:
            return 0
        return int(self._outlier_row_mask(df, measure).sum())

    def get_outlier_bound_rows(self) -> list[dict]:
        """One row per excludable measure for the bounds table on the panel.

        Each dict has ``key``, ``label``, ``lower``, ``upper``, ``present``
        (the loaded data has any value for this measure) and ``excluded_count``.
        """
        df = self._dataframe
        present_keys = (
            set(self._test_keys_present(df))
            if df is not None and "ID" in df.columns else set()
        )
        rows: list[dict] = []
        for key in self.EXCLUDABLE_TEST_KEYS:
            lower, upper = self.get_outlier_bound(key)
            rows.append({
                "key": key,
                "label": self._test_label(key),
                "lower": lower,
                "upper": upper,
                "present": key in present_keys,
                "excluded_count": self.get_outlier_excluded_count(key),
            })
        return rows

    # ── Skipped workflow pages ────────────────────────────

    def get_skipped_pages(self) -> set[str]:
        """Return the set of page names hidden from the linear workflow flow."""
        return set(self._skipped_pages)

    def is_page_skipped(self, page_name: str) -> bool:
        """True if *page_name* is currently skipped in the Next/Back flow."""
        return page_name in self._skipped_pages

    def set_page_skipped(self, page_name: str, skipped: bool) -> None:
        """Skip or restore *page_name* and persist the choice for future runs.

        No-op for pages that are not in :attr:`SKIPPABLE_PAGES` so a required
        page can never be hidden from the flow.
        """
        if page_name not in self.SKIPPABLE_PAGES:
            return
        if skipped:
            self._skipped_pages.add(page_name)
        else:
            self._skipped_pages.discard(page_name)
        # A falsy (empty) list clears the key entirely; a populated list is
        # stored. Sorted for a stable, diff-friendly settings file.
        save_defaults(**{KEY_SKIPPED_PAGES: sorted(self._skipped_pages)})

    # ── Applying exclusions ───────────────────────────────

    def _measure_excluded_df(
        self, df: pd.DataFrame | None, *, exempt_id=None, use_outlier_bounds: bool = True,
    ) -> pd.DataFrame | None:
        """Return a copy of *df* with excluded test columns blanked (NaN).

        Two exclusion mechanisms are applied together, per measure:

        * **Per-participant** — every (participant, test) the user ticked has
          that test's columns blanked in *all* of that participant's rows.
        * **Cohort-wide outlier bounds** — any participant-visit whose average
          for a measure falls outside that measure's [lower, upper] range has
          that measure's columns blanked in just that row.

        Blanking removes the row from the measure's cohort average (the plotting
        layer drops NaN rows) and blanks it in the exported CSV, while leaving
        other tests intact.

        *exempt_id* skips one participant entirely (for both mechanisms) — used
        when plotting so the selected participant's own traces still render
        (they are already dropped from cohort means by the plotting layer).

        *use_outlier_bounds* False applies the per-participant exclusions only (the TMS send's frame: the
        clinic's slides apply the bounds themselves, to the cohort, and keep the visit's own values).
        """
        if df is None or "ID" not in df.columns:
            return df
        if not self._excluded_tests and not (use_outlier_bounds and self._outlier_bounds):
            return df

        exempt = None
        if exempt_id is not None:
            try:
                exempt = int(exempt_id)
            except (ValueError, TypeError):
                exempt = None

        ids = pd.to_numeric(df["ID"], errors="coerce")
        # Participants who excluded a given measure by hand (built once).
        manual_by_measure: dict[str, set[int]] = {}
        for pid, tests in self._excluded_tests.items():
            for test_key in tests:
                manual_by_measure.setdefault(test_key, set()).add(pid)

        work = None
        for measure in self.EXCLUDABLE_TEST_KEYS:
            cols = [c for c in self._test_columns(measure) if c in df.columns]
            if not cols:
                continue

            manual_pids = manual_by_measure.get(measure)
            row_mask = (
                ids.isin(manual_pids) if manual_pids
                else pd.Series(False, index=df.index)
            )
            if use_outlier_bounds:
                row_mask = row_mask | self._outlier_row_mask(df, measure)
            if exempt is not None:
                row_mask = row_mask & (ids != exempt)
            if not row_mask.any():
                continue

            if work is None:
                work = df.copy()
            work.loc[row_mask, cols] = np.nan
        return work if work is not None else df

    def _outlier_row_mask(self, df: pd.DataFrame, measure: str) -> pd.Series:
        """Boolean mask of rows whose *measure* average is out of bounds."""
        bounds = self._outlier_bounds.get(measure)
        if not bounds:
            return pd.Series(False, index=df.index)
        lower, upper = bounds.get("lower"), bounds.get("upper")
        if lower is None and upper is None:
            return pd.Series(False, index=df.index)
        agg = self._measure_aggregate_series(df, measure)
        mask = pd.Series(False, index=df.index)
        if lower is not None:
            mask = mask | (agg < lower)
        if upper is not None:
            mask = mask | (agg > upper)
        return mask & agg.notna()

    # -- Reference-cohort restriction (one study, one hemisphere) --------

    # Grouped plotting functions name the cohort legend bases
    # "patient_label_base"/"control_label_base"; the RMT comparison trio uses
    # the shorter "patient_label"/"control_label". Both need the study-aware
    # labels, so the two spellings are kept apart here.
    _GRAPH_TYPES_TAKE_COHORT_LABEL_BASE = frozenset({
        "grouped", "grouped_graph", "cohort", "group_comparison", "comparison",
        "rmt_grouped", "rmt_grouped_graph", "rmt_matched",
    })
    _GRAPH_TYPES_TAKE_COHORT_LABEL = frozenset({
        "rmt_comparison", "rmt_group_comparison", "rmt_overall",
    })
    # Profile graph types. Only the CSP profile draws cohort means; the
    # waveform profiles are participant-only and take no cohort label.
    _PROFILE_GRAPH_TYPES = frozenset({"profile", "measure_profile"})

    def _cohort_value_columns(self, norm_type: str, measure: str | None) -> list | None:
        """Return the DataFrame columns a graph actually plots, or ``None``.

        Handed to ``restrict_cohort_to_study`` so the study restriction is
        judged per measure: a study whose controls exist but recorded nothing
        for *this* measure must fall back, exactly like one with no controls at
        all. ``None`` leaves the check on row presence alone.
        """
        if norm_type.startswith("rmt"):
            return list(RMT_COLUMNS)
        if measure is None:
            return None
        key = str(measure).strip().lower().replace("-", "_")
        if key == "csp":
            return list(CSP_PROFILE_COLUMNS)
        config = WAVEFORM_MEASURE_CONFIGS.get(key)
        if config is None:
            return None
        return (
            [f"{config['prefix']}_{isi}" for isi in config["isis"]]
            + [config["avg_column"]]
        )

    def _cohort_restricted_df(
        self, df: pd.DataFrame | None, pid, *, visit_date=None, value_columns=None,
    ) -> tuple:
        """Narrow the reference cohort to one study and one hemisphere.

        Returns ``(dataframe, patient_label_base, control_label_base,
        scope_label)``. The selected participant is exempt from both
        restrictions, so their own traces still render in full — including both
        hemispheres overlaid when the visit was tested on each — while every
        cohort member contributes a single hemisphere and (where the archive
        allows it) only their own study.

        The hemisphere pass runs first so the study pass judges whether a cohort
        is usable on the rows that will really be plotted.
        """
        if df is None or df.empty:
            return df, None, None, None
        study = participant_study(df, pid, visit_date=visit_date)
        restricted = restrict_cohort_to_analysis_cortex(
            df, exempt_id=pid, exempt_study=study,
        )
        restricted, study_applied = restrict_cohort_to_study(
            restricted, study, exempt_id=pid, value_columns=value_columns,
        )
        patient_label, control_label = cohort_label_bases(study, study_applied)
        return (
            restricted,
            patient_label,
            control_label,
            cohort_scope_label(study, study_applied),
        )

    def get_analysis_cortex(self, participant_id=None) -> str | None:
        """Return the hemisphere a participant contributes to cohort averages.

        Read-only helper for panels and captions that want to state which side
        the averages came from. ``None`` when the participant has no hemisphere
        recorded at all.
        """
        df = self._dataframe
        if df is None:
            return None
        pid, date = self.get_selected_participant()
        if participant_id is not None:
            pid, date = participant_id, None
        if pid is None:
            return None
        return analysis_cortex_for(
            df, int(pid),
            visit_date=date.strftime(self._DATE_FMT) if date is not None else None,
        )

    def get_export_dataframe(self) -> pd.DataFrame | None:
        """Return the working DataFrame with excluded tests blanked.

        Used for CSV/dataframe export so excluded measurements are blank in the
        exported file. The in-memory DataFrame is left untouched.
        """
        if self._dataframe is None:
            return None
        return self._export_frame(self._measure_excluded_df(self._dataframe))

    def get_archive_dataframe(self) -> pd.DataFrame | None:
        """The frame the TMS send uses: ``get_export_dataframe()`` with only the *manual* exclusions
        applied, not the cohort outlier bounds. The clinic's slides compare the visit's own values with
        the cohort after the bounds, so the outlier visit must keep its own values here (``tms_send``
        applies the bounds to the cohort itself). The plain CSV/PDF exports do not use this."""
        if self._dataframe is None:
            return None
        return self._export_frame(self._measure_excluded_df(self._dataframe, use_outlier_bounds=False))

    def _export_frame(self, df: pd.DataFrame) -> pd.DataFrame:
        # When the data came from a schema-stale archive that was NOT re-parsed
        # (the fast "archive as-is" path), the newer parser columns (e.g. SR/SD)
        # are present-but-empty. Exporting them would yield a CSV whose header
        # looks schema-current, so the staleness check would never fire again and
        # SR/SD would stay silently unavailable forever. Drop those empty,
        # newly-synthesised columns so the exported archive re-parses next load.
        if self._schema_stale and self._stale_raw_cols is not None:
            df = self._drop_synthesised_empty_columns(df)
        return df

    def _drop_synthesised_empty_columns(self, df: pd.DataFrame) -> pd.DataFrame:
        """Drop columns that are entirely empty AND absent from the loaded
        archive's raw header — i.e. columns normalisation synthesised for a
        stale archive that carry no data.

        Uses the load-time snapshot ``self._stale_raw_cols`` (not a fresh read of
        ``self._csv_path``) so the decision reflects the header this frame was
        actually loaded from, even if the path changed or the file was replaced.
        """
        raw_cols = self._stale_raw_cols or set()
        to_drop = [
            c for c in df.columns
            if c not in raw_cols and df[c].isna().all()
        ]
        return df.drop(columns=to_drop) if to_drop else df

    # ── Participant / test queries (for the exclusion page) ──

    def get_participant_overviews(self) -> list[dict]:
        """Return one summary row per participant for the exclusion page.

        Each dict has: ``id``, ``study``, ``subject_type``, ``visit_count``,
        ``excluded_count`` (number of excluded tests).
        """
        df = self._dataframe
        if df is None or "ID" not in df.columns:
            return []
        ids = pd.to_numeric(df["ID"], errors="coerce")
        overviews: list[dict] = []
        for pid in sorted(int(i) for i in ids.dropna().unique()):
            rows = df[ids == pid]
            overviews.append({
                "id": pid,
                "study": self._first_str(rows, "Study"),
                "subject_type": self._first_str(rows, "Subject_type"),
                "visit_count": (
                    int(rows["Date"].dropna().nunique())
                    if "Date" in rows.columns else 0
                ),
                "excluded_count": self.get_excluded_test_count(pid),
            })
        return overviews

    def get_participant_tests(self, pid) -> list[dict]:
        """Return the excludable tests a participant has data for.

        Each dict has: ``key``, ``label``, ``excluded``.
        """
        df = self._dataframe
        if df is None or "ID" not in df.columns:
            return []
        try:
            pid_int = int(pid)
        except (ValueError, TypeError):
            return []
        ids = pd.to_numeric(df["ID"], errors="coerce")
        rows = df[ids == pid_int]
        if rows.empty:
            return []
        excluded = self._excluded_tests.get(pid_int, set())
        return [
            {"key": k, "label": self._test_label(k), "excluded": k in excluded}
            for k in self._test_keys_present(rows)
        ]

    def get_participant_measurements(self, pid) -> list[dict]:
        """Return read-only per-visit reference rows for one participant.

        Each dict has: ``date``, ``cortex``, ``subject_type``, ``tests`` (a
        list of measure labels that have data). Used to show the user what
        data a participant contributes.
        """
        df = self._dataframe
        if df is None or "ID" not in df.columns:
            return []
        try:
            pid_int = int(pid)
        except (ValueError, TypeError):
            return []
        ids = pd.to_numeric(df["ID"], errors="coerce")
        rows = df[ids == pid_int]
        if rows.empty:
            return []

        measurements: list[dict] = []
        group_cols = [
            c for c in ("Date", "Stimulated_cortex") if c in rows.columns
        ]
        if group_cols:
            for key, group in rows.groupby(group_cols, dropna=False):
                key_vals = key if isinstance(key, tuple) else (key,)
                info = dict(zip(group_cols, key_vals))
                measurements.append({
                    "date": str(info.get("Date", "") or "").strip(),
                    "cortex": str(info.get("Stimulated_cortex", "") or "").strip(),
                    "subject_type": self._first_str(group, "Subject_type"),
                    "tests": [self._test_label(k) for k in self._test_keys_present(group)],
                })
        else:
            measurements.append({
                "date": "", "cortex": "",
                "subject_type": self._first_str(rows, "Subject_type"),
                "tests": [self._test_label(k) for k in self._test_keys_present(rows)],
            })
        measurements.sort(key=lambda m: self._sort_key_date(m["date"]))
        return measurements

    @staticmethod
    def _first_str(rows: pd.DataFrame, column: str) -> str:
        """First non-null value of *column* as a stripped string ('' if none)."""
        if column not in rows.columns:
            return ""
        non_null = rows[column].dropna()
        if non_null.empty:
            return ""
        return str(non_null.iloc[0]).strip()

    def _sort_key_date(self, raw: str):
        """Sort key that orders parseable dates chronologically, blanks last."""
        try:
            return (0, datetime.strptime(raw, self._DATE_FMT))
        except (ValueError, TypeError):
            return (1, raw)

    # ── Cortex selection ──────────────────────────────────

    def get_cortex_options(
        self,
        pid: int,
        date: datetime,
        study_filter: str | None = None,
    ) -> list[str]:
        """Return unique Stimulated_cortex values for a (pid, date) pair."""
        df = self._dataframe
        if df is None or "Stimulated_cortex" not in df.columns:
            return []
        df = self._filter_by_study(df, study_filter)
        date_str = date.strftime(self._DATE_FMT)
        rows = df[
            (pd.to_numeric(df["ID"], errors="coerce") == pid)
            & (df["Date"] == date_str)
        ]
        vals = (
            rows["Stimulated_cortex"].astype("string").fillna("").str.strip()
            .replace("", pd.NA).dropna().unique()
        )
        return sorted(str(v) for v in vals)

    def set_selected_cortex(self, cortex: str | list[str] | None):
        """Store the user's cortex selection.

        A single string means one cortex; a list means 'Both'.
        None means no filtering (single cortex detected automatically).
        """
        self._selected_cortex = cortex

    def get_selected_cortex(self) -> str | list[str] | None:
        return getattr(self, "_selected_cortex", None)

    def _require_dataframe(self, df: pd.DataFrame | None = None) -> pd.DataFrame:
        """Return *df*, falling back to the loaded frame; raise if there is none."""
        if df is None:
            df = self._dataframe
        if df is None:
            raise ValueError("No DataFrame available.")
        return df

    def _get_cortex_filtered_df(
        self, cortex_value: str | None = None, df: pd.DataFrame | None = None,
    ) -> pd.DataFrame:
        """Return *df* (or the main DataFrame) filtered to a cortex value.

        If *cortex_value* is None, returns the frame unfiltered.
        """
        df = self._require_dataframe(df)
        if cortex_value is None or "Stimulated_cortex" not in df.columns:
            return df
        return df[
            df["Stimulated_cortex"].astype("string").fillna("").str.strip() == cortex_value
        ]

    # ── Recording-target selection ────────────────────────

    def get_target_options(
        self,
        pid: int,
        date: datetime,
        study_filter: str | None = None,
    ) -> list[str]:
        """Return the recording-target labels for one participant-visit.

        e.g. ``["Right FDI", "Right TA"]`` for a visit that recorded the same
        measures from a hand and a leg muscle.  Returns ``[]`` when the frame
        carries no muscle data at all — an archive that predates recording
        targets — so callers can fall back to the cortex selector.
        """
        df = self._dataframe
        if df is None or MUSCLE_COLUMN not in df.columns:
            return []
        df = self._filter_by_study(df, study_filter)
        date_str = date.strftime(self._DATE_FMT)
        rows = df[
            (pd.to_numeric(df["ID"], errors="coerce") == pid)
            & (df["Date"] == date_str)
        ]
        if rows.empty:
            return []
        # Rows with no muscle (a visit-level recording that could not be
        # attributed) are not selectable targets — they stay visible under
        # every target instead, see restrict_participant_to_target.
        return target_labels_in(rows)

    def set_selected_targets(self, targets: list[str] | None):
        """Store the user's recording-target selection (a list of labels)."""
        self._selected_targets = [str(t) for t in targets] if targets else []

    def get_selected_targets(self) -> list[str]:
        return list(getattr(self, "_selected_targets", []))

    def _get_target_filtered_df(
        self, target: str | None = None, df: pd.DataFrame | None = None,
    ) -> pd.DataFrame:
        """Return *df* with the selected participant restricted to one target.

        Only the **selected participant's** rows are filtered.  Cohort
        reference groups stay pooled across muscles by design, so every other
        participant's rows pass through untouched — a right-TA trace is still
        drawn against the whole reference cohort, not a TA-only subset.

        The participant's own rows that carry no target at all are kept too:
        they hold visit-level data (CMAP/MUNIX tables) that belongs to the
        visit rather than to one muscle.
        """
        df = self._require_dataframe(df)
        pid, _date = self.get_selected_participant()
        return restrict_participant_to_target(df, pid, target)

    def _get_muscle_filtered_df(
        self, muscle: str | None = None, df: pd.DataFrame | None = None,
    ) -> pd.DataFrame:
        """Return *df* with the selected participant restricted to one muscle.

        Both recorded sides are kept, so a visit tested on each hemisphere
        overlays its two traces on one figure instead of splitting into two.
        """
        df = self._require_dataframe(df)
        pid, _date = self.get_selected_participant()
        return restrict_participant_to_muscle(df, pid, muscle)

    def _participant_cortices(
        self, pid: int, date, df: pd.DataFrame | None = None,
    ) -> list[str]:
        """Return the hemispheres one participant-visit was stimulated on.

        Sorted and de-duplicated, so ``["L", "R"]`` means there are two traces
        to overlay and a single-element list means there is nothing to split.

        *date* of ``None`` spans every visit the participant has, which is what
        a longitudinal figure needs: the hemispheres worth overlaying there are
        the ones across their history, not the ones at one visit.
        """
        if df is None:
            df = self._dataframe
        if df is None or "Stimulated_cortex" not in df.columns:
            return []
        rows = df[pd.to_numeric(df["ID"], errors="coerce") == pid]
        if date is not None:
            rows = rows[rows["Date"] == date.strftime(self._DATE_FMT)]
        values = (
            rows["Stimulated_cortex"].astype("string")
            .fillna("").str.strip().replace("", pd.NA).dropna().unique()
        )
        return sorted(str(v) for v in values)

    def _target_muscles(self, pid: int, date) -> dict:
        """Map each of a visit's target labels to the muscle it recorded.

        Built from the rows rather than by parsing the labels back apart: the
        muscle is free text in the .MEM header, so an unrecognised value is
        kept verbatim and could not be split off a label reliably.

        *date* of ``None`` maps every target the participant has, across all
        their visits. A participant whose visits alternate sides has a different
        target at each one, so a label resolved against a single visit comes back
        unknown as soon as the selected date moves.
        """
        df = self._dataframe
        if df is None or MUSCLE_COLUMN not in df.columns:
            return {}
        rows = df[pd.to_numeric(df["ID"], errors="coerce") == pid]
        if date is not None:
            rows = rows[rows["Date"] == date.strftime(self._DATE_FMT)]
        mapping: dict = {}
        for _, row in rows.iterrows():
            muscle, side = target_key(row[MUSCLE_COLUMN], row.get(SIDE_COLUMN))
            if not muscle:
                continue
            mapping[target_label(muscle, side)] = muscle
        return mapping

    def _group_targets_by_muscle(self, targets: list[str]) -> list:
        """Group selected target labels by muscle, keeping selection order.

        Returns ``[(group_label, [target_label, ...]), ...]``. A muscle recorded
        from both sides yields one group of two targets — the pair that gets
        overlaid — and its group label drops the side (``"FDI"``) because the
        figure shows both. Labels whose muscle cannot be resolved fall back to
        a group of their own, which reproduces the per-target behaviour.
        """
        pid, date = self.get_selected_participant()
        muscles = self._target_muscles(pid, date) if pid is not None else {}
        grouped: dict = {}
        order: list = []
        for label in targets:
            key = muscles.get(label, label)
            if key not in grouped:
                grouped[key] = []
                order.append(key)
            grouped[key].append(label)
        return [
            (key if len(grouped[key]) > 1 else grouped[key][0], grouped[key])
            for key in order
        ]

    def _target_scoped_dataframe(self, graph_type: str | None = None) -> pd.DataFrame:
        """The working DataFrame, narrowed to the single selected target.

        The specially-built figures (SR/SD curves, CMAP/MUNIX tables) read
        their rows straight from the frame instead of going through
        ``plot_mem_graph``, so the target filter has to be applied for them
        here rather than via a ``data_df`` keyword.

        *graph_type* exempts the figures that describe the whole **visit**
        rather than one recording -- the nerve-conduction tables read the same
        whichever muscle is being looked at, so narrowing them hides a result
        recorded from another muscle or side. The SR and SD curves are
        deliberately not exempt: a left-APB recruitment curve is a different
        recording from the right APB's.
        """
        df = self._require_dataframe()
        if graph_type and str(graph_type).strip().lower() in self._TARGET_INDEPENDENT_GRAPH_TYPES:
            return df
        targets = self.get_selected_targets()
        if len(targets) == 1:
            return self._get_target_filtered_df(targets[0], df=df)
        return df

    def _target_suffix(self) -> str:
        """The ``" — Right FDI"`` suffix for figure titles, or ``""``.

        Empty whenever the visit has only one recording target: with nothing to
        disambiguate, the muscle belongs on the report's title page, not on
        every plot.  When both sides of one muscle are overlaid on the figure
        the suffix names the muscle alone (``"FDI"``), since the sides are
        already told apart by the plot's stimulated-cortex legend.
        """
        targets = self.get_selected_targets()
        pid, date = self.get_selected_participant()
        if not targets or pid is None or date is None:
            return ""
        if len(self.get_target_options(pid, date)) < 2:
            return ""
        if len(targets) == 1:
            return targets[0]
        groups = self._group_targets_by_muscle(targets)
        return groups[0][0] if len(groups) == 1 else ""

    # ── CMAP figure ───────────────────────────────────────

    def _build_cmap_figure_for_selected(self, pid: int, date) -> tuple:
        """Build a CMAP table figure for the selected participant/visit.

        Returns a ``(Figure, None, dict)`` tuple so it slots into the same
        plumbing as ``plot_mem_graph`` results.
        """
        from reports.report_builder import (
            _build_cmap_table_figure,
            _extract_cmap_rows_for_visit,
        )
        from processing.visualizer import format_participant_label

        df = self._target_scoped_dataframe("cmap_table")

        date_str = date.strftime(self._DATE_FMT)
        p_rows = df[pd.to_numeric(df["ID"], errors="coerce") == pid]
        cmap_rows = _extract_cmap_rows_for_visit(p_rows, date_str)
        if not cmap_rows:
            raise ValueError("No CMAP data for this visit.")

        plabel = format_participant_label(pid)
        fig = _build_cmap_table_figure(
            plabel, cmap_rows, date_str, self._target_suffix() or None,
        )
        return fig, None, {"cmap_row_count": len(cmap_rows)}

    def _build_munix_figure_for_selected(self, pid: int, date) -> tuple:
        """Build a MUNIX table figure for the selected participant/visit."""
        from reports.report_builder import (
            _build_munix_table_figure,
            _extract_munix_rows_for_visit,
        )
        from processing.visualizer import format_participant_label

        df = self._target_scoped_dataframe("munix_table")

        date_str = date.strftime(self._DATE_FMT)
        p_rows = df[pd.to_numeric(df["ID"], errors="coerce") == pid]
        munix_rows = _extract_munix_rows_for_visit(p_rows, date_str)
        if not munix_rows:
            raise ValueError("No MUNIX data for this visit.")

        plabel = format_participant_label(pid)
        fig = _build_munix_table_figure(
            plabel, munix_rows, date_str, self._target_suffix() or None,
        )
        return fig, None, {"munix_row_count": len(munix_rows)}

    # ── Peripheral (SR/SD) plot-data loading ──────────────

    def _get_mem_file_index(self) -> dict:
        """Return a memoized ``{filename: Path}`` index over the MEM folder(s).

        Rebuilt only when the configured paths / recursion change, so a
        peripheral (SR/SD) plot that falls back to reading its source file does
        not trigger a full directory re-scan on every click.
        """
        from parser.mem_parser import iter_mem_files

        key = (tuple(self._mem_paths), bool(self._mem_recursive))
        if self._mem_file_index is None or self._mem_index_key != key:
            self._mem_file_index = {
                p.name: p
                for p in iter_mem_files(self._mem_paths, recursive=self._mem_recursive)
            }
            self._mem_index_key = key
        return self._mem_file_index

    @staticmethod
    def _first_json_list(rows: pd.DataFrame, column: str) -> list[dict]:
        """Return the first non-empty JSON list stored in *column*, or ``[]``.

        Lets SR/SD plot data be rebuilt straight from the DataFrame/CSV — fast,
        and works from an archived CSV without the source .MEM present.
        """
        if column not in rows.columns:
            return []
        for raw in rows[column].tolist():
            if raw is None or (isinstance(raw, float) and pd.isna(raw)):
                continue
            text = str(raw).strip()
            if not text or text.lower() == "nan" or text == "[]":
                continue
            try:
                parsed = json.loads(text)
            except (ValueError, TypeError):
                continue
            if isinstance(parsed, list) and parsed:
                return [p for p in parsed if isinstance(p, dict)]
        return []

    def _source_file_names(self, rows: pd.DataFrame) -> list[str]:
        """Flatten a visit's (possibly coalesced) ``source_file`` cells to names."""
        names: list[str] = []
        for value in rows["source_file"].tolist():
            if value is None or (isinstance(value, float) and pd.isna(value)):
                continue
            names.extend(n.strip() for n in str(value).split(";") if n.strip())
        return names

    # ── Stimulus-Response figure ──────────────────────────

    def _load_sr_curve_for_rows(self, rows: pd.DataFrame) -> tuple[list[dict], float | None]:
        """Load the stimulus-response curve for a visit.

        Prefers the curve persisted in the DataFrame/CSV (``SR_curve``) so the
        plot renders quickly and works from an archived CSV alone. Falls back to
        re-parsing the source .MEM (older archives that predate the stored
        column). Returns ``([], max_cmap)`` when no curve is found.
        """
        max_cmap: float | None = None
        if SR_MAX_COLUMN in rows.columns:
            stored = pd.to_numeric(rows[SR_MAX_COLUMN], errors="coerce").dropna()
            if not stored.empty:
                max_cmap = float(stored.iloc[0])

        # 1) Stored curve column — no file access needed.
        curve = self._first_json_list(rows, SR_CURVE_COLUMN)
        if curve:
            return curve, max_cmap

        # 2) Fall back to re-reading the source .MEM (cached file index).
        from parser.sr_parser import parse_sr_file

        names = self._source_file_names(rows)
        if not names:
            return [], max_cmap
        file_index = self._get_mem_file_index()
        for name in names:
            path = file_index.get(name)
            if path is None:
                continue
            try:
                block = parse_sr_file(path)
            except OSError:
                continue
            if block.get("curve"):
                return block["curve"], (
                    max_cmap if max_cmap is not None else block.get("max_cmap_1ms")
                )
        return [], max_cmap

    def _sr_recordings_for_rows(self, rows: pd.DataFrame) -> list[dict]:
        """One entry per SR recording among *rows*.

        Since recording-target splitting, a visit may hold several SR-SD rows
        (a left and a right FDI recording, or two recordings whose side is
        unknown); each row's curve is paired with its own reference amplitude.
        Rows predating the payload columns fall back to the historical
        whole-visit load, which reproduces the single-recording behaviour.
        """
        from processing.df_builder import row_has_sr_sd_payload

        recordings: list[dict] = []
        for _, row in rows.iterrows():
            if not row_has_sr_sd_payload(row):
                continue
            curve, max_cmap = self._load_sr_curve_for_rows(row.to_frame().T)
            if not curve:
                continue
            recordings.append({
                "curve": curve, "max_cmap": max_cmap,
                "muscle": row.get(MUSCLE_COLUMN), "side": row.get(SIDE_COLUMN),
            })
        if recordings:
            return recordings

        curve, max_cmap = self._load_sr_curve_for_rows(rows)
        if curve:
            return [{
                "curve": curve, "max_cmap": max_cmap,
                "muscle": None, "side": None,
            }]
        return []

    def _build_sr_figure_for_selected(self, pid: int, date) -> tuple:
        """Build the stimulus-response scatter(s) for the selected visit.

        Returns a ``(Figure, None, dict)`` tuple — or
        ``(list[Figure], list, dict)`` when the visit holds several SR
        recordings — so it slots into the same plumbing as ``plot_mem_graph``
        results. Each plot covers this participant only, with its own
        reference Max CMAP at 1 ms annotated on top; a recording that cannot
        be attributed to a side carries the amber caveat.
        """
        from reports.report_builder import (
            _build_sr_figure,
            recording_label_and_note,
        )
        from processing.visualizer import format_participant_label

        df = self._target_scoped_dataframe()

        date_str = date.strftime(self._DATE_FMT)
        rows = df[
            (pd.to_numeric(df["ID"], errors="coerce") == pid)
            & (df["Date"] == date_str)
        ]
        if rows.empty:
            raise ValueError("No stimulus-response data for this visit.")

        recordings = self._sr_recordings_for_rows(rows)
        if not recordings:
            raise ValueError("No stimulus-response data for this visit.")

        plabel = format_participant_label(pid)
        total = len(recordings)
        base_label = self._target_suffix() or None
        figures: list = []
        keys: list = []
        per_key: dict = {}
        for index, rec in enumerate(recordings):
            label, note = recording_label_and_note(
                rec["muscle"], rec["side"], index, total, base_label,
            )
            figures.append(_build_sr_figure(
                plabel, rec["curve"], rec["max_cmap"], date_str, label, note,
            ))
            key = f"recording_{index + 1}"
            keys.append(key)
            per_key[key] = {
                "sr_max_cmap_1ms": rec["max_cmap"],
                "sr_point_count": len(rec["curve"]),
            }

        data = {
            "sr_max_cmap_1ms": recordings[0]["max_cmap"],
            "sr_point_count": len(recordings[0]["curve"]),
        }
        if total == 1:
            return figures[0], None, data
        data["figure_keys"] = keys
        data["recordings"] = per_key
        return figures, [None] * total, data

    # ── Strength-duration figures ─────────────────────────

    def _load_sd_points_for_rows(
        self, rows: pd.DataFrame,
    ) -> tuple[list[dict], float | None, float | None]:
        """Load the charge-duration points for a visit.

        Prefers the points persisted in the DataFrame/CSV (``SD_points``) so the
        plots render quickly and work from an archived CSV alone. Falls back to
        re-parsing the source .MEM (older archives that predate the stored
        column). Returns ``([], None, None)`` when no points are found. The
        derived scalars are best-effort here; callers prefer the stored
        ``Rheobase_mA`` / ``Tau_SD_ms`` columns.
        """
        # 1) Stored points column — no file access needed.
        points = self._first_json_list(rows, SD_POINTS_COLUMN)
        if points:
            return points, None, None

        # 2) Fall back to re-reading the source .MEM (cached file index).
        from parser.strength_duration_parser import parse_strength_duration_file

        names = self._source_file_names(rows)
        if not names:
            return [], None, None
        file_index = self._get_mem_file_index()
        for name in names:
            path = file_index.get(name)
            if path is None:
                continue
            try:
                block = parse_strength_duration_file(path)
            except OSError:
                continue
            if block.get("points"):
                return (
                    block["points"],
                    block.get("rheobase_mA"),
                    block.get("tau_sd_ms"),
                )
        return [], None, None

    def _stored_sd_scalars(self, rows: pd.DataFrame, rheobase, tau):
        """Prefer the DataFrame's stored SD scalars over re-parsed values.

        They are the values persisted to CSV and match what other views report.
        """
        if SD_RHEOBASE_COLUMN in rows.columns:
            stored = pd.to_numeric(rows[SD_RHEOBASE_COLUMN], errors="coerce").dropna()
            if not stored.empty:
                rheobase = float(stored.iloc[0])
        if SD_TAU_COLUMN in rows.columns:
            stored = pd.to_numeric(rows[SD_TAU_COLUMN], errors="coerce").dropna()
            if not stored.empty:
                tau = float(stored.iloc[0])
        return rheobase, tau

    def _sd_recordings_for_rows(self, rows: pd.DataFrame) -> list[dict]:
        """One entry per SR-SD recording among *rows* with charge-duration data.

        The per-row counterpart of :meth:`_sr_recordings_for_rows`: each
        recording's points are paired with that row's own scalars, so a
        figure's fit is drawn from the same recording as its scatter.
        """
        from processing.df_builder import row_has_sr_sd_payload

        recordings: list[dict] = []
        for _, row in rows.iterrows():
            if not row_has_sr_sd_payload(row):
                continue
            one = row.to_frame().T
            points, rheobase, tau = self._load_sd_points_for_rows(one)
            if not points:
                continue
            rheobase, tau = self._stored_sd_scalars(one, rheobase, tau)
            recordings.append({
                "points": points, "rheobase": rheobase, "tau": tau,
                "muscle": row.get(MUSCLE_COLUMN), "side": row.get(SIDE_COLUMN),
            })
        if recordings:
            return recordings

        points, rheobase, tau = self._load_sd_points_for_rows(rows)
        if points:
            rheobase, tau = self._stored_sd_scalars(rows, rheobase, tau)
            return [{
                "points": points, "rheobase": rheobase, "tau": tau,
                "muscle": None, "side": None,
            }]
        return []

    def _sd_context_for_selected(self, pid: int, date):
        """Shared setup for the two strength-duration figures.

        Returns ``(participant_label, date_str, recordings)`` — one dict per
        SR-SD recording of the visit, each pairing its own points with its own
        stored scalars — and raises ``ValueError`` when the visit has no
        charge-duration data.
        """
        from processing.visualizer import format_participant_label

        df = self._target_scoped_dataframe()

        date_str = date.strftime(self._DATE_FMT)
        rows = df[
            (pd.to_numeric(df["ID"], errors="coerce") == pid)
            & (df["Date"] == date_str)
        ]
        if rows.empty:
            raise ValueError("No strength-duration data for this visit.")

        recordings = self._sd_recordings_for_rows(rows)
        if not recordings:
            raise ValueError("No strength-duration data for this visit.")

        return format_participant_label(pid), date_str, recordings

    def _build_strength_duration_curve_for_selected(self, pid: int, date) -> tuple:
        """Build the strength-duration curve(s) for the selected visit.

        Returns a ``(Figure, None, dict)`` tuple — or a list-of-figures tuple
        when the visit holds several SR-SD recordings — so it slots into the
        same plumbing as ``plot_mem_graph`` results. Participant-only; each
        fitted hyperbola uses that recording's own QtracP-derived rheobase
        and tau.
        """
        from reports.report_builder import (
            _build_strength_duration_curve_figure,
            recording_label_and_note,
        )

        plabel, date_str, recordings = self._sd_context_for_selected(pid, date)
        total = len(recordings)
        base_label = self._target_suffix() or None
        figures: list = []
        keys: list = []
        per_key: dict = {}
        for index, rec in enumerate(recordings):
            label, note = recording_label_and_note(
                rec["muscle"], rec["side"], index, total, base_label,
            )
            figures.append(_build_strength_duration_curve_figure(
                plabel, rec["points"], rec["rheobase"], rec["tau"], date_str,
                label, note,
            ))
            key = f"recording_{index + 1}"
            keys.append(key)
            per_key[key] = {
                "rheobase_mA": rec["rheobase"],
                "tau_sd_ms": rec["tau"],
                "sd_point_count": len(rec["points"]),
            }

        data = {
            "rheobase_mA": recordings[0]["rheobase"],
            "tau_sd_ms": recordings[0]["tau"],
            "sd_point_count": len(recordings[0]["points"]),
        }
        if total == 1:
            return figures[0], None, data
        data["figure_keys"] = keys
        data["recordings"] = per_key
        return figures, [None] * total, data

    def _build_charge_duration_weiss_for_selected(self, pid: int, date) -> tuple:
        """Build the charge-duration (Weiss) plot(s) for the selected visit.

        Returns a ``(Figure, None, dict)`` tuple — or a list-of-figures tuple
        when the visit holds several SR-SD recordings. Each straight line uses
        that recording's own rheobase (slope) and tau (x-intercept = -tau);
        the fit R^2 is of that recording's measured charge points.
        """
        from reports.report_builder import (
            _build_charge_duration_figure,
            recording_label_and_note,
        )
        from parser.strength_duration_parser import charge_duration_r_squared

        plabel, date_str, recordings = self._sd_context_for_selected(pid, date)
        total = len(recordings)
        base_label = self._target_suffix() or None
        figures: list = []
        keys: list = []
        per_key: dict = {}
        for index, rec in enumerate(recordings):
            label, note = recording_label_and_note(
                rec["muscle"], rec["side"], index, total, base_label,
            )
            r2 = charge_duration_r_squared(
                rec["points"], rec["rheobase"], rec["tau"],
            )
            figures.append(_build_charge_duration_figure(
                plabel, rec["points"], rec["rheobase"], rec["tau"], r2,
                date_str, label, note,
            ))
            key = f"recording_{index + 1}"
            keys.append(key)
            per_key[key] = {
                "rheobase_mA": rec["rheobase"],
                "tau_sd_ms": rec["tau"],
                "r_squared": r2,
                "sd_point_count": len(rec["points"]),
            }

        first = per_key[keys[0]]
        data = dict(first)
        if total == 1:
            return figures[0], None, data
        data["figure_keys"] = keys
        data["recordings"] = per_key
        return figures, [None] * total, data

    # ── Header figure ─────────────────────────────────────

    def build_header_figure(self):
        """Build a standalone header page figure for the selected participant."""
        pid, date = self.get_selected_participant()
        if pid is None or date is None:
            raise ValueError("No participant/date selected.")
        df = self._require_dataframe()

        date_str = date.strftime(self._DATE_FMT)
        rows = df[
            (pd.to_numeric(df["ID"], errors="coerce") == pid)
            & (df["Date"] == date_str)
        ]
        if rows.empty:
            rows = df[pd.to_numeric(df["ID"], errors="coerce") == pid]

        cortex = self.get_selected_cortex()
        if isinstance(cortex, str) and "Stimulated_cortex" in rows.columns:
            rows = rows[
                rows["Stimulated_cortex"].astype("string").fillna("").str.strip() == cortex
            ]

        return build_header_only_figure(rows)

    # ── Visualization ─────────────────────────────────────

    def _rows_for_selected_visit(
        self, apply_cortex: bool = True, target: str | None = None,
    ) -> pd.DataFrame | None:
        """Return the DataFrame rows for the currently selected (pid, date).

        Does the filter **once** so callers that need to check many
        graph-availability conditions don't re-scan the DataFrame per query.
        Returns ``None`` when no participant/date is selected. When
        *apply_cortex* is ``False`` the single-cortex filter is skipped — used
        for peripheral / visit-level graphs whose data carries no cortex.

        *target* restricts the rows to one recording target; pass ``None`` to
        keep every target of the visit.
        """
        pid, date = self.get_selected_participant()
        df = self._dataframe
        if df is None or pid is None or date is None:
            return None

        if target:
            df = self._get_target_filtered_df(target, df=df)

        cortex = self.get_selected_cortex()
        if apply_cortex and isinstance(cortex, str):
            df = self._get_cortex_filtered_df(cortex, df=df)

        date_str = date.strftime(self._DATE_FMT)
        return df[
            (pd.to_numeric(df["ID"], errors="coerce") == pid)
            & (df["Date"] == date_str)
        ]

    @staticmethod
    def _rows_have_graph_data(
        rows: pd.DataFrame, graph_type: str, measure: str | None,
    ) -> bool:
        """Given the already-filtered visit rows, decide if *graph_type* has data.

        Pure function; no DataFrame filtering.
        """
        if rows is None or rows.empty:
            return False

        if graph_type in ("visit_timeline", "visit_table"):
            return True

        if graph_type in ("cmap_table", "munix_table"):
            col = "CMAP_table" if graph_type == "cmap_table" else "MUNIX_table"
            if col not in rows.columns:
                return False
            vals = rows[col].dropna().astype(str).str.strip()
            return any(v and v.lower() != "nan" and v != "[]" for v in vals)

        if graph_type == "stimulus_response":
            return SR_MAX_COLUMN in rows.columns and rows[SR_MAX_COLUMN].notna().any()

        if graph_type in ("strength_duration_curve", "charge_duration_weiss"):
            # Both derived scalars are needed to draw the fitted line/curve.
            return (
                SD_RHEOBASE_COLUMN in rows.columns
                and rows[SD_RHEOBASE_COLUMN].notna().any()
                and SD_TAU_COLUMN in rows.columns
                and rows[SD_TAU_COLUMN].notna().any()
            )

        if graph_type in ("rmt_over_time", "rmt_comparison", "rmt_grouped"):
            for col in RMT_COLUMNS:
                if col in rows.columns and rows[col].notna().any():
                    return True
            return False

        if measure == "csp":
            for col in CSP_PROFILE_COLUMNS:
                if col in rows.columns and rows[col].notna().any():
                    return True
            return False

        if measure and measure in WAVEFORM_MEASURE_CONFIGS:
            avg_col = WAVEFORM_MEASURE_CONFIGS[measure]["avg_column"]
            if avg_col in rows.columns and rows[avg_col].notna().any():
                return True
            return False

        return True

    def _participant_has_repeat_trajectory(self, measure: str | None) -> bool:
        """Whether the selected participant has >= 2 visits with a *measure* value.

        Used to gate the cohort-trajectory graphs, which are only meaningful for
        participants with repeated visits. Respects the current single-cortex
        selection (like the other cortex-specific waveform graphs) but scans the
        participant's whole visit history, not just the selected visit.
        """
        if measure is None or measure not in WAVEFORM_MEASURE_CONFIGS:
            return False
        pid, _date = self.get_selected_participant()
        df = self._dataframe
        if df is None or pid is None:
            return False
        cortex = self.get_selected_cortex()
        if isinstance(cortex, str):
            df = self._get_cortex_filtered_df(cortex)
        avg_col = WAVEFORM_MEASURE_CONFIGS[measure]["avg_column"]
        if avg_col not in df.columns:
            return False
        rows = df[pd.to_numeric(df["ID"], errors="coerce") == pid]
        rows = rows[rows[avg_col].notna()]
        if rows.empty:
            return False
        dates = rows["Date"].astype("string").fillna("").str.strip()
        return int(dates[dates != ""].nunique()) >= 2

    def has_data_for_graph(self, graph_type: str, measure: str | None) -> bool:
        """Fast check whether the selected participant has data for a graph type."""
        norm_type = str(graph_type).strip().lower().replace("-", "_").replace(" ", "_")
        if norm_type in self._TRAJECTORY_GRAPH_TYPES:
            return self._participant_has_repeat_trajectory(measure)
        apply_cortex = graph_type not in self._CORTEX_INDEPENDENT_GRAPH_TYPES
        if graph_type in self._CORTEX_INDEPENDENT_GRAPH_TYPES:
            targets: list[str | None] = [None]
        else:
            targets = list(self.get_selected_targets()) or [None]
        for target in targets:
            rows = self._rows_for_selected_visit(
                apply_cortex=apply_cortex, target=target,
            )
            if rows is not None and self._rows_have_graph_data(
                rows, graph_type, measure,
            ):
                return True
        return False

    def graph_availability_map(
        self, entries: list,
    ) -> dict[str, bool]:
        """Bulk availability check — one DataFrame filter, N pure-Python lookups.

        *entries* is an iterable of objects with ``.key``, ``.graph_type`` and
        ``.measure`` attributes (e.g. ``GraphEntry`` from the visualization
        panel). Returns a ``{key: bool}`` dict.

        Use this instead of calling ``has_data_for_graph`` in a loop — it
        eliminates the O(N × df_filter) cost when the visualization panel
        refreshes its ~90 checkboxes.

        Cortex-independent (peripheral / visit-level) graphs are checked
        against the unfiltered visit rows so a single-cortex selection never
        hides SR/SD/CMAP/MUNIX data, which lives on cortex-less rows.

        With several recording targets selected, a graph counts as available
        when **any** selected target can draw it: ticking both hands and a leg
        must not grey out a measure that only the hand recording carries.
        """
        targets = self.get_selected_targets()
        rows_all = self._rows_for_selected_visit(apply_cortex=False)
        if rows_all is None:
            return {e.key: False for e in entries}

        # One filtered view per selected target, computed once and reused
        # across every entry (the panel refreshes ~90 checkboxes at a time).
        per_target = [
            self._rows_for_selected_visit(target=t) for t in targets
        ] or [self._rows_for_selected_visit()]

        result: dict[str, bool] = {}
        for e in entries:
            norm_type = str(e.graph_type).strip().lower().replace("-", "_").replace(" ", "_")
            if norm_type in self._TRAJECTORY_GRAPH_TYPES:
                result[e.key] = self._participant_has_repeat_trajectory(e.measure)
            elif e.graph_type in self._CORTEX_INDEPENDENT_GRAPH_TYPES:
                result[e.key] = self._rows_have_graph_data(
                    rows_all, e.graph_type, e.measure,
                )
            else:
                result[e.key] = any(
                    self._rows_have_graph_data(rows, e.graph_type, e.measure)
                    for rows in per_target
                )
        return result

    # ── Title builder ────────────────────────────────────

    # Graph types whose builder takes an explicit ``group_by_cortex`` flag to
    # split one participant's trace per stimulated hemisphere.
    _GRAPH_TYPE_NEEDS_CORTEX_OVERLAY = {
        "over_time", "participant_over_time", "timeline", "longitudinal",
        "trajectory", "measure_trajectory", "cohort_trajectory",
        "visit_profiles", "participant_visit_profiles", "visit_profile_grid",
        "rmt_over_time", "participant_rmt_over_time",
    }

    # Cohort-trajectory graph types are only meaningful when the selected
    # participant has repeated visits, so their availability is judged
    # participant-wide (>= 2 visits with a value), not on the selected visit's
    # rows like the other waveform graphs.
    _TRAJECTORY_GRAPH_TYPES = frozenset({
        "trajectory", "measure_trajectory", "cohort_trajectory",
    })

    # The profile builders overlay one trace per hemisphere on their own, by
    # detecting several cortex values among the participant's rows. Passing
    # them a group_by_cortex flag raises TypeError, so they are kept out of
    # the set above and simply handed unfiltered rows.
    _CORTEX_OVERLAY_AUTODETECT_TYPES = frozenset({"profile", "measure_profile"})

    _GRAPH_TYPE_IS_GROUPED = {
        "grouped", "grouped_graph", "cohort", "group_comparison", "comparison",
        "rmt_grouped", "rmt_grouped_graph", "rmt_matched",
        "rmt_comparison", "rmt_group_comparison", "rmt_overall",
    }

    def _cortex_values_with_data(
        self, pid: int, date_str: str, measure: str | None, cortex_list: list[str],
    ) -> list[str]:
        """Return only the cortex values from *cortex_list* that have data."""
        df = self._dataframe
        if df is None or "Stimulated_cortex" not in df.columns:
            return cortex_list

        rows = df[
            (pd.to_numeric(df["ID"], errors="coerce") == pid)
            & (df["Date"] == date_str)
        ]
        if rows.empty:
            return cortex_list

        present = []
        for cv in cortex_list:
            cv_rows = rows[
                rows["Stimulated_cortex"].astype("string").fillna("").str.strip() == cv
            ]
            if cv_rows.empty:
                continue
            # For measure-specific graphs, check the measure column has data
            if measure and measure != "csp" and measure in WAVEFORM_MEASURE_CONFIGS:
                avg_col = WAVEFORM_MEASURE_CONFIGS[measure]["avg_column"]
                if avg_col in cv_rows.columns and cv_rows[avg_col].notna().any():
                    present.append(cv)
            elif measure == "csp":
                if any(c in cv_rows.columns and cv_rows[c].notna().any() for c in CSP_PROFILE_COLUMNS):
                    present.append(cv)
            else:
                # No specific measure (e.g., RMT) — check RMT columns
                has_any = False
                for col in RMT_COLUMNS:
                    if col in cv_rows.columns and cv_rows[col].notna().any():
                        has_any = True
                        break
                if has_any or not RMT_COLUMNS:
                    present.append(cv)
        return present if present else cortex_list

    def _build_graph_title(self, graph_type: str, measure: str | None) -> str | None:
        """Build a title that includes date and cortex info."""
        pid, date = self.get_selected_participant()
        if pid is None or date is None:
            return None

        plabel = format_participant_label(pid)
        date_str = date.strftime(self._DATE_FMT)
        cortex = self.get_selected_cortex()
        cortex_text = ""
        if isinstance(cortex, str):
            cortex_text = cortex
        elif isinstance(cortex, list):
            # Only include cortex values that actually have data for this test
            actual = self._cortex_values_with_data(pid, date_str, measure, cortex)
            cortex_text = " & ".join(actual) if len(actual) > 1 else (actual[0] if actual else "")

        norm_type = str(graph_type).strip().lower().replace("-", "_").replace(" ", "_")

        # Measure label
        mlabel = ""
        if measure and measure != "csp":
            try:
                mlabel = waveform_measure_config(measure)["label"]
            except (KeyError, ValueError):
                mlabel = str(measure).upper()
        elif measure == "csp":
            mlabel = CSP_MEASURE_LABEL

        # Build title based on graph type
        parts = [plabel]

        if norm_type in {"profile", "measure_profile"}:
            parts.append(date_str)
            if cortex_text:
                parts.append(cortex_text)
            if mlabel:
                parts.append(mlabel)
        elif norm_type in {"over_time", "participant_over_time", "timeline", "longitudinal"}:
            if mlabel:
                parts.append(f"Averaged {mlabel} over time")
            if cortex_text:
                parts.append(cortex_text)
        elif norm_type in {"trajectory", "measure_trajectory", "cohort_trajectory"}:
            if mlabel:
                parts.append(f"{mlabel} trajectory vs cohort")
            if cortex_text:
                parts.append(cortex_text)
        elif norm_type in {"visit_profiles", "participant_visit_profiles", "visit_profile_grid"}:
            if mlabel:
                parts.append(f"{mlabel} profile by visit")
            if cortex_text:
                parts.append(cortex_text)
        elif norm_type in {"rmt_over_time", "participant_rmt_over_time"}:
            parts.append("RMT thresholds over time")
            if cortex_text:
                parts.append(cortex_text)
        elif norm_type in {"visit_timeline", "participant_visit_timeline", "visit_dates"}:
            parts.append("Visit timeline")
        elif norm_type in {"visit_table", "visit_tests", "visit_summary", "visit_test_table"}:
            parts.append("Visit summary and tests present")
        else:
            # Grouped/comparison — include date but cortex is N/A (both sides used)
            parts.append(date_str)
            if mlabel:
                parts.append(mlabel)

        # Name the recording only when the visit has more than one: with a
        # single target the muscle is stated once on the report's title page
        # instead of being repeated on every plot.
        suffix = self._target_suffix()
        if suffix:
            parts.append(suffix)

        return " | ".join(parts)

    # ── Figure generation ─────────────────────────────────

    def _generate_figure_per_group(
        self, graph_type: str, measure: str | None, groups: list, *, match_by=None,
    ) -> tuple:
        """Render *graph_type* once per recording-target group.

        A group is normally one muscle, holding every side it was recorded
        from, so a visit tested on both hemispheres produces **one** figure per
        protocol per muscle with the two sides overlaid — not one figure per
        side. The peripheral graphs group per side instead (see
        ``_PER_SIDE_GRAPH_TYPES``), because a left-APB recruitment curve is a
        different recording from a right-APB one rather than the same protocol
        run on the other hemisphere.

        Implemented by re-entering :meth:`generate_figure` with one group
        selected, so every graph type is multiplied the same way without each
        individual figure builder having to know about targets. The recursion
        terminates because a single group never splits again.

        Groups with no data for this graph are skipped rather than raising —
        a visit that recorded T-SICI from the hand and only a stimulus-response
        curve from the leg should still show the hand's T-SICI.

        Returns ``(figures, axes, data)`` where *data* carries three parallel
        lists: ``figure_keys`` (the builder's own sub-key, e.g. ``"RMT50"``, so
        captions keep working), ``figure_targets`` (the group label), and
        ``figure_data`` (that figure's own plot data, so a caption quotes the
        values of the figure it sits under).
        """
        saved = self.get_selected_targets()
        figures: list = []
        axes: list = []
        keys: list = []
        target_labels: list = []
        per_figure: list = []
        try:
            for label, group_targets in groups:
                self.set_selected_targets(list(group_targets))
                try:
                    figs, axs, data = self.generate_figure(
                        graph_type, measure, match_by=match_by,
                    )
                except (ValueError, KeyError):
                    continue  # no data for this group — skip it
                if isinstance(figs, list):
                    sub_keys = (data or {}).get("figure_keys") or [None] * len(figs)
                    for i, fig in enumerate(figs):
                        figures.append(fig)
                        axes.append(axs[i] if isinstance(axs, list) and i < len(axs) else None)
                        keys.append(sub_keys[i] if i < len(sub_keys) else None)
                        target_labels.append(label)
                        per_figure.append(data)
                else:
                    figures.append(figs)
                    axes.append(axs)
                    keys.append(None)
                    target_labels.append(label)
                    per_figure.append(data)
        finally:
            self.set_selected_targets(saved)

        if not figures:
            raise ValueError("No data for the selected recording targets.")

        combined = {
            "figure_keys": keys,
            "figure_targets": target_labels,
            "figure_data": per_figure,
        }
        return figures, axes, combined

    def generate_figure(
        self, graph_type: str, measure: str | None, *, match_by=None,
    ) -> tuple:
        """Call plot_mem_graph and return the raw result tuple.

        Returns (Figure, Axes, dict) or (list[Figure], list[Axes], dict)
        depending on whether the graph type produces multiple figures.

        Handles cortex overlay (both sides overlaid with legend) and
        cortex highlight splitting for grouped graphs automatically.
        """
        pid, date = self.get_selected_participant()
        if pid is None or date is None:
            raise ValueError("No participant/date selected.")

        # Several recording targets selected — render the graph once per group.
        # Cortical graphs group by muscle, so a protocol run on both
        # hemispheres overlays its two sides on one figure; the peripheral
        # graphs stay one figure per side. Done before the dispatch below so
        # every graph type is multiplied the same way, including the
        # specially-built SR/SD and table figures.
        norm_type = str(graph_type).strip().lower()
        targets = self.get_selected_targets()
        group_muscle = None
        if len(targets) > 1 and norm_type not in self._TARGET_INDEPENDENT_GRAPH_TYPES:
            if norm_type in self._PER_SIDE_GRAPH_TYPES:
                groups = [(label, [label]) for label in targets]
            else:
                groups = self._group_targets_by_muscle(targets)
            if len(groups) > 1:
                return self._generate_figure_per_group(
                    graph_type, measure, groups, match_by=match_by,
                )
            # One group holding several sides of one muscle: keep them all and
            # let the plot overlay them, labelled by stimulated cortex.
            group_muscle, targets = groups[0][0], list(groups[0][1])

        # CMAP / MUNIX tables are simple participant-visit tables rendered
        # directly from the DataFrame — no cortex handling, no plot_mem_graph.
        if norm_type == "cmap_table":
            return self._build_cmap_figure_for_selected(pid, date)
        if norm_type == "munix_table":
            return self._build_munix_figure_for_selected(pid, date)
        if norm_type == "stimulus_response":
            return enlarge_result_figures(self._build_sr_figure_for_selected(pid, date))
        if norm_type == "strength_duration_curve":
            return enlarge_result_figures(
                self._build_strength_duration_curve_for_selected(pid, date)
            )
        if norm_type == "charge_duration_weiss":
            return enlarge_result_figures(
                self._build_charge_duration_weiss_for_selected(pid, date)
            )

        cortex = self.get_selected_cortex()
        norm_type = str(graph_type).strip().lower().replace("-", "_").replace(" ", "_")
        title = self._build_graph_title(graph_type, measure)

        # Blank excluded tests in the cohort data before plotting so those
        # measurements don't contribute to group averages. The selected
        # participant is exempted so their own traces still render even if some
        # of their tests are excluded (the plotting layer already removes the
        # highlight from the group means).
        base_df = self._measure_excluded_df(self._dataframe, exempt_id=pid)

        # Narrow the reference cohort to the participant's own study and to one
        # hemisphere per cohort member. The participant's own rows are exempt,
        # so a both-cortex visit still overlays both traces here.
        (
            base_df, patient_label_base, control_label_base, cohort_scope,
        ) = self._cohort_restricted_df(
            base_df, pid,
            visit_date=date.strftime(self._DATE_FMT),
            value_columns=self._cohort_value_columns(norm_type, measure),
        )

        kwargs: dict = dict(
            participant_id=pid,
            mem_date=date.strftime(self._DATE_FMT),
            show=False,
            title=title,
        )

        if match_by is not None:
            kwargs["match_by"] = match_by

        # Name the cohort the plot actually drew, which is not always the
        # requested study (see cohort_filters.restrict_cohort_to_study).
        if patient_label_base and control_label_base:
            if norm_type in self._GRAPH_TYPES_TAKE_COHORT_LABEL_BASE:
                kwargs["patient_label_base"] = patient_label_base
                kwargs["control_label_base"] = control_label_base
            elif norm_type in self._GRAPH_TYPES_TAKE_COHORT_LABEL:
                kwargs["patient_label"] = patient_label_base
                kwargs["control_label"] = control_label_base
            elif (
                norm_type in self._PROFILE_GRAPH_TYPES
                and str(measure).strip().lower() == CSP_MEASURE_KEY
            ):
                kwargs["patient_label_base"] = patient_label_base
                kwargs["control_label_base"] = control_label_base
            elif norm_type in self._TRAJECTORY_GRAPH_TYPES:
                # One cohort band (same subject type), so it is named by
                # scope rather than split into patient/control.
                kwargs["cohort_label_base"] = cohort_scope

        if isinstance(cortex, list) and len(cortex) > 1:
            # "Both" mode
            if norm_type in self._GRAPH_TYPE_NEEDS_CORTEX_OVERLAY:
                # Pass unfiltered data + group_by_cortex flag
                kwargs["data_df"] = base_df
                kwargs["group_by_cortex"] = True
            elif norm_type in self._GRAPH_TYPE_IS_GROUPED:
                # Pass unfiltered data + highlight_cortex_values
                kwargs["data_df"] = base_df
                kwargs["highlight_cortex_values"] = cortex
            else:
                # visit_timeline, visit_table, rmt_over_time — no cortex-specific handling
                kwargs["data_df"] = base_df
        elif isinstance(cortex, str):
            # Single cortex — filter data
            kwargs["data_df"] = self._get_cortex_filtered_df(cortex, df=base_df)
        else:
            kwargs["data_df"] = base_df

        # A single selected target narrows the participant's own rows to that
        # muscle/side. Applied after the cortex branches so it composes with
        # them; the reference cohort is left pooled either way.
        #
        # Graph types that describe the whole *visit* rather than one recording
        # are exempt, which is what _TARGET_INDEPENDENT_GRAPH_TYPES already says
        # of them: the visit date list and the nerve-conduction tables read the
        # same whichever muscle is being looked at. Narrowing them hid visits
        # recorded from another muscle or side -- SNBR-192's timeline showed one
        # of their two visits -- and, when the selected target belonged to a
        # different visit than the selected date, raised "No rows found for
        # participant ID 192 on 20/08/2026" outright.
        if len(targets) == 1 and norm_type not in self._TARGET_INDEPENDENT_GRAPH_TYPES:
            # ...except on a graph that overlays hemispheres, which has to be
            # given both of them. The target carries a side, and the page can
            # only offer the targets of the *selected visit* -- so a participant
            # whose visits alternate sides (SNBR-192: L->R in May, R->L in
            # August) has exactly one target per visit, and filtering by it
            # deletes the other visit. Every longitudinal figure then shows one
            # visit, and the trajectory raises outright for having fewer than
            # two. Narrow to the muscle instead and let the sides overlay, as
            # the report path does.
            muscle = (
                # Resolved across every visit, not just the selected one: a
                # participant whose visits alternate sides has a different
                # target at each, so the selected visit alone cannot name them.
                self._target_muscles(pid, None).get(targets[0])
                if norm_type in self._GRAPH_TYPE_NEEDS_CORTEX_OVERLAY else None
            )
            if muscle:
                kwargs["data_df"] = self._get_muscle_filtered_df(
                    muscle, df=kwargs["data_df"],
                )
                # Both sides are in the frame now, so ask for them to be drawn
                # as separate traces. The plot pools them anyway when splitting
                # would leave no trend (see should_pool_hemispheres) and says so
                # on the figure.
                if len(self._participant_cortices(pid, None, kwargs["data_df"])) > 1:
                    kwargs["group_by_cortex"] = True
            else:
                kwargs["data_df"] = self._get_target_filtered_df(
                    targets[0], df=kwargs["data_df"],
                )
        elif len(targets) > 1 and group_muscle:
            # Both sides of one muscle: narrow to the muscle and let the two
            # hemispheres overlay on the same axes.
            kwargs["data_df"] = self._get_muscle_filtered_df(
                group_muscle, df=kwargs["data_df"],
            )
            overlay_cortices = self._participant_cortices(
                pid, date, df=kwargs["data_df"],
            )
            if len(overlay_cortices) > 1:
                if norm_type in self._GRAPH_TYPE_NEEDS_CORTEX_OVERLAY:
                    kwargs["group_by_cortex"] = True
                elif norm_type in self._GRAPH_TYPE_IS_GROUPED:
                    kwargs["highlight_cortex_values"] = overlay_cortices
                # The profile builders detect the split themselves; see
                # _CORTEX_OVERLAY_AUTODETECT_TYPES.

        # The individual pulses behind a profile's values, when the user asked
        # for them and the recording's Excel export is on hand. Anything short
        # of that draws the profile from the .MEM values alone, and
        # _last_pulse_overlay records why.
        self._last_pulse_overlay = None
        pulse_measure = self._pulse_measure_key(measure)
        if (
            self._plot_pulse_variability
            and norm_type in self._PROFILE_GRAPH_TYPES
            and pulse_measure
        ):
            readings = self._pulse_readings_for_visit(
                pid, date, kwargs["data_df"], pulse_measure,
            )
            if readings:
                kwargs["pulse_readings"] = readings

        result = (
            plot_mem_graph(graph_type=graph_type, measure=measure, **kwargs)
            if measure is not None
            else plot_mem_graph(graph_type=graph_type, **kwargs)
        )
        # Enlarge the axis text on real plots. The "visit_table" graph is a
        # matplotlib table (no axes), so it keeps its hand-tuned layout.
        if norm_type != "visit_table":
            enlarge_result_figures(result)
        return result

    def set_selected_graphs(self, keys: list[str]):
        """Store the graph keys the user checked for report generation."""
        self._selected_graph_keys = keys

    def get_selected_graphs(self) -> list[str]:
        return getattr(self, "_selected_graph_keys", [])

    def set_report_figures(self, figures: list):
        """Store matplotlib Figure objects for PDF export."""
        self._report_figures = figures

    def get_report_figures(self) -> list:
        return getattr(self, "_report_figures", [])

    # ── Data import mode ──────────────────────────────────

    # Wording matches the radio buttons on the Data Import page.
    _DATA_MODE_LABELS = {
        DATA_MODE_ARCHIVE_AS_IS:
            "Create reports based on previous data frame (archive .csv)",
        DATA_MODE_ARCHIVE_PLUS_NEW:
            "Update existing data frame with new visits (MEM + CSP)",
        DATA_MODE_FULL_PARSE:
            "Parse .MEM files and create new data frame",
        DATA_MODE_TODAY_ONLY:
            "Add today's visits to the previous data frame (archive .csv)",
    }

    def get_data_mode_default(self) -> str:
        """Return the saved Data Import mode slug, or "" when none is saved."""
        mode = load_defaults().get(KEY_DATA_MODE, "")
        return mode if mode in DATA_MODES else ""

    def save_data_mode_default(self, mode: str) -> None:
        """Persist the Data Import mode Quick Start should use."""
        if mode not in DATA_MODES:
            raise ValueError(f"Unknown data import mode: {mode!r}")
        save_defaults(**{KEY_DATA_MODE: mode})

    def get_data_mode_label(self) -> str:
        """Describe the saved Data Import mode for the read-only settings page."""
        mode = self.get_data_mode_default()
        if not mode:
            return "(not set — loads the archive .csv, re-parsed if out of date)"
        return self._DATA_MODE_LABELS[mode]

    # ── Optional Quick Start steps ────────────────────────

    # Only these five are optional. Everything else builds the report, so there
    # is nothing sensible to skip.
    STEP_LABELS = {
        STEP_EXPORT_CSV: "Export: data frame CSV",
        STEP_EXPORT_PDF: "Export: PDF report",
        STEP_EMAIL: "Email the report",
        STEP_REDCAP: "REDCap export",
        STEP_SYNC: "Backup & sync",
    }

    def get_skipped_steps(self) -> set[str]:
        """Optional Quick Start steps the user has turned off."""
        saved = load_defaults().get(KEY_SKIPPED_STEPS, [])
        if not isinstance(saved, list):
            return set()
        return {str(s) for s in saved if s in QUICK_START_STEPS}

    def is_step_skipped(self, step: str) -> bool:
        """True if *step* is turned off for automated runs."""
        return step in self.get_skipped_steps()

    def set_step_skipped(self, step: str, skipped: bool) -> None:
        """Turn one optional Quick Start step off or back on."""
        if step not in QUICK_START_STEPS:
            raise ValueError(f"Not an optional step: {step!r}")
        steps = self.get_skipped_steps()
        if skipped:
            steps.add(step)
        else:
            steps.discard(step)
        # save_defaults drops falsy values, so an empty set clears the key.
        save_defaults(**{KEY_SKIPPED_STEPS: sorted(steps)})

    def skipped_step_labels(self) -> list[str]:
        """Human names of the turned-off steps, in a stable order."""
        skipped = self.get_skipped_steps()
        return [
            label for step, label in self.STEP_LABELS.items()
            if step in skipped
        ]

    # ── Saved graph selection ─────────────────────────────

    def get_selected_graphs_default(self) -> list[str]:
        """Graph keys saved for Quick Start, in registry order ([] when unset).

        Filtered against the registry, so a key saved by an older version that
        no longer exists drops out instead of failing a lookup later.
        """
        from gui.visualization_panel import GRAPH_REGISTRY

        saved = load_defaults().get(KEY_SELECTED_GRAPHS, [])
        if not isinstance(saved, list):
            return []
        wanted = {str(k) for k in saved}
        return [e.key for e in GRAPH_REGISTRY if e.key in wanted]

    def save_selected_graphs_default(self, keys: list[str]) -> None:
        """Persist the graphs Quick Start should put in the report."""
        save_defaults(**{KEY_SELECTED_GRAPHS: [str(k) for k in keys]})

    # ── Individual pulses from the Qtrac Excel exports ─────

    def set_pulse_variability(self, enabled: bool) -> None:
        """Whether the profile graphs draw the individual pulses behind each value."""
        self._plot_pulse_variability = bool(enabled)

    def get_pulse_variability(self) -> bool:
        return self._plot_pulse_variability

    def get_pulse_variability_default(self) -> bool:
        """The saved choice, used by Quick Start and to pre-tick the page (off when unset)."""
        return bool(load_defaults().get(KEY_PLOT_PULSES, False))

    def save_pulse_variability_default(self, enabled: bool) -> None:
        """Persist the choice. ``save_defaults`` drops a false value, which reads back as off."""
        save_defaults(**{KEY_PLOT_PULSES: bool(enabled)})

    def has_xlsx_folders(self) -> bool:
        return bool(self._xlsx_paths)

    @staticmethod
    def _pulse_measure_key(measure) -> str | None:
        """The measure as a pulse-readings key, or None for measures without pulses."""
        if measure is None:
            return None
        key = str(measure).strip().lower().replace("-", "_").replace(" ", "_")
        return key if key in PULSE_MEASURES else None

    def _get_xlsx_index(self) -> dict:
        """Memoized ``{token: workbook}`` over the Excel folder(s).

        Same idea as :meth:`_get_mem_file_index`: rebuilt only when the paths
        or the recursion flag change, so browsing graphs never re-scans a share.
        """
        key = (tuple(self._xlsx_paths), bool(self._xlsx_recursive))
        if self._xlsx_index is None or self._xlsx_index_key != key:
            self._xlsx_index = (
                index_workbooks(self._xlsx_paths, recursive=self._xlsx_recursive)
                if self._xlsx_paths else {}
            )
            self._xlsx_index_key = key
        return self._xlsx_index

    def _readings_for_workbook(self, path: Path) -> dict:
        """Parsed readings for one workbook, cached on its path and mtime."""
        try:
            stamp = Path(path).stat().st_mtime
        except OSError:
            stamp = 0.0
        cache_key = (str(path), stamp)
        cached = self._xlsx_readings_cache.get(cache_key)
        if cached is None:
            cached = extract_pulse_readings(path)
            self._xlsx_readings_cache[cache_key] = cached
        return cached

    def pulse_overlay_note(self) -> str:
        """Why the page should expect no dots, or "" when the folders are usable."""
        if not self._xlsx_paths:
            return (
                "No Qtrac Excel export folder is set on the Import Settings page, "
                "so the profile graphs are drawn from the .MEM values alone."
            )
        if not self._get_xlsx_index():
            return (
                "No per-stimulus Excel exports were found in the selected folder(s); "
                "the profile graphs are drawn from the .MEM values alone."
            )
        return ""

    def get_last_pulse_overlay(self) -> dict | None:
        """Outcome of the last profile graph's overlay request, or None if none was made."""
        return self._last_pulse_overlay

    def _pulse_readings_for_visit(self, pid, date, df, measure_key: str) -> dict:
        """Readings, keyed by token, for the visit's recordings whose export holds *measure_key*.

        Returns ``{}`` when nothing usable exists — no folder, no exports, no
        export for these recordings, or one without that measure's pulses — so
        the profile falls back to the .MEM values. The outcome is recorded in
        ``_last_pulse_overlay`` either way.
        """
        outcome: dict = {"measure": measure_key, "drawn": False, "reason": ""}
        self._last_pulse_overlay = outcome
        if not self._xlsx_paths:
            outcome["reason"] = "no Excel export folder selected"
            return {}
        index = self._get_xlsx_index()
        if not index:
            outcome["reason"] = "no per-stimulus Excel exports found"
            return {}
        if df is None or "source_file" not in df.columns:
            outcome["reason"] = "no source files recorded for this visit"
            return {}
        rows = df[
            (pd.to_numeric(df["ID"], errors="coerce") == pid)
            & (df["Date"] == date.strftime(self._DATE_FMT))
        ]
        found: dict[str, dict] = {}
        for cell in rows["source_file"].tolist():
            for token in sorted(tokens_in(cell)):
                if token in index and token not in found:
                    found[token] = self._readings_for_workbook(index[token])
        if not found:
            outcome["reason"] = "no Excel export matches this recording"
            return {}
        usable = {
            token: readings for token, readings in found.items()
            if (readings.get("measures") or {}).get(measure_key)
        }
        if not usable:
            outcome["reason"] = "the matching Excel export holds no pulses for this measure"
            return {}
        outcome["drawn"] = True
        outcome["workbooks"] = [r["path"] for r in usable.values()]
        outcome["warnings"] = [w for r in usable.values() for w in r.get("warnings", [])]
        return usable

    # ── New-visit reports (the hand-off to SRI) ────────────
    #
    # "Prepare reports for new visits" on the Welcome page. The data comes
    # from the saved archive CSV plus any newer recordings (a full parse when
    # no archive is found); the patient visits nobody has reported yet get
    # one PDF each in the hand-off reports folder, and the lab's list records
    # them. SRI's list says what was sent. See handoff/ for the files.

    # Graph types that only say something across two or more visits. The
    # one-visit menu starts without them.
    _LONGITUDINAL_GRAPH_TYPES = frozenset({
        "over_time", "trajectory", "visit_profiles", "rmt_over_time",
    })

    def default_handoff_graphs(self, menu: str) -> list[str]:
        """The graphs a menu holds before the user saves one, in registry order.

        Quick Start's saved selection when there is one, else every graph.
        The one-visit menu then leaves out the longitudinal graphs, which
        have no second visit to draw.
        """
        from gui.visualization_panel import GRAPH_REGISTRY

        base = set(self.get_selected_graphs_default()) or {e.key for e in GRAPH_REGISTRY}
        keys = [e.key for e in GRAPH_REGISTRY if e.key in base]
        if menu == MENU_ONE_VISIT:
            single = [
                e.key for e in GRAPH_REGISTRY
                if e.graph_type not in self._LONGITUDINAL_GRAPH_TYPES
            ]
            keys = [k for k in keys if k in single] or single
        return keys

    def get_handoff_settings(self) -> dict:
        """The saved hand-off folders and the two graph menus.

        ``graphs_saved`` says, per menu, whether the keys are the user's own
        choice or the defaults above.
        """
        from gui.visualization_panel import GRAPH_REGISTRY

        saved = load_defaults()
        settings = {
            "list_export_dir": str(saved.get(KEY_HANDOFF_LIST_EXPORT_DIR, "") or ""),
            "list_import_dir": str(saved.get(KEY_HANDOFF_LIST_IMPORT_DIR, "") or ""),
            "reports_dir": str(saved.get(KEY_HANDOFF_REPORTS_DIR, "") or ""),
            "graphs_saved": {},
        }
        for menu, key in (
            (MENU_ONE_VISIT, KEY_HANDOFF_GRAPHS_ONE_VISIT),
            (MENU_MULTI_VISIT, KEY_HANDOFF_GRAPHS_MULTI_VISIT),
        ):
            stored = saved.get(key, [])
            wanted = {str(k) for k in stored} if isinstance(stored, list) else set()
            keys = [e.key for e in GRAPH_REGISTRY if e.key in wanted]
            settings[menu] = keys or self.default_handoff_graphs(menu)
            settings["graphs_saved"][menu] = bool(keys)
        return settings

    def save_handoff_settings(
        self,
        list_export_dir: str,
        list_import_dir: str,
        reports_dir: str,
        graphs_one_visit: list[str],
        graphs_multi_visit: list[str],
    ) -> list[str]:
        """Validate then persist; returns the problems (nothing saved if any).

        An empty graph menu is refused rather than saved: ``save_defaults``
        drops an empty list, which would quietly bring the defaults back.
        """
        folders = {
            "Folder this app writes its list to": list_export_dir.strip(),
            "Folder this app reads SRI's list from": list_import_dir.strip(),
            "Folder new-visit reports are exported to": reports_dir.strip(),
        }
        problems = [
            f"{label} does not exist: {path}"
            for label, path in folders.items() if path and not Path(path).is_dir()
        ]
        if not graphs_one_visit:
            problems.append("Tick at least one graph for patients with one visit.")
        if not graphs_multi_visit:
            problems.append("Tick at least one graph for patients with two or more visits.")
        if problems:
            return problems
        save_defaults(**{
            KEY_HANDOFF_LIST_EXPORT_DIR: list_export_dir.strip(),
            KEY_HANDOFF_LIST_IMPORT_DIR: list_import_dir.strip(),
            KEY_HANDOFF_REPORTS_DIR: reports_dir.strip(),
            KEY_HANDOFF_GRAPHS_ONE_VISIT: [str(k) for k in graphs_one_visit],
            KEY_HANDOFF_GRAPHS_MULTI_VISIT: [str(k) for k in graphs_multi_visit],
        })
        return []

    def handoff_problems(self, require_setup: bool = True) -> list[str]:
        """What stops a hand-off run (or, without *require_setup*, the set-up)."""
        settings = self.get_handoff_settings()
        problems = []
        for key, label in (
            ("list_export_dir", "the folder this app writes its list to"),
            ("list_import_dir", "the folder this app reads SRI's list from"),
            ("reports_dir", "the folder new-visit reports are exported to"),
        ):
            path = settings[key]
            if not path:
                problems.append(f"Choose {label}.")
            elif not Path(path).is_dir():
                problems.append(f"Not found - {label}: {path}")
        if not (load_defaults().get(KEY_MEM_DIR) or self._mem_paths):
            problems.append(
                "Save the MEM folder on the Import Settings page (Custom Workflow) first."
            )
        if require_setup and not problems and not LabList(settings["list_export_dir"]).is_set_up():
            problems.append(
                "The hand-off list is not set up yet. Set it up once in Settings > "
                "New-visit reports; every visit already in the data then counts as sent."
            )
        return problems

    def handoff_overview(self) -> dict:
        """The list as both sides wrote it, for the Settings tab.

        Never raises: a folder that is not set or not found is reported in
        ``error`` instead, since the tab must open either way.
        """
        settings = self.get_handoff_settings()
        overview = {"error": "", "set_up": False, "setup": None, "counts": {}, "rows": [],
                    "lab_files": [], "sri_files": [], "bad_lines": 0}
        if not settings["list_export_dir"]:
            overview["error"] = "Choose the folders below, then save."
            return overview
        try:
            state = read_handoff_state(settings["list_export_dir"], settings["list_import_dir"])
        except Exception as exc:
            overview["error"] = str(exc)
            return overview
        overview.update(
            set_up=state.is_set_up, setup=state.setup, counts=state.counts(),
            lab_files=[str(p) for p in state.lab_files],
            sri_files=[str(p) for p in state.sri_files], bad_lines=state.bad_lines,
        )
        for entry in state.tracked():
            sent = entry.sent
            overview["rows"].append({
                "visit": entry.key.label(),
                "status": HANDOFF_STATUS_LABELS[entry.status],
                "file": entry.exported.file,
                "exported": entry.exported.at[:16].replace("T", " "),
                "sent": f"{sent.at[:10]} by {sent.user}" if sent is not None else "",
            })
        return overview

    def _load_handoff_dataframe(self, status) -> tuple[pd.DataFrame, str]:
        """The saved archive CSV plus newer recordings, or a full parse.

        The archive is the saved one when it exists, else the newest in the
        default archive folder; with neither, every MEM file is parsed. The
        import folders are the saved Quick Start ones. Returns the frame and
        the archive used (``""`` for a full parse).
        """
        saved = load_defaults()
        csv_path = str(saved.get(KEY_CSV_FILE, "") or "")
        if not (csv_path and Path(csv_path).is_file()):
            latest = find_latest_csv(self._CSV_ARCHIVE_DIR)
            csv_path = str(latest) if latest is not None else ""
        self.set_paths(
            mem_path=saved.get(KEY_MEM_DIR, "") or list(self._mem_paths),
            csp_path=saved.get(KEY_CSP_DIR, ""),
            cmap_path=saved.get(KEY_CMAP_DIR, ""),
            xlsx_path=saved.get(KEY_XLSX_DIR, ""),
            csv_path=csv_path,
            mem_recursive=bool(saved.get(KEY_MEM_RECURSIVE, False)),
            csp_recursive=bool(saved.get(KEY_CSP_RECURSIVE, False)),
            cmap_recursive=bool(saved.get(KEY_CMAP_RECURSIVE, False)),
            xlsx_recursive=bool(saved.get(KEY_XLSX_RECURSIVE, False)),
        )
        if not self._mem_paths:
            raise ValueError("No MEM folder is saved; set it on the Import Settings page.")
        errors = self.validate_paths()
        if errors:
            raise ValueError("Import Settings: " + "; ".join(errors))
        status(
            "Loading the archive and parsing new recordings..." if csv_path
            else "No archive CSV found - parsing every MEM file..."
        )
        df = self.parse_and_build()
        if df is None or df.empty:
            raise ValueError("The data frame is empty.")
        return df, csv_path

    def setup_handoff_list(self, status_callback=None) -> dict:
        """Record every visit now in the data as already reported. Once only.

        Every visit, not only the patients': a control re-typed later must not
        surface as a visit nobody reported. Raises ``ListAlreadySetUp`` if the
        list in the export folder was set up before.
        """
        def _status(msg: str):
            if status_callback:
                status_callback(msg)

        problems = self.handoff_problems(require_setup=False)
        if problems:
            raise ValueError(" ".join(problems))
        lab = LabList(self.get_handoff_settings()["list_export_dir"])
        if lab.is_set_up():
            raise ListAlreadySetUp(f"The list in {lab.folder} is already set up.")
        df, csv_path = self._load_handoff_dataframe(_status)
        _status("Recording every visit as already reported...")
        visits = data_visits(df)
        count = lab.set_up([v.key for v in visits])
        latest = max(visits, key=lambda v: v.visit_date) if visits else None
        return {
            "visits": count,
            "patients": sum(1 for v in visits if v.is_patient),
            "latest": latest.visit_date.strftime(self._DATE_FMT) if latest else "",
            "csv_file": csv_path,
            "list_file": str(lab.path),
        }

    def _seed_visit_selection(self, pid: int, visit_date: datetime) -> None:
        """Select every recording target of the visit, as the Participant page does.

        An archive that predates recording targets falls back to the cortex
        options instead.
        """
        targets = self.get_target_options(pid, visit_date)
        if targets:
            self.set_selected_targets(targets)
            self.set_selected_cortex(None)
            return
        self.set_selected_targets([])
        cortices = self.get_cortex_options(pid, visit_date)
        if len(cortices) > 1:
            self.set_selected_cortex(cortices)
        else:
            self.set_selected_cortex(cortices[0] if cortices else None)

    def _export_handoff_report(self, visit, menu_keys: list[str], reports_dir: str,
                               status, prefix: str) -> dict:
        """Draw *visit*'s report and write it over ``<reports_dir>/<report name>``.

        Written to a hidden ``.partial`` file first and then moved into place,
        so the synced folder never shows SRI half a PDF. The name is the
        visit's own, never uniquified: the dispatch app keys on it.
        """
        import matplotlib.pyplot as plt
        from gui.visualization_panel import GRAPH_REGISTRY
        from reports.pdf_renderer import render_figures_to_pdf

        self.set_selected_participant(visit.participant_id, visit.visit_date)
        self.set_report_figures([])
        self._seed_visit_selection(visit.participant_id, visit.visit_date)
        available = [
            e.key for e in GRAPH_REGISTRY if self.has_data_for_graph(e.graph_type, e.measure)
        ]
        keys, missing, fell_back = choose_graphs(menu_keys, available)
        items, drawn, no_pulses = self._build_report_items(keys, status, prefix)
        final = Path(reports_dir) / visit.report_name
        partial = final.with_name(f".{final.name}.partial")
        try:
            if not items:
                raise ValueError("Could not generate any figures.")
            status(f"{prefix}Writing the PDF...")
            render_figures_to_pdf(items, partial)
            os.replace(partial, final)
        finally:
            if partial.exists():
                partial.unlink()
            for item in items:
                plt.close(item.figure)
        labels = {e.key: e.label for e in GRAPH_REGISTRY}
        return {
            "path": str(final),
            "graphs": [labels[k] for k in keys],
            "missing": [labels[k] for k in missing],
            "fell_back": fell_back,
            "figures": sum(1 for item in items if item.section_key != "summary"),
            "pulse_overlay_missing": no_pulses,
        }

    def prepare_new_visit_reports(self, status_callback=None) -> dict:
        """Export a report for every patient visit not yet sent. The Welcome button.

        Visits SRI marked sent or closed, and those in the data at set-up, are
        done. A report exported earlier and still waiting is left alone unless
        the visit's data changed, in which case it is rebuilt over the same
        file. A visit that fails is named and stays new for the next run.
        """
        def _status(msg: str):
            if status_callback:
                status_callback(msg)

        problems = self.handoff_problems(require_setup=True)
        if problems:
            raise ValueError(" ".join(problems))
        settings = self.get_handoff_settings()
        lab = LabList(settings["list_export_dir"])
        df, csv_path = self._load_handoff_dataframe(_status)
        _status("Reading the hand-off list...")
        state = read_handoff_state(settings["list_export_dir"], settings["list_import_dir"])
        visits = data_visits(df)
        plan = plan_run(visits, state)

        regenerated = {v.key for v in plan.regenerate}
        summary: dict = {
            "csv_file": csv_path,
            "reports_dir": settings["reports_dir"],
            "list_file": str(lab.path),
            "visits_in_data": len(visits),
            "to_export": len(plan.export),
            "exported": [],
            "failed": [],
            "waiting": [v.key.label() for v in plan.waiting],
            "done": len(plan.done),
            "newly_skipped": [(v.key.label(), reason) for v, reason in plan.newly_skipped],
            "still_skipped": len(plan.still_skipped),
            "bad_lines": state.bad_lines,
        }
        if plan.newly_skipped:
            lab.record_skipped([(v.key, reason) for v, reason in plan.newly_skipped])

        self.set_pulse_variability(self.get_pulse_variability_default())
        summary["pulse_variability"] = self.get_pulse_variability()
        total = len(plan.export)
        for index, visit in enumerate(plan.export, 1):
            prefix = f"Report {index}/{total} - {visit.key.label()}: "
            try:
                result = self._export_handoff_report(
                    visit, settings[visit.menu], settings["reports_dir"], _status, prefix,
                )
                lab.record_export(
                    visit.key, visit.report_name, visit.fingerprint,
                    menu=visit.menu, graphs=result["figures"],
                )
            except Exception as exc:
                summary["failed"].append({
                    "visit": visit.key.label(), "error": f"{type(exc).__name__}: {exc}",
                })
                continue
            summary["exported"].append({
                "visit": visit.key.label(),
                "file": visit.report_name,
                "menu": MENU_LABELS[visit.menu],
                "regenerated": visit.key in regenerated,
                **result,
            })
        return summary

    # ── Quick Start ─────────────────────────────────────────

    def set_quick_start_message(self, msg: str) -> None:
        self._quick_start_message = msg

    def consume_quick_start_message(self) -> str:
        """Return the redirect message and clear it."""
        msg = self._quick_start_message
        self._quick_start_message = ""
        return msg

    def check_quick_start_readiness(self) -> str | None:
        """Check saved defaults for Quick Start.

        Returns the page name to redirect to if a required default is
        missing, or ``None`` if everything is ready.  Sets the redirect
        message before returning.
        """
        saved = load_defaults()

        if not saved.get(KEY_MEM_DIR, ""):
            self._quick_start_message = (
                "No default MEM directory saved. "
                "Please set your paths and save them as default."
            )
            return "file_panel"

        # A saved full parse builds the frame from the MEM folders alone, so it
        # needs no archive; both archive modes (and the unset default) do.
        csv_file = saved.get(KEY_CSV_FILE, "")
        if not csv_file and saved.get(KEY_DATA_MODE, "") != DATA_MODE_FULL_PARSE:
            self._quick_start_message = (
                "No default CSV file saved. "
                "Quick Start requires a saved CSV path."
            )
            return "file_panel"

        if csv_file and not Path(csv_file).is_file():
            self._quick_start_message = (
                f"Saved CSV file not found:\n{csv_file}"
            )
            return "file_panel"

        # A step the user turned off needs no paths — that is what turning it
        # off means, so demanding them here would make it unreachable.
        skipped = self.get_skipped_steps()
        export_off = {STEP_EXPORT_CSV, STEP_EXPORT_PDF} <= skipped
        export_csv = saved.get(KEY_EXPORT_CSV, "")
        export_pdf = saved.get(KEY_EXPORT_PDF, "")
        if not export_csv and not export_pdf and not export_off:
            self._quick_start_message = (
                "No default export paths saved. "
                "Please set export paths and save them as default."
            )
            return "export"

        rc_data = saved.get(KEY_REDCAP_DATA_DIR, "")
        rc_dict = saved.get(KEY_REDCAP_DICT_DIR, "")
        rc_tpl = saved.get(KEY_REDCAP_TEMPLATE_DIR, "")
        rc_out = saved.get(KEY_REDCAP_EXPORT_DIR, "")
        if STEP_REDCAP in skipped:
            return None
        if not (rc_data and rc_dict and rc_tpl and rc_out):
            self._quick_start_message = (
                "No default REDCap directories saved. "
                "Please set REDCap paths and save them as default."
            )
            return "redcap"

        return None

    # ── Backup & Sync ─────────────────────────────────────

    def get_sync_defaults(self) -> list[dict]:
        """Return saved sync pairs (list of {source, destination} dicts)."""
        saved = load_defaults()
        pairs = saved.get(KEY_SYNC_PAIRS, [])
        if not isinstance(pairs, list):
            return []
        return pairs

    def save_sync_defaults(self, pairs: list[dict]) -> None:
        """Persist sync pairs to user settings."""
        save_defaults(**{KEY_SYNC_PAIRS: pairs})

    def get_sync_log_path(self) -> str:
        """Return the default log file path inside back_up_sync/."""
        from pathlib import Path
        return str(
            Path(__file__).resolve().parent.parent / "back_up_sync" / "sync_log.txt"
        )

    # ── Settings > Folders ────────────────────────────────

    # The Folders tab edits the same saved defaults the workflow pages save, so the fields the pages read
    # from this controller's memory (import folders, archive CSV, export folders) are updated here too;
    # the rest (REDCap, hand-off, backup pairs) the pages re-read from the saved file whenever they show.

    def folder_fields(self):
        """Every saved folder, as ``core.folder_settings.FolderField`` rows (see ``fields_by_step``)."""
        from core import folder_settings
        return folder_settings.FIELDS

    def folder_steps(self):
        from core import folder_settings
        return folder_settings.fields_by_step()

    def folder_values(self) -> dict:
        """``{slug: (saved value, scan-subfolders flag)}`` for every folder, read from the saved file."""
        from core import folder_settings
        saved = load_defaults()
        return {
            f.slug: (folder_settings.read_value(f, saved), folder_settings.read_recursive(f, saved))
            for f in folder_settings.FIELDS
        }

    def folder_check(self, slug: str, item):
        """The status of one row of a folder field. May be slow (network drive): call off the Tk thread."""
        from core import folder_settings
        return folder_settings.check_item(folder_settings.field(slug), item)

    def folder_problems(self, slug: str, value) -> list[str]:
        """Why *value* cannot be saved for this folder (empty = it can). Off the Tk thread, like the check."""
        from core import folder_settings
        return folder_settings.problems(folder_settings.field(slug), value)

    def folder_save(self, slug: str, value, recursive: bool = False) -> None:
        """Save one folder field (an empty value clears it) and bring this session's copy in line.

        Does not check the value; call ``folder_problems`` first. Keeps the optional Quick Start step that
        uses the folder as the workflow pages would (see ``_follow_folder_with_step``).
        """
        from core import folder_settings
        f = folder_settings.field(slug)
        value = folder_settings.normalise(f, value)
        folder_settings.save_value(f, value, recursive)
        self._sync_folder_memory(f, value, bool(recursive) and bool(value))
        self._follow_folder_with_step(f, bool(value))

    def folder_clear(self, slug: str) -> None:
        """Forget one saved folder."""
        from core import folder_settings
        f = folder_settings.field(slug)
        folder_settings.clear_value(f)
        self._sync_folder_memory(f, [] if f.kind in ("dirs", "pairs") else "", False)
        self._follow_folder_with_step(f, False)

    # The REDCap step runs only with all four of these (the .xlsx change report is optional).
    _REDCAP_REQUIRED_SLUGS = ("redcap_data", "redcap_dict", "redcap_template", "redcap_export")

    def _follow_folder_with_step(self, f, has_value: bool) -> None:
        """Set the Quick Start step of folder *f* the way its workflow page does when it saves the default.

        * REDCap: on only when all four required folders are saved; one cleared turns it off
          (``RedcapPanel._turning_step_off``). Saving one folder while another is empty leaves the step as it
          was, since a first fill-in must not switch a not-yet-set-up step off.
        * Export CSV / PDF: each follows its own folder; a saved folder turns it on, an emptied one off
          (``ExportPanel._wants_export`` with nothing ticked).
        * Backup & Sync: on with a saved pair, off with none (``SyncPanel._handle_next``).
        """
        from core import folder_settings
        step = f.quick_start_step
        if not step:
            return
        if step == STEP_REDCAP:
            saved = load_defaults()
            complete = all(
                folder_settings.read_value(folder_settings.field(slug), saved)
                for slug in self._REDCAP_REQUIRED_SLUGS
            )
            if not has_value:
                skipped = True
            elif complete:
                skipped = False
            else:
                return
        else:
            skipped = not has_value
        if self.is_step_skipped(step) != skipped:
            self.set_step_skipped(step, skipped)

    def folder_not_set_text(self, slug: str) -> str:
        """What the Folders tab says for a folder with nothing saved when the app falls back to something.

        Only the archive CSV does (the newest in the default archive folder, as at start-up); ``""`` for the
        rest. Reads the disk: call off the Tk thread.
        """
        if slug != "csv":
            return ""
        latest = find_latest_csv(self._CSV_ARCHIVE_DIR)
        if latest is None:
            return ""
        return f"Not set (using newest in {self._CSV_ARCHIVE_DIR}: {latest.name})"

    def _sync_folder_memory(self, f, value, recursive: bool) -> None:
        if f.slug == "mem":
            self._mem_paths, self._mem_recursive = _as_path_list(value), recursive
        elif f.slug == "csp":
            self._csp_paths, self._csp_recursive = _as_path_list(value), recursive
        elif f.slug == "cmap":
            self._cmap_paths, self._cmap_recursive = _as_path_list(value), recursive
        elif f.slug == "xlsx":
            self._xlsx_paths, self._xlsx_recursive = _as_path_list(value), recursive
            self._xlsx_index = None
            self._xlsx_index_key = None
        elif f.slug == "csv":
            # Cleared = the same fallback the app starts with, not "no archive".
            self._csv_path = self._archive_csv_default(value)
        elif f.slug == "export_csv":
            self._default_export_csv = value
        elif f.slug == "export_pdf":
            self._default_export_pdf = value

    # ── REDCap Export ─────────────────────────────────────

    def get_redcap_defaults(self) -> dict[str, str]:
        """Return saved REDCap directory paths."""
        saved = load_defaults()
        return {
            "data_dir": saved.get(KEY_REDCAP_DATA_DIR, ""),
            "dict_dir": saved.get(KEY_REDCAP_DICT_DIR, ""),
            "template_dir": saved.get(KEY_REDCAP_TEMPLATE_DIR, ""),
            "export_dir": saved.get(KEY_REDCAP_EXPORT_DIR, ""),
            "xlsx_dir": saved.get(KEY_REDCAP_XLSX_DIR, ""),
        }

    def save_redcap_defaults(self, **kwargs: str) -> None:
        """Persist REDCap directory paths to user settings."""
        key_map = {
            "data_dir": KEY_REDCAP_DATA_DIR,
            "dict_dir": KEY_REDCAP_DICT_DIR,
            "template_dir": KEY_REDCAP_TEMPLATE_DIR,
            "export_dir": KEY_REDCAP_EXPORT_DIR,
            "xlsx_dir": KEY_REDCAP_XLSX_DIR,
        }
        to_save = {
            key_map[k]: v for k, v in kwargs.items() if k in key_map
        }
        if to_save:
            save_defaults(**to_save)

    @staticmethod
    def redcap_data_available(data_dir: str) -> bool:
        """Whether *data_dir* holds a date-stamped REDCap data export.

        The REDCap page greys its 'overwrite' switch out until it does: there
        is nothing to overwrite without a REDCap data frame to compare to.
        """
        from reports.redcap_exporter import find_latest_dated_file

        if not data_dir or not data_dir.strip():
            return False
        try:
            find_latest_dated_file(data_dir.strip(), "SNBR_DATA_")
        except (FileNotFoundError, OSError):
            return False
        return True

    def run_redcap_export(
        self,
        data_dir: str,
        dict_dir: str,
        template_dir: str,
        export_dir: str,
        *,
        include_new_ids: bool = False,
        overwrite: bool = False,
        xlsx_report_dir: str | None = None,
    ) -> dict:
        """Generate a REDCap import CSV from the current DataFrame.

        ``overwrite`` corrects values REDCap already holds; off (the default,
        Quick Start included) fills only what is blank. ``include_new_ids``
        adds rows for participants REDCap has never seen.

        Finds the latest date-stamped file in each directory, runs the
        comparison, and writes the import CSV.

        Returns a summary dict with keys: matched, rows_changed,
        cells_changed, cells_filled, per_column, per_participant,
        quality_checks, output_path.
        """
        from reports.redcap_exporter import (
            find_latest_dated_file,
            generate_redcap_import,
        )

        df = self.get_dataframe()
        if df is None or df.empty:
            raise ValueError("No DataFrame loaded. Parse or load data first.")

        redcap_data = find_latest_dated_file(data_dir, "SNBR_DATA_")
        redcap_dict = find_latest_dated_file(dict_dir, "SNBR_DataDictionary_")
        redcap_template = find_latest_dated_file(
            template_dir, "SNBR_ImportTemplate_"
        )

        import_df, output_path, summary = generate_redcap_import(
            py_dataframe=df,
            redcap_data_csv=redcap_data,
            redcap_dict_csv=redcap_dict,
            redcap_template_csv=redcap_template,
            output_dir=export_dir,
            include_new_ids=include_new_ids,
            overwrite=overwrite,
            xlsx_report_dir=xlsx_report_dir or None,
            # Cycle counts: SICI from the source .MEM files, SICF from the
            # Qtrac Excel exports. No folder -> that pair is left blank.
            mem_files=self._get_mem_file_index() if self._mem_paths else None,
            xlsx_index=self._get_xlsx_index() if self._xlsx_paths else None,
        )

        summary["output_path"] = str(output_path)
        summary["redcap_data_file"] = redcap_data.name
        summary["redcap_dict_file"] = redcap_dict.name
        summary["redcap_template_file"] = redcap_template.name
        return summary

    # ── Email Report ──────────────────────────────────────

    def set_last_exported_pdf(self, path: str) -> None:
        """Record the path of the most recently written PDF report.

        The Email Report panel reads this to pre-fill the attachment field.
        """
        self._last_exported_pdf = path or ""

    def get_last_exported_pdf(self) -> str:
        return self._last_exported_pdf

    # ── TMS results (tms_send) ────────────────────────────
    # Thin wrappers so the panels reach the backend only through this class. ``tms_send`` is imported
    # lazily (its exporter pulls in the analysis modules) and every call is made from a worker thread by
    # the panels except the cheap ``tms_settings`` / last-result accessors.

    def tms_settings(self):
        """The saved TMS Results settings with defaults applied (``tms_send.model.TmsSettings``)."""
        from tms_send import settings as tms_settings
        return tms_settings.load()

    def tms_set_send_enabled(self, enabled: bool) -> None:
        """Remember the Export page tick as the default."""
        from tms_send import settings as tms_settings
        tms_settings.save_enabled(bool(enabled))

    def tms_plan_for_export(self, settings):
        """The "Will send: ..." plan for the Export page (reloads a CSV: call off the Tk thread)."""
        from tms_send import sender
        return sender.plan_for_export_page(settings, self.get_archive_dataframe())

    def tms_export_all_send(self, settings, progress=None):
        """Export All's send step, from the in-memory export frame. Returns a ``SendResult`` (refusals
        come back as a red one, never an exception), or None when there is no data frame to send."""
        from tms_send import sender
        df = self.get_archive_dataframe()
        if df is None and settings.configured:
            return None
        return sender.export_all_send(df, settings, progress)

    def tms_send_now(self, settings, progress=None):
        from tms_send import sender
        return sender.send_now(settings, progress)

    def tms_resend_visit(self, settings, participant_id: str, day, progress=None):
        from tms_send import sender
        return sender.resend_visit(settings, participant_id, day, progress)

    def tms_delivery_status(self, settings):
        from tms_send import status
        return status.delivery_status(settings)

    def tms_attention_line(self, settings):
        """The Welcome page's one status line, or None when nothing needs attention."""
        from tms_send import status
        return status.attention_line(settings)

    def tms_run_checks(self, settings):
        """"Check setup" items (can be slow: call off the Tk thread)."""
        from tms_send import checks
        return checks.run_checks(settings)

    def tms_validate_folders(self, archive_dir, outbox_dir, receipts_dir):
        from tms_send import settings as tms_settings
        return tms_settings.validate_folders(archive_dir, outbox_dir, receipts_dir)

    def tms_save_folders(self, archive_dir, outbox_dir, receipts_dir, start_date=None,
                         create_missing: bool = False):
        """Validate, then save (nothing is saved when any item fails); returns the check items."""
        from tms_send import settings as tms_settings
        return tms_settings.save_folders(archive_dir, outbox_dir, receipts_dir, start_date=start_date,
                                         create_missing=create_missing)

    def tms_log_folder(self) -> Path:
        from tms_send import sender
        return sender.log_path().parent

    def tms_support_report(self, settings, check_items=None) -> str:
        """The text of "Copy support report" (see gui.tms_support)."""
        import tms_send
        from tms_send import sender, status
        from tms_send._v2 import app_commit
        from gui import tms_support

        try:
            status_text = tms_support.status_lines(status.delivery_status(settings))
        except Exception:                                   # noqa: BLE001
            status_text = []
        log_file = sender.log_path()
        return tms_support.build_support_report(
            app_build=app_commit(), tms_send_version=tms_send.__version__, settings=settings,
            status_text=status_text, checks=check_items, log_file=log_file,
            log_lines=tms_support.tail_lines(log_file, 20),
        )

    def tms_newest_archive(self, csv_path: str) -> str | None:
        """The File page's / Quick Start's prefill. When TMS results are set up and *csv_path* is a file
        directly inside the TMS archive folder (not in a subfolder of it), the newest full CSV of that
        folder (``sender.pick_archive``); None to leave the entry alone (not set up, a CSV from
        elsewhere or from a subfolder, an empty path, no full CSV, or any error). Loads CSVs: call off the
        Tk thread. The callers decide *when* to ask (first load only, never over a path the user chose)."""
        try:
            if not (csv_path or "").strip():
                return None
            settings = self.tms_settings()
            if not settings.configured:
                return None
            folder = settings.archive_dir
            if folder is None:
                return None
            from tms_send import sender
            chosen = Path(csv_path).resolve()
            if chosen.parent != Path(folder).resolve():
                return None
            picked = sender.pick_archive(Path(folder)).path
            return str(picked) if picked is not None else None
        except Exception:                                   # noqa: BLE001 (keep the saved name)
            return None

    def tms_accept_newest_archive(self, settings, progress=None):
        """Settings -> TMS Results -> "Accept newest data as the full archive...": hand the newest
        ``df_*.csv`` of the archive folder to ``sender.accept_archive``. Returns a ``SendResult`` (red
        when there is nothing to accept or the backend is too old to do it); call off the Tk thread."""
        from gui import tms_support
        from tms_send import ARCHIVE_FILE_PREFIX, sender

        accept = getattr(sender, "accept_archive", None)
        if accept is None:
            return tms_support.error_result(tms_support.MSG_ACCEPT_UNAVAILABLE, tms_support.contact_todo())
        folder = settings.archive_dir
        newest = None
        try:
            if folder is not None:
                names = sorted(p for p in Path(folder).glob(f"{ARCHIVE_FILE_PREFIX}*.csv") if p.is_file())
                newest = names[-1] if names else None
        except OSError:
            newest = None
        if newest is None:
            return tms_support.error_result(tms_support.MSG_ACCEPT_NONE, tms_support.TODO_ACCEPT_NONE)
        return accept(newest, settings)

    def _quick_start_send(self, summary: dict, status=None) -> None:
        """Quick Start's send step: the Export row's send, honouring the remembered tick.

        Fills ``summary["tms_send"]`` (a ``SendResult``, or None) and ``summary["tms_send_note"]`` (a
        short text when nothing was attempted), and stores the result for the Finish page. Never raises:
        a crash becomes a red result and cannot touch the CSV/PDF outcome.
        """
        from gui import tms_support

        summary["tms_send"] = None
        summary["tms_send_note"] = ""
        self.set_last_send_result(None)
        try:
            settings = self.tms_settings()
            if not settings.configured:
                return          # not set up on this computer: no attempt, no TMS section in the summary
            if not settings.enabled:
                summary["tms_send_note"] = tms_support.NOTE_SEND_OFF
                return
            if status:
                status(tms_support.PROGRESS_SENDING)

            def progress(text, _done=0, _total=0):
                if status:
                    status(text)

            result = self.tms_export_all_send(settings, progress)
            if result is None:
                result = tms_support.no_data_result()
        except Exception:
            result = tms_support.crash_result()
        summary["tms_send"] = result
        self.set_last_send_result(result)

    def set_last_send_result(self, result) -> None:
        self._last_send_result = result

    def get_last_send_result(self):
        return self._last_send_result

    def get_email_defaults(self) -> dict[str, str]:
        """Return all saved email defaults plus the password (from keyring).

        Password is resolved from Windows Credential Manager keyed by the
        saved username; absent or unreadable returns "".
        """
        from emailing.credentials import load_password
        saved = load_defaults()
        username = saved.get(KEY_EMAIL_USERNAME, "")
        remember = saved.get(KEY_EMAIL_REMEMBER_PASSWORD, "") == "1"
        password = ""
        if remember and username:
            password = load_password(username) or ""
        return {
            "smtp_host": saved.get(KEY_SMTP_HOST, ""),
            "smtp_port": saved.get(KEY_SMTP_PORT, ""),
            "username": username,
            "password": password,
            "from_addr": saved.get(KEY_EMAIL_FROM, ""),
            "to": saved.get(KEY_EMAIL_DEFAULT_TO, ""),
            "cc": saved.get(KEY_EMAIL_DEFAULT_CC, ""),
            "bcc": saved.get(KEY_EMAIL_DEFAULT_BCC, ""),
            "subject": saved.get(KEY_EMAIL_SUBJECT, ""),
            "body": saved.get(KEY_EMAIL_BODY, ""),
            "remember_password": remember,
        }

    def save_email_defaults(
        self,
        *,
        smtp_host: str,
        smtp_port: str,
        username: str,
        from_addr: str,
        to: str,
        cc: str,
        bcc: str,
        subject: str,
        body: str,
        remember_password: bool,
        password: str | None,
    ) -> None:
        """Persist email defaults to JSON; password to Windows Credential Manager."""
        from emailing.credentials import save_password, delete_password
        save_defaults(**{
            KEY_SMTP_HOST: smtp_host,
            KEY_SMTP_PORT: smtp_port,
            KEY_EMAIL_USERNAME: username,
            KEY_EMAIL_FROM: from_addr,
            KEY_EMAIL_DEFAULT_TO: to,
            KEY_EMAIL_DEFAULT_CC: cc,
            KEY_EMAIL_DEFAULT_BCC: bcc,
            KEY_EMAIL_SUBJECT: subject,
            KEY_EMAIL_BODY: body,
            KEY_EMAIL_REMEMBER_PASSWORD: "1" if remember_password else "",
        })
        if remember_password and username and password:
            save_password(username, password)
        elif username:
            # User unchecked the box (or cleared the password) — purge any
            # previously-stored credential so we don't leave a stale entry.
            delete_password(username)

    def prepare_report_pdf_for_email(self) -> str:
        """Return a path to a PDF suitable for emailing.

        Uses the file written by the Export page if one exists; otherwise
        renders the in-memory report figures to a temp file so the user can
        email without an explicit export. Raises ValueError if no figures
        are available either.
        """
        existing = self.get_last_exported_pdf()
        if existing and Path(existing).is_file():
            return existing

        figures = self.get_report_figures()
        if not figures:
            raise ValueError(
                "No report figures are available — please open the "
                "Visualization page first.",
            )

        import tempfile
        from datetime import datetime
        from reports.pdf_renderer import render_figures_to_pdf

        suffix = self.get_export_suffix() or ""
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        tmp_dir = Path(tempfile.gettempdir()) / "snbr_email_outgoing"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = tmp_dir / f"SNBR_TMS_Report{suffix}_{stamp}.pdf"
        render_figures_to_pdf(figures, str(tmp_path))
        return str(tmp_path)

    def send_report_email(
        self,
        *,
        smtp_host: str,
        smtp_port: int,
        username: str,
        password: str,
        from_addr: str,
        to_addrs: list[str],
        cc_addrs: list[str],
        bcc_addrs: list[str],
        subject: str,
        body: str,
        attachment_path: str,
    ) -> None:
        """Send the email synchronously. GUI callers must run on a worker thread."""
        from emailing.smtp_sender import send_email_with_attachment
        send_email_with_attachment(
            smtp_host=smtp_host,
            smtp_port=smtp_port,
            username=username,
            password=password,
            from_addr=from_addr,
            to_addrs=to_addrs,
            cc_addrs=cc_addrs,
            bcc_addrs=bcc_addrs,
            subject=subject,
            body=body,
            attachment_path=Path(attachment_path),
        )

    # ── Default Phase Execution ───────────────────────────

    # Page-index mapping (must match _page_order in app.py)
    PAGE_NAMES = [
        "welcome", "file_panel", "data_mode", "exclusion", "participant",
        "visualization", "export", "email", "redcap", "sync", "finish",
    ]

    def check_defaults_for_range(
        self, from_index: int, to_index: int,
    ) -> list[str]:
        """Return a list of missing-default messages for phases in [from, to).

        Returns an empty list if all required defaults are present.
        """
        missing: list[str] = []
        saved = load_defaults()
        skipped_steps = self.get_skipped_steps()

        for idx in range(from_index, to_index):
            if idx <= 0:
                continue  # welcome — no defaults needed
            elif idx == 1:  # file_panel
                if not saved.get(KEY_MEM_DIR, ""):
                    missing.append("Import Settings: No default MEM directory.")
                csv_file = saved.get(KEY_CSV_FILE, "")
                if not csv_file:
                    # A saved full parse reads the MEM folders alone.
                    if saved.get(KEY_DATA_MODE, "") != DATA_MODE_FULL_PARSE:
                        missing.append("Import Settings: No default CSV file.")
                elif not Path(csv_file).is_file():
                    missing.append(
                        f"Import Settings: CSV file not found: {csv_file}"
                    )
            elif idx == 2:  # data_mode — needs CSV from phase 1
                pass  # covered by file_panel check
            elif idx == 3:  # exclusion — optional, no defaults required
                pass  # saved exclusions auto-apply at startup
            elif idx == 4:  # participant — auto-selects most recent
                pass  # no user default needed
            elif idx == 5:  # visualization — auto-generates all
                pass  # no user default needed
            elif idx == 6:  # export
                csv_out = saved.get(KEY_EXPORT_CSV, "")
                pdf_out = saved.get(KEY_EXPORT_PDF, "")
                export_off = {STEP_EXPORT_CSV, STEP_EXPORT_PDF} <= skipped_steps
                if not csv_out and not pdf_out and not export_off:
                    missing.append(
                        "Export: No default CSV or PDF export path."
                    )
            elif idx == 7:  # email — opt-in, never required
                pass
            elif idx == 8 and STEP_REDCAP in skipped_steps:
                pass  # turned off, so its directories are not required
            elif idx == 8:  # redcap
                for key, label in [
                    (KEY_REDCAP_DATA_DIR, "REDCap Data Directory"),
                    (KEY_REDCAP_DICT_DIR, "REDCap Dictionary Directory"),
                    (KEY_REDCAP_TEMPLATE_DIR, "REDCap Template Directory"),
                    (KEY_REDCAP_EXPORT_DIR, "REDCap Export Directory"),
                ]:
                    if not saved.get(key, ""):
                        missing.append(f"REDCap Export: No default {label}.")
                        break  # one message is enough
            elif idx == 9:  # sync — best-effort, no hard requirement
                pass

        return missing

    def _build_report_items(self, report_keys: list[str], status=None,
                            prefix: str = "") -> tuple[list, list[str], list[str]]:
        """The header page plus every figure of *report_keys*, as ReportItems.

        For the selected participant and visit. A graph that fails is left
        out rather than stopping the report -- the best-effort rule Quick
        Start has always applied. Returns ``(items, pulses drawn, pulses
        missing)``, the last two naming the profile graphs that did or did not
        get their individual pulses.
        """
        from gui.visualization_panel import GRAPH_REGISTRY
        from matplotlib.figure import Figure
        from reports.captions import caption_for
        from reports.pdf_layout import ReportItem

        def _status(msg: str):
            if status:
                status(f"{prefix}{msg}")

        items: list = []
        drawn: list[str] = []
        missing: list[str] = []
        _status("Generating header figure...")
        try:
            header_fig = self.build_header_figure()
            items.append(ReportItem(
                figure=header_fig, caption=None, section_key="summary",
            ))
        except Exception:
            pass

        total = len(report_keys)
        for idx, key in enumerate(report_keys, 1):
            _status(f"Generating figures {idx}/{total}...")
            entry = next(e for e in GRAPH_REGISTRY if e.key == key)
            try:
                result = self.generate_figure(
                    entry.graph_type, entry.measure,
                    match_by=entry.match_by,
                )
                overlay = self.get_last_pulse_overlay()
                if overlay is not None:
                    (drawn if overlay["drawn"] else missing).append(entry.label)
                figs, _axes, plot_data = result[0], result[1], result[2]
                figure_keys = (
                    plot_data.get("figure_keys")
                    if isinstance(plot_data, dict) else None
                )
                if isinstance(figs, list):
                    for i, f in enumerate(figs):
                        if f is None:
                            continue
                        sub_key = (
                            figure_keys[i]
                            if figure_keys and i < len(figure_keys) else None
                        )
                        items.append(ReportItem(
                            figure=f,
                            caption=caption_for(
                                entry.graph_type, entry.measure,
                                plot_data, sub_key,
                            ),
                            section_key=entry.key,
                        ))
                elif isinstance(figs, Figure):
                    items.append(ReportItem(
                        figure=figs,
                        caption=caption_for(
                            entry.graph_type, entry.measure,
                            plot_data, None,
                        ),
                        section_key=entry.key,
                    ))
            except Exception:
                pass
        return items, drawn, missing

    def run_default_phases(
        self,
        from_index: int,
        to_index: int,
        status_callback=None,
    ) -> dict:
        """Execute workflow phases [from_index, to_index) using saved defaults.

        Parameters
        ----------
        from_index, to_index : int
            Phase range (inclusive start, exclusive end).
        status_callback : callable, optional
            ``status_callback(msg)`` is called with progress strings.

        Returns
        -------
        dict
            Summary with keys matching the Quick Start summary format.
        """
        saved = load_defaults()

        def _status(msg: str):
            if status_callback:
                status_callback(msg)

        summary: dict = {
            "study": "",
            "pid": None,
            "date": "",
            "cortex": [],
            "mem_dir": "",
            "csp_dir": "",
            "cmap_dir": "",
            "xlsx_dir": "",
            "csv_file": "",
            "csv_export": "",
            "pdf_export": "",
            "graphs": [],
            "graphs_skipped": [],
            "graphs_fell_back": False,
            "figure_count": 0,
            # The individual pulses: whether they were asked for, and which
            # profile graphs got them or fell back to the .MEM values.
            "pulse_variability": False,
            "pulse_overlay_drawn": [],
            "pulse_overlay_missing": [],
            "sync_pairs": [],
            "sync_result": None,
            "skipped_steps": self.skipped_step_labels(),
            "redcap_summary": None,
            "email_sent": False,
            "email_to": [],
            "email_error": "",
        }

        # Phase 1 — file_panel: set paths
        if from_index <= 1 < to_index:
            _status("Loading data...")
            # A saved archive CSV inside the TMS archive folder is replaced by the newest full one
            # there (the File page's rule; this runs on Quick Start's worker thread, not Tk's).
            saved_csv = saved.get(KEY_CSV_FILE, "")
            quick_start_csv = self.tms_newest_archive(saved_csv) or saved_csv
            self.set_paths(
                mem_path=saved.get(KEY_MEM_DIR, ""),
                csp_path=saved.get(KEY_CSP_DIR, ""),
                cmap_path=saved.get(KEY_CMAP_DIR, ""),
                xlsx_path=saved.get(KEY_XLSX_DIR, ""),
                csv_path=quick_start_csv,
                mem_recursive=bool(saved.get(KEY_MEM_RECURSIVE, False)),
                csp_recursive=bool(saved.get(KEY_CSP_RECURSIVE, False)),
                cmap_recursive=bool(saved.get(KEY_CMAP_RECURSIVE, False)),
                xlsx_recursive=bool(saved.get(KEY_XLSX_RECURSIVE, False)),
            )
            errors = self.validate_paths()
            if errors:
                raise ValueError(
                    "Import Settings: " + "; ".join(errors)
                )
            summary["mem_dir"] = "; ".join(
                _as_path_list(saved.get(KEY_MEM_DIR, ""))
            )
            summary["csp_dir"] = "; ".join(
                _as_path_list(saved.get(KEY_CSP_DIR, ""))
            )
            summary["cmap_dir"] = "; ".join(
                _as_path_list(saved.get(KEY_CMAP_DIR, ""))
            )
            summary["xlsx_dir"] = "; ".join(
                _as_path_list(saved.get(KEY_XLSX_DIR, ""))
            )
            summary["csv_file"] = quick_start_csv

        # Phase 2 — data_mode: build the frame the way the user saved
        if from_index <= 2 < to_index:
            mode = self.get_data_mode_default()
            if mode == DATA_MODE_TODAY_ONLY:
                _status("Loading archive and parsing today's visits...")
                df = self.load_today_dataframe()
                summary["today_visits"] = df.attrs.get("today_visits", [])
                if df.attrs.get("today_fallback"):
                    summary["schema_rebuilt"] = True
                # The report step picks the most recent visit; with nothing
                # recorded today that would quietly be an old one.
                if not summary["today_visits"]:
                    raise ValueError(
                        "No visits recorded today "
                        f"({df.attrs.get('today_date')}) were found in the MEM "
                        "folders."
                    )
            elif mode in (DATA_MODE_ARCHIVE_PLUS_NEW, DATA_MODE_FULL_PARSE):
                _status("Parsing MEM files...")
                self.parse_and_build()
            # If the saved archive predates newer parser columns (e.g. SR/SD)
            # and a MEM folder is available, do an incremental build so those
            # columns get backfilled — otherwise this automated report would
            # silently omit the SR/SD figures. This outranks a saved archive
            # mode: the user asked for speed, not for missing graphs.
            elif self._mem_paths and not csv_schema_is_current(self._csv_path):
                _status("Archive out of date — re-parsing MEM files to add SR/SD...")
                self.parse_and_build()
                summary["schema_rebuilt"] = True
            else:
                _status("Loading CSV data...")
                # "Archive as-is" is the page's fast path — it touches no
                # folders at all, CMAP included.
                self.load_csv_dataframe(
                    merge_cmap=mode != DATA_MODE_ARCHIVE_AS_IS,
                )
            df = self.get_dataframe()
            if df is None or df.empty:
                raise ValueError("Loaded CSV contains no data.")

        # Phase 3 — exclusion: saved exclusions are applied at controller
        # startup, so an automated run has nothing to do here. The active set
        # is already reflected in the report figures and the export DataFrame.
        if from_index <= 3 < to_index:
            pass

        # Phase 4 — participant: auto-select most recent
        if from_index <= 4 < to_index:
            _status("Selecting most recent participant...")
            pid, date = self.get_most_recent_visit()
            if pid is None or date is None:
                raise ValueError("No participant visits found in data.")
            self.set_selected_participant(pid, date)
            cortex_options = self.get_cortex_options(pid, date)
            if len(cortex_options) > 1:
                self.set_selected_cortex(cortex_options)
            elif len(cortex_options) == 1:
                self.set_selected_cortex(cortex_options[0])
            else:
                self.set_selected_cortex(None)

            summary["pid"] = pid
            date_str = date.strftime("%d/%m/%Y")
            summary["date"] = date_str
            summary["cortex"] = cortex_options

            # Look up study
            df = self.get_dataframe()
            if df is not None and "Study" in df.columns:
                rows = df[
                    (pd.to_numeric(df["ID"], errors="coerce") == pid)
                    & (df["Date"] == date_str)
                ]
                if not rows.empty:
                    summary["study"] = str(rows["Study"].iloc[0])

        # Phase 5 — visualization: generate all figures
        if from_index <= 5 < to_index:
            from gui.visualization_panel import GRAPH_REGISTRY

            available_keys: list[str] = []
            for entry in GRAPH_REGISTRY:
                if self.has_data_for_graph(entry.graph_type, entry.measure):
                    available_keys.append(entry.key)

            # A saved selection wins, minus anything this participant has no
            # data for. If none of the saved graphs apply to them, fall back to
            # every available graph rather than exporting a lone cover page.
            report_keys = available_keys
            saved_keys = self.get_selected_graphs_default()
            if saved_keys:
                labels = {e.key: e.label for e in GRAPH_REGISTRY}
                summary["graphs_skipped"] = [
                    labels[k] for k in saved_keys if k not in available_keys
                ]
                wanted = [k for k in saved_keys if k in available_keys]
                if wanted:
                    report_keys = wanted
                else:
                    summary["graphs_fell_back"] = True

            # The saved choice for the individual pulses. A saved "on" with no
            # usable Excel export draws the profiles from the .MEM values and
            # names the graphs it could not decorate.
            self.set_pulse_variability(self.get_pulse_variability_default())
            summary["pulse_variability"] = self.get_pulse_variability()

            all_items, drawn, missing = self._build_report_items(report_keys, _status)
            summary["pulse_overlay_drawn"].extend(drawn)
            summary["pulse_overlay_missing"].extend(missing)

            if not all_items:
                raise ValueError("Could not generate any figures.")

            self.set_selected_graphs(report_keys)
            self.set_report_figures(all_items)

            summary["graphs"] = [
                next(e for e in GRAPH_REGISTRY if e.key == k).label
                for k in report_keys
            ]
            summary["figure_count"] = len(all_items)

        # Phase 6 — export: CSV + PDF
        if from_index <= 6 < to_index:
            # resolve_export_path falls back to an auto-generated name, so
            # Quick Start still produces both files for a user who has never
            # saved an export default.
            # The send below is independent of the CSV and PDF: a failure on either side never
            # marks the other as failed, and the send still runs when CSV/PDF failed (the export
            # error is raised after it, as before).
            export_error = None
            try:
                export_paths = self.get_default_export_paths()
                skipped = self.get_skipped_steps()
                csv_path = "" if STEP_EXPORT_CSV in skipped else self.resolve_export_path(
                    "csv", export_paths.get("csv", ""),
                )
                pdf_path = "" if STEP_EXPORT_PDF in skipped else self.resolve_export_path(
                    "pdf", export_paths.get("pdf", ""),
                )

                if csv_path:
                    _status("Exporting CSV...")
                    out = Path(csv_path)
                    out.parent.mkdir(parents=True, exist_ok=True)
                    self.get_export_dataframe().to_csv(out, index=False)

                if pdf_path:
                    _status("Exporting PDF...")
                    from reports.pdf_renderer import render_figures_to_pdf
                    figs = self.get_report_figures()
                    render_figures_to_pdf(figs, pdf_path)
                    self.set_last_exported_pdf(pdf_path)

                summary["csv_export"] = csv_path
                summary["pdf_export"] = pdf_path
            except Exception as exc:
                export_error = exc

            self._quick_start_send(summary, _status)
            if export_error is not None:
                raise export_error

        # Phase 7 — email (opt-in, auto-send only with full saved defaults)
        if from_index <= 7 < to_index and self.is_step_skipped(STEP_EMAIL):
            summary["email_sent"] = False
            summary["email_error"] = (
                "Skipped — turned off on the Email page."
            )
        elif from_index <= 7 < to_index:
            email_defaults = self.get_email_defaults()
            to_list = [a.strip() for a in email_defaults["to"].split(",") if a.strip()]
            cc_list = [a.strip() for a in email_defaults["cc"].split(",") if a.strip()]
            bcc_list = [a.strip() for a in email_defaults["bcc"].split(",") if a.strip()]
            ready = (
                email_defaults["remember_password"]
                and email_defaults["password"]
                and email_defaults["smtp_host"]
                and email_defaults["smtp_port"].isdigit()
                and email_defaults["from_addr"]
                and to_list
            )
            if ready:
                _status("Sending email...")
                try:
                    attach = self.prepare_report_pdf_for_email()
                    self.send_report_email(
                        smtp_host=email_defaults["smtp_host"],
                        smtp_port=int(email_defaults["smtp_port"]),
                        username=email_defaults["username"],
                        password=email_defaults["password"],
                        from_addr=email_defaults["from_addr"],
                        to_addrs=to_list,
                        cc_addrs=cc_list,
                        bcc_addrs=bcc_list,
                        subject=email_defaults["subject"],
                        body=email_defaults["body"],
                        attachment_path=attach,
                    )
                    summary["email_sent"] = True
                    summary["email_to"] = to_list
                except Exception as exc:
                    summary["email_sent"] = False
                    summary["email_error"] = f"{type(exc).__name__}: {exc}"
            else:
                summary["email_sent"] = False
                summary["email_error"] = "Skipped (no saved email defaults)."

        # Phase 8 — redcap
        if from_index <= 8 < to_index and not self.is_step_skipped(STEP_REDCAP):
            rc_data = saved.get(KEY_REDCAP_DATA_DIR, "")
            rc_dict = saved.get(KEY_REDCAP_DICT_DIR, "")
            rc_tpl = saved.get(KEY_REDCAP_TEMPLATE_DIR, "")
            rc_out = saved.get(KEY_REDCAP_EXPORT_DIR, "")
            if rc_data and rc_dict and rc_tpl and rc_out:
                _status("Generating REDCap import...")
                try:
                    summary["redcap_summary"] = self.run_redcap_export(
                        data_dir=rc_data,
                        dict_dir=rc_dict,
                        template_dir=rc_tpl,
                        export_dir=rc_out,
                    )
                except Exception:
                    pass  # best-effort

        # Phase 9 — sync
        if from_index <= 9 < to_index and not self.is_step_skipped(STEP_SYNC):
            sync_pairs_data = self.get_sync_defaults()
            if sync_pairs_data:
                _status("Syncing files...")
                try:
                    from back_up_sync.file_sync import SyncPair, sync_pairs
                    pair_list = [
                        SyncPair(
                            source=p["source"],
                            destination=p["destination"],
                        )
                        for p in sync_pairs_data
                        if p.get("source") and p.get("destination")
                    ]
                    if pair_list:
                        result = sync_pairs(
                            pair_list,
                            retries=3,
                            wait=5,
                            log_path=self.get_sync_log_path(),
                        )
                        summary["sync_pairs"] = pair_list
                        summary["sync_result"] = result
                except Exception:
                    pass  # best-effort

        return summary
