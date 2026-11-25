"""
Generate REDCap import CSVs by comparing Python-parsed TMS data against
the current REDCap export.

This module is the backend engine used by both the GUI workflow and the
standalone ``scripts/generate_redcap_import.py`` script.

Public API
----------
find_latest_dated_file(directory, prefix) -> Path
generate_redcap_import(py_dataframe, redcap_data_csv,
                       redcap_dict_csv, redcap_template_csv,
                       output_dir) -> (DataFrame, Path, dict)
"""

from __future__ import annotations

import csv
import re
import warnings
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

from parser.recording_target import (
    MUSCLE_COLUMN,
    SIDE_COLUMN,
    is_hand_muscle,
    target_label,
)


def target_rank(muscle) -> int:
    """Which recording of a visit the single REDCap row stands for.

    FDI first: it is the lab's core muscle, and every REDCap value entered
    by hand for a visit that also recorded ADM or APB is the FDI one
    (SNBR-096, 10/01/2025: files B = ADM, C = FDI; the suffix order alone
    picked ADM and the export disagreed with every stored value). Then the
    other hand muscles, then the rest, then rows with no muscle.
    """
    if pd.isna(muscle):
        return 3
    if str(muscle).upper() == "FDI":
        return 0
    return 1 if is_hand_muscle(muscle) else 2
from parser.cycle_counts import (
    CYCLE_MEASURES,
    MEM_CYCLE_MEASURES,
    XLSX_CYCLE_MEASURES,
    read_mem_cycle_counts,
    read_xlsx_cycle_counts,
)
from parser.protocol_facts import read_protocol_facts
from parser.xlsx_parser import tokens_in
from processing.redcap_mapper import (
    REDCAP_CYCLE_COLS,
    REDCAP_COLUMN_ORDER,
    REDCAP_COMPLETION_COLS,
    REDCAP_COMPLETION_GATE_FOR_PREFIX,
    REDCAP_RADIO_INT_COLS,
    cycles_to_redcap,
    to_redcap_dataframe,
)
from processing.redcap_testing import (
    TT_EXPORT_COLS,
    TT_INT_COLS,
    build_testing_fields,
    testing_changes,
)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

TOLERANCE = 0.01

REQUIRED_KEY_COLS = ["record_id", "redcap_event_name"]

# Width the lab uses for a participant number everywhere else — the .MEM
# filenames, the report titles and the export names all read SNBR-001.
RECORD_ID_WIDTH = 3

TMS_VALUE_COLS = list(REDCAP_COLUMN_ORDER)

# REDCap cortex encoding: 1 = Left, 2 = Right
_RC_CORTEX_TO_PY = {"1": "L", "2": "R", "1.0": "L", "2.0": "R"}
_PY_CORTEX_TO_RC = {"L": 1, "R": 2}

# The REDCap field holding the stimulated cortex. It sits on the tms_values
# form, so an empty form has it blank too; the export fills it only there.
CORTEX_COL = "cortex"
_TMS_VALUES_FORM = "tms_values"
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}$")

# Every column an import row may carry after the keys, in output order.
# ``cortex`` is never diffed, only filled where REDCap left it blank. The
# TMS Testing form (tt_*) follows the TMS Values; see processing.redcap_testing.
_TMS_TESTING_FORM = "tms_testing"
EXPORT_VALUE_COLS = [CORTEX_COL] + TMS_VALUE_COLS + list(TT_EXPORT_COLS)

# Regex to find YYYY-MM-DD in a filename
_DATE_PATTERN = re.compile(r"(\d{4}-\d{2}-\d{2})")

OUTPUT_STEM = "SNBR_TMS_import"
XLSX_REPORT_STEM = "SNBR_TMS_changes"

# Highlight colours for the xlsx change report
_FILL_YELLOW = "FFFF00"  # changed cells
_FILL_GREEN = "C6EFCE"   # newly added cells


# ---------------------------------------------------------------------------
# File discovery
# ---------------------------------------------------------------------------

def find_latest_dated_file(directory: str | Path, prefix: str) -> Path:
    """Find the most recent date-stamped CSV matching *prefix* in *directory*.

    Looks for files named ``{prefix}YYYY-MM-DD*.csv`` and returns the one
    with the most recent date.  Raises ``FileNotFoundError`` with a clear
    message if no matching files exist.
    """
    dir_path = Path(directory)
    if not dir_path.is_dir():
        raise FileNotFoundError(
            f"Directory does not exist: {dir_path}"
        )

    candidates: list[tuple[datetime, Path]] = []
    for csv_file in dir_path.glob(f"{prefix}*.csv"):
        match = _DATE_PATTERN.search(csv_file.name)
        if match:
            try:
                file_date = datetime.strptime(match.group(1), "%Y-%m-%d")
                candidates.append((file_date, csv_file))
            except ValueError:
                continue

    if not candidates:
        raise FileNotFoundError(
            f"No date-stamped CSV files matching '{prefix}*.csv' "
            f"found in {dir_path}"
        )

    candidates.sort(key=lambda t: t[0], reverse=True)
    return candidates[0][1]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _parse_py_date(d: str) -> str | None:
    try:
        return datetime.strptime(str(d).strip(), "%d/%m/%Y").strftime("%Y-%m-%d")
    except (ValueError, TypeError):
        return None


def _normalise_cortex_to_py(val) -> str | None:
    s = str(val).strip()
    if s in _RC_CORTEX_TO_PY:
        return _RC_CORTEX_TO_PY[s]
    if s.upper() in ("L", "R"):
        return s.upper()
    return None


def _is_valid_number(val) -> bool:
    try:
        v = float(val)
        return np.isfinite(v)
    except (ValueError, TypeError):
        return False


def format_record_id(pid, *, is_new: bool, existing_key=None):
    """The ``record_id`` to write for one participant.

    An **existing** record is named by REDCap's own key, copied across
    verbatim from *existing_key* — whatever text the data export holds for
    that row. REDCap matches an import row to its record on that string, and
    this project writes them zero-padded (``005``), so an import carrying
    ``5`` does not name record ``005``: REDCap **creates a second record**
    rather than updating the one that is there. Copying the key over cannot
    get that wrong, whatever width or format a project uses.

    A **new** record — a participant REDCap has never seen, created by this
    import — has no key yet, so this export decides it: zero-padded to
    :data:`RECORD_ID_WIDTH`, reading ``001``/``010``/``100`` as the lab
    numbers participants in the ``.MEM`` filenames and on the reports.
    Numbers already wider than that are left alone.
    """
    key = "" if existing_key is None else str(existing_key).strip()
    if not is_new and key:
        return key
    return f"{int(pid):0{RECORD_ID_WIDTH}d}"


def _source_names(cell) -> list[str]:
    if cell is None or (isinstance(cell, float) and np.isnan(cell)):
        return []
    return [n.strip() for n in str(cell).split(";") if n.strip()]


def _attach_cycle_counts(
    rows: pd.DataFrame,
    wanted: pd.Series,
    mem_files: dict | None,
    xlsx_index: dict | None,
) -> dict:
    """Fill the transient ``*_cycles_n`` columns of *rows* in place.

    SICI counts come from the row's source ``.MEM`` files (looked up by name
    in *mem_files*), SICF counts from the Qtrac Excel export matching the
    row's acquisition token in *xlsx_index*. Only rows flagged in *wanted*
    are read (the ones the diff will actually compare), so an export never
    opens every file on the share. A protocol with no count stays NaN, which
    the diff reads as "nothing to say", leaving REDCap's value alone.
    """
    report = {
        "found": {m: 0 for m in CYCLE_MEASURES},
        "unrecordable": [],
        "mem_folder": mem_files is not None,
        "xlsx_folder": xlsx_index is not None,
    }
    for measure in CYCLE_MEASURES:
        rows[f"{measure}_cycles_n"] = np.nan
    mem_cache: dict = {}
    xlsx_cache: dict = {}
    for idx in rows.index[wanted.reindex(rows.index, fill_value=False).astype(bool)]:
        cell = rows.at[idx, "source_file"] if "source_file" in rows.columns else None
        counts: dict[str, int] = {}
        for name in _source_names(cell) if mem_files else []:
            path = mem_files.get(name)
            if path is None:
                continue
            if path not in mem_cache:
                mem_cache[path] = read_mem_cycle_counts(path)
            for measure in MEM_CYCLE_MEASURES:
                if measure in mem_cache[path]:
                    counts.setdefault(measure, mem_cache[path][measure])
        for token in sorted(tokens_in(cell)) if xlsx_index else []:
            path = xlsx_index.get(token)
            if path is None:
                continue
            if path not in xlsx_cache:
                xlsx_cache[path] = read_xlsx_cycle_counts(path)
            for measure in XLSX_CYCLE_MEASURES:
                if measure in xlsx_cache[path]:
                    counts.setdefault(measure, xlsx_cache[path][measure])
        for measure, n in counts.items():
            rows.at[idx, f"{measure}_cycles_n"] = n
            report["found"][measure] += 1
            if cycles_to_redcap(n)[0] is None:
                report["unrecordable"].append({
                    "record_id": int(rows.at[idx, "ID"]),
                    "date": rows.at[idx, "Date"],
                    "measure": measure,
                    "cycles": int(n),
                })
    return report


def _cycle_count_warnings(report: dict) -> list[str]:
    """Plain-language warnings about cycle counts that could not be exported."""
    warnings: list[str] = []
    if not report.get("mem_folder"):
        warnings.append(
            "No MEM folder available: T-SICI / A-SICI cycle counts were not read."
        )
    if not report.get("xlsx_folder"):
        warnings.append(
            "No Qtrac Excel export folder set: T-SICF / A-SICF cycle counts "
            "were left blank."
        )
    for item in report.get("unrecordable", []):
        label = item["measure"].replace("_", "-")
        warnings.append(
            f"Record {item['record_id']:03d} on {item['date']}: {label} has "
            f"{item['cycles']} cycles, which REDCap cannot record "
            f"(Other accepts 1-30); left blank."
        )
    return warnings


def _validate_against_template(
    import_df: pd.DataFrame,
    template_path: Path,
) -> list[str]:
    """Check that all import columns exist in the REDCap import template."""
    with open(template_path, "r", encoding="utf-8-sig") as f:
        reader = csv.reader(f)
        template_cols = set(next(reader))

    bad = [c for c in import_df.columns if c not in template_cols]
    return bad


def _field_form(dict_path: Path, field: str) -> str | None:
    """The form *field* belongs to in the data dictionary, or None."""
    with open(dict_path, "r", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            if row.get("Variable / Field Name", "") == field:
                return row.get("Form Name", "")
    return None


def _form_fields(dict_path: Path, form: str) -> set[str]:
    """The field names the data dictionary lists on *form*."""
    with open(dict_path, "r", encoding="utf-8-sig") as f:
        return {
            row["Variable / Field Name"]
            for row in csv.DictReader(f)
            if row.get("Form Name", "") == form
        }


def _restrict_to_dictionary(fields: dict, allowed: set[str]) -> tuple[dict, list[str]]:
    """Keep only the ``tt_*`` fields the dictionary lists on tms_testing.

    The dictionary decides which TMS Testing fields the project has: a field
    it lacks (a check box option is listed under its bare name) is never
    written, and is named once in the summary. Returns ``(fields, dropped)``.
    """
    dropped: set[str] = set()
    kept: dict = {}
    for key, derived in fields.items():
        kept[key] = {}
        for field, value in derived.items():
            if field.split("___")[0] in allowed:
                kept[key][field] = value
            else:
                dropped.add(field.split("___")[0])
    return kept, sorted(dropped)


def _visit_cortices(py_snbr: pd.DataFrame) -> dict:
    """``{(pid, date_iso): {cortices}}`` over every recording of each visit.

    Taken before the one-row-per-visit narrowing, so a visit recorded on both
    hemispheres shows as such even though only one of its rows is exported.
    Rows with no cortex (peripheral SR/SD, CMAP) add nothing.
    """
    out: dict = {}
    for pid, date, cortex in zip(
        py_snbr["ID"], py_snbr["date_iso"], py_snbr["cortex_py"]
    ):
        if pd.isna(pid) or not date:
            continue
        found = out.setdefault((int(pid), date), set())
        if cortex in ("L", "R"):
            found.add(cortex)
    return out


def _blank_cortex_matches(rc_df: pd.DataFrame, visit_cortices: dict) -> tuple[dict, dict]:
    """Pair REDCap rows whose ``cortex`` is blank with a parsed visit.

    ``cortex`` lives on the tms_values form, so it is blank exactly when that
    form was never filled in, and matching on it would mean an empty form can
    never be filled. Such a row matches when it is REDCap's only TMS row for
    that record and date, and the parsed visit was recorded on exactly one
    cortex. A visit recorded on both is left for manual entry: which
    hemisphere the REDCap row stands for is the lab's call. So is a row in a
    repeating event: the import carries no ``redcap_repeat_instance``, so two
    instances would collapse into one import row.

    Returns ``({(pid, date): (cortex, rc_index)}, report)``.
    """
    dated = rc_df[
        rc_df["record_id"].notna()
        & rc_df["tt_test_date"].str.match(_ISO_DATE)
    ]
    rows_per_visit = dated.groupby(["record_id", "tt_test_date"]).size()
    matches: dict = {}
    report = {
        "matched": 0,
        "both_cortices": [],
        "several_redcap_rows": [],
        "repeating_event": [],
        "no_parsed_cortex": 0,
        "no_parsed_visit": 0,
    }
    for idx, row in dated[dated["_cortex_py"].isna()].iterrows():
        pid, date = int(row["record_id"]), row["tt_test_date"]
        label = {"record_id": row["_record_key"], "date": date}
        if pd.notna(row.get("redcap_repeat_instance")):
            report["repeating_event"].append(label)
            continue
        if rows_per_visit[(row["record_id"], date)] > 1:
            if label not in report["several_redcap_rows"]:
                report["several_redcap_rows"].append(label)
            continue
        cortices = visit_cortices.get((pid, date))
        if cortices is None:
            report["no_parsed_visit"] += 1
        elif not cortices:
            report["no_parsed_cortex"] += 1
        elif len(cortices) > 1:
            report["both_cortices"].append(label)
        else:
            matches[(pid, date)] = (next(iter(cortices)), idx)
            report["matched"] += 1
    return matches, report


def _blank_cortex_warnings(report: dict) -> list[str]:
    """Plain-language warnings for blank-cortex rows that need a person."""
    warnings: list[str] = []
    if report.get("cortex_not_written"):
        warnings.append(
            f"'{CORTEX_COL}' is not a {_TMS_VALUES_FORM} field in the data "
            f"dictionary, so it was not filled on the rows REDCap left blank."
        )
    for item in report.get("both_cortices", []):
        warnings.append(
            f"Record {item['record_id']} on {item['date']}: REDCap's cortex is "
            f"blank and the visit was recorded on both cortices; enter it by hand."
        )
    for item in report.get("repeating_event", []):
        warnings.append(
            f"Record {item['record_id']} on {item['date']}: REDCap's cortex is "
            f"blank and the row is in a repeating event; enter it by hand."
        )
    for item in report.get("several_redcap_rows", []):
        warnings.append(
            f"Record {item['record_id']} on {item['date']}: REDCap holds several "
            f"TMS rows on this date and one has a blank cortex; enter it by hand."
        )
    return warnings


def _testing_matches(rc_df: pd.DataFrame) -> tuple[dict, list[dict]]:
    """``({(pid, date): rc_index}, several)`` for the TMS Testing form.

    The form describes the whole visit once, whatever the cortex, so a parsed
    visit is paired with the REDCap row holding its record and ``tt_test_date``
    -- provided that is the only such row. A date with several rows (two arms
    on one day) is listed in *several* and left for a person.
    """
    dated = rc_df[
        rc_df["record_id"].notna() & rc_df["tt_test_date"].str.match(_ISO_DATE)
    ]
    matches: dict = {}
    several: list[dict] = []
    for (pid, date), group in dated.groupby(["record_id", "tt_test_date"]):
        label = {"record_id": group["_record_key"].iloc[0], "date": date}
        if len(group) > 1:
            several.append(label)
        elif pd.notna(group["redcap_repeat_instance"].iloc[0]) \
                if "redcap_repeat_instance" in group.columns else False:
            # The import carries no repeat instance; see _blank_cortex_matches.
            several.append({**label, "repeating": True})
        else:
            matches[(int(pid), date)] = group.index[0]
    return matches, several


def _visit_testing_fields(
    visits: pd.DataFrame,
    wanted_keys: set,
    mem_files: dict | None,
    xlsx_index: dict | None,
) -> tuple[dict, dict]:
    """``({(pid, date): (tt values, unmapped)}, report)`` over *wanted_keys*.

    *visits* holds every row of every visit (before the one-row-per-visit
    narrowing), so both cortices and the peripheral recordings count. The
    source files are read once each; without a MEM folder the fields that only
    the files can give (notes, cycles, exploratory measures, operator) stay out.
    """
    report = {
        "visits": 0,
        "mem_folder": mem_files is not None,
        "unmapped": [],
        "unreadable_files": [],
    }
    fields: dict = {}
    facts_cache: dict = {}
    xlsx_cache: dict = {}
    for (pid, date), rows in visits.groupby(["ID", "date_iso"], dropna=True):
        key = (int(pid), date)
        if key not in wanted_keys:
            continue
        facts = None
        xlsx_cycles: dict = {}
        if mem_files is not None:
            facts = []
            for name in _visit_source_names(rows):
                path = mem_files.get(name)
                if path is None:
                    continue
                if path not in facts_cache:
                    facts_cache[path] = read_protocol_facts(path)
                    if facts_cache[path] is None:
                        report["unreadable_files"].append(name)
                if facts_cache[path] is not None:
                    facts.append(facts_cache[path])
        if xlsx_index:
            tokens = set()
            for cell in rows["source_file"]:
                tokens |= tokens_in(cell)
            for token in sorted(tokens):
                path = xlsx_index.get(token)
                if path is None:
                    continue
                if path not in xlsx_cache:
                    xlsx_cache[path] = read_xlsx_cycle_counts(path)
                for measure, n in xlsx_cache[path].items():
                    xlsx_cycles.setdefault(measure, n)
        derived, unmapped = build_testing_fields(rows, facts, xlsx_cycles)
        fields[key] = derived
        report["visits"] += 1
        for item in unmapped:
            report["unmapped"].append({"record_id": int(pid), "date": date, "detail": item})
    return fields, report


def _visit_source_names(rows: pd.DataFrame) -> list[str]:
    names: list[str] = []
    for cell in rows["source_file"] if "source_file" in rows.columns else []:
        for name in _source_names(cell):
            if name not in names:
                names.append(name)
    return names


def _testing_warnings(report: dict) -> list[str]:
    """Plain-language warnings about the TMS Testing form."""
    warnings: list[str] = []
    if not report.get("mem_folder"):
        warnings.append(
            "No MEM folder available: TMS Testing notes, cycles, exploratory "
            "measures and operator were not read."
        )
    for item in report.get("several_rows", []):
        reason = (
            "the row is in a repeating event" if item.get("repeating")
            else "REDCap holds several rows on this date"
        )
        warnings.append(
            f"Record {item['record_id']} on {item['date']}: {reason}; "
            f"the TMS Testing form was left for manual entry."
        )
    for item in report.get("unmapped", []):
        warnings.append(
            f"Record {item['record_id']:03d} on {item['date']}: {item['detail']} "
            f"on the TMS Testing form; left as is."
        )
    for name in report.get("unreadable_files", []):
        warnings.append(f"Could not read {name} for the TMS Testing form.")
    return warnings


def _validate_against_dictionary(
    import_df: pd.DataFrame,
    dict_path: Path,
) -> list[str]:
    """Check that every value column is on its form in the data dictionary.

    TMS value columns must be ``tms_values`` fields and the ``tt_*`` columns
    ``tms_testing`` fields. A check box is listed in the dictionary under its
    bare name (``tt_upper``), while the export and import spell each option
    ``tt_upper___1``.
    """
    warnings: list[str] = []
    form_of: dict[str, str] = {}
    with open(dict_path, "r", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            form_of[row["Variable / Field Name"]] = row.get("Form Name", "")

    for col in import_df.columns:
        if col in REQUIRED_KEY_COLS:
            continue
        wanted = _TMS_TESTING_FORM if col in TT_EXPORT_COLS else _TMS_VALUES_FORM
        if form_of.get(col.split("___")[0]) != wanted:
            warnings.append(f"Column '{col}' not in {wanted} data dictionary")

    return warnings


# ---------------------------------------------------------------------------
# Change-report xlsx (human-readable diff, parallel to the import CSV)
# ---------------------------------------------------------------------------

def _format_xlsx_value(val) -> str:
    """Render a numeric import value as a short string for the xlsx report."""
    if val is None or (isinstance(val, float) and not np.isfinite(val)):
        return ""
    if isinstance(val, (int, np.integer)):
        return str(int(val))
    try:
        f = float(val)
    except (TypeError, ValueError):
        return str(val)
    if f == int(f):
        return str(int(f))
    return f"{f:.2f}".rstrip("0").rstrip(".")


def _write_change_report_xlsx(
    import_rows: list[dict],
    old_value_rows: list[dict],
    output_dir: Path,
    timestamp: str,
) -> Path:
    """Write an xlsx report showing only changed/added cells.

    Formatting:
      * Changed cells (old value present): yellow fill, "NEW (OLD)" where
        NEW is bold and OLD is regular.
      * New cells (old value missing): green fill, value in bold.
      * Only rows and columns that contain at least one change are kept.

    Returns the written file path.
    """
    from openpyxl import Workbook
    from openpyxl.cell.rich_text import CellRichText, TextBlock
    from openpyxl.cell.text import InlineFont
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    yellow = PatternFill("solid", fgColor=_FILL_YELLOW)
    green = PatternFill("solid", fgColor=_FILL_GREEN)
    bold = Font(bold=True)
    bold_inline = InlineFont(b=True)
    plain_inline = InlineFont()

    # Figure out which TMS columns have at least one change
    tms_cols_present: list[str] = []
    seen: set[str] = set()
    for row in import_rows:
        for col in row:
            if col in REQUIRED_KEY_COLS or col in seen:
                continue
            seen.add(col)
            tms_cols_present.append(col)
    tms_cols_present = [c for c in EXPORT_VALUE_COLS if c in seen]

    header = REQUIRED_KEY_COLS + tms_cols_present

    wb = Workbook()
    ws = wb.active
    ws.title = "Changes"

    # Header row
    for col_idx, name in enumerate(header, start=1):
        cell = ws.cell(row=1, column=col_idx, value=name)
        cell.font = bold
        cell.alignment = Alignment(horizontal="center")

    # Data rows
    for r_idx, (new_row, old_row) in enumerate(
        zip(import_rows, old_value_rows), start=2
    ):
        for c_idx, col in enumerate(header, start=1):
            ws_cell = ws.cell(row=r_idx, column=c_idx)
            if col in REQUIRED_KEY_COLS:
                ws_cell.value = new_row.get(col, "")
                continue

            new_val = new_row.get(col)
            if new_val is None or (
                isinstance(new_val, float) and not np.isfinite(new_val)
            ):
                continue  # unchanged cell — leave blank, no fill

            new_str = _format_xlsx_value(new_val)
            old_val = old_row.get(col)
            is_newly_filled = old_val is None

            if is_newly_filled:
                ws_cell.value = new_str
                ws_cell.font = bold
                ws_cell.fill = green
            else:
                old_str = _format_xlsx_value(old_val)
                ws_cell.value = CellRichText(
                    TextBlock(bold_inline, new_str),
                    TextBlock(plain_inline, f" ({old_str})"),
                )
                ws_cell.fill = yellow

    # Auto-size columns roughly
    for c_idx, col in enumerate(header, start=1):
        max_len = max(
            [len(str(col))]
            + [
                len(str(ws.cell(row=r, column=c_idx).value or ""))
                for r in range(2, ws.max_row + 1)
            ]
        )
        ws.column_dimensions[get_column_letter(c_idx)].width = min(
            max(10, max_len + 2), 40
        )

    ws.freeze_panes = "C2"

    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = output_dir / f"{XLSX_REPORT_STEM}_{timestamp}.xlsx"
    wb.save(output_path)
    return output_path


# ---------------------------------------------------------------------------
# Main engine
# ---------------------------------------------------------------------------

def _non_exported_targets(py_snbr: pd.DataFrame) -> list[str]:
    """Recording targets that lose the one-row-per-visit race, for reporting.

    REDCap keeps a single record per participant-visit, so only the hand
    recording is exported. Naming the targets that were left out keeps that
    silent narrowing visible to whoever runs the export.
    """
    if MUSCLE_COLUMN not in py_snbr.columns or py_snbr.empty:
        return []
    dropped: set[str] = set()
    for (_pid, _date), group in py_snbr.groupby(["ID", "date_iso"], dropna=True):
        if len(group) < 2:
            continue
        kept = group["_target_rank"].min()
        for _, row in group[group["_target_rank"] > kept].iterrows():
            label = target_label(row[MUSCLE_COLUMN], row.get(SIDE_COLUMN))
            if label:
                dropped.add(label)
    return sorted(dropped)


def generate_redcap_import(
    py_dataframe: pd.DataFrame,
    redcap_data_csv: Path,
    redcap_dict_csv: Path,
    redcap_template_csv: Path,
    output_dir: Path,
    *,
    include_new_ids: bool = False,
    overwrite: bool = False,
    xlsx_report_dir: Path | str | None = None,
    mem_files: dict[str, Path] | None = None,
    xlsx_index: dict[str, Path] | None = None,
) -> tuple[pd.DataFrame, Path, dict]:
    """Generate a REDCap import CSV of the TMS Values and TMS Testing fields.

    By default (``overwrite=False``) only cells REDCap holds **nothing** for
    are written -- the lab's choice of 2026-10-28, while the hand entries are
    being checked. With ``overwrite=True`` a stored value that differs from
    the parsed one is corrected as well (TMS Values beyond the 0.01
    tolerance; TMS Testing per ``processing.redcap_testing``).

    Parameters
    ----------
    py_dataframe : pd.DataFrame
        Internal DataFrame from ``df_builder`` (full schema, all studies).
    redcap_data_csv : Path
        Current REDCap data export CSV.
    redcap_dict_csv : Path
        REDCap data dictionary CSV.
    redcap_template_csv : Path
        REDCap import template CSV.
    output_dir : Path
        Directory where the timestamped import CSV will be written.
    mem_files : dict, optional
        ``{filename: Path}`` over the MEM folder(s). The T-SICI / A-SICI
        cycle counts are read from the rows' source files; without it they
        are left blank.
    xlsx_index : dict, optional
        ``{token: workbook}`` over the Qtrac Excel export folder(s)
        (``xlsx_parser.index_workbooks``). The T-SICF / A-SICF cycle counts
        exist only there; a visit with no export leaves them blank.

    Returns
    -------
    (import_df, output_path, summary)
        import_df : pd.DataFrame — the import data
        output_path : Path — where the CSV was written
        summary : dict — statistics and quality check results
    """
    # -- 1. Prepare Python data ------------------------------------------------
    py_snbr = py_dataframe[py_dataframe["Study"] == "SNBR"].copy()
    py_snbr["ID"] = pd.to_numeric(py_snbr["ID"], errors="coerce").astype("Int64")
    py_snbr["date_iso"] = py_snbr["Date"].apply(_parse_py_date)
    py_snbr["cortex_py"] = py_snbr["Stimulated_cortex"].apply(
        lambda v: str(v).strip().upper() if pd.notna(v) else None
    )

    # Deduplicate for REDCap: keep only one row per (ID, date). REDCap holds a
    # single record per participant-visit, while a visit may now carry one row
    # per recording target (left FDI, right FDI, right TA...).
    #
    # The hand recording wins, FDI before the other hand muscles (see
    # target_rank). Every historical REDCap record is a hand recording, so
    # this keeps the exported values matching what is already stored; leg
    # recordings are simply not pushed, rather than overwriting a hand value
    # with a leg one. Within a rank, the suffix character (last char of the
    # filename stem, e.g. "A", "B", "C") keeps the original file ordering.
    if MUSCLE_COLUMN in py_snbr.columns:
        py_snbr["_target_rank"] = py_snbr[MUSCLE_COLUMN].apply(target_rank)
    else:
        py_snbr["_target_rank"] = 0
    py_snbr["_file_suffix"] = py_snbr["source_file"].apply(
        lambda f: Path(str(f)).stem[-1].upper() if pd.notna(f) else "Z"
    )
    dropped_targets = _non_exported_targets(py_snbr)
    visit_cortices = _visit_cortices(py_snbr)
    py_visits = py_snbr.copy()   # every recording, for the TMS Testing form
    py_snbr = (
        py_snbr.sort_values(["_target_rank", "_file_suffix"], ascending=True)
        .drop_duplicates(subset=["ID", "date_iso"], keep="first")
        .drop(columns=["_target_rank", "_file_suffix"])
    )

    # -- 2. Load REDCap data ---------------------------------------------------
    # ``record_id`` is read as text and kept: it is REDCap's own key for the
    # row, and this project's keys are zero-padded ("005"). Letting pandas
    # type the column numerically throws the padding away, and an import row
    # keyed "5" creates a new record instead of updating "005".
    rc_df = pd.read_csv(
        redcap_data_csv, low_memory=False, dtype={"record_id": str}
    )
    record_key = rc_df["record_id"].fillna("").astype(str).str.strip()
    # A REDCap export is a thousand columns wide; pandas warns about the
    # fragmentation of adding helper columns to it, and the copy defragments.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", pd.errors.PerformanceWarning)
        rc_df = rc_df.assign(
            _record_key=record_key,
            record_id=pd.to_numeric(record_key, errors="coerce").astype("Int64"),
            tt_test_date=rc_df["tt_test_date"].astype(str).str.strip(),
            _cortex_py=rc_df[CORTEX_COL].astype(str).str.strip().apply(_normalise_cortex_to_py),
        ).copy()

    # A REDCap row with a blank cortex is an unfilled tms_values form; it is
    # matched on record + date when the visit leaves no doubt (see
    # _blank_cortex_matches). The cortex is written back only if the
    # dictionary puts it on tms_values: tms_testing fields are never touched.
    blank_matches, blank_report = _blank_cortex_matches(rc_df, visit_cortices)
    fill_cortex = _field_form(redcap_dict_csv, CORTEX_COL) == _TMS_VALUES_FORM
    blank_report["cortex_not_written"] = bool(blank_matches) and not fill_cortex

    def _blank_match(pid, date, cortex):
        hit = blank_matches.get((pid, date))
        return hit if hit is not None and hit[0] == cortex else None

    # The TMS Testing form is per visit, whatever the cortex.
    testing_matches, testing_several = _testing_matches(rc_df)

    # Cycle counts are read from files, so only for the visits the diff will
    # compare: a matching REDCap row, or a new participant when those are in.
    def _pid(v):
        return None if pd.isna(v) else int(v)

    rc_keys = {
        (_pid(p), d, c)
        for p, d, c in zip(rc_df["record_id"], rc_df["tt_test_date"], rc_df["_cortex_py"])
    }
    rc_ids = {_pid(p) for p in rc_df["record_id"].dropna()}
    wanted = pd.Series(
        [
            _pid(pid) is not None and (
                (_pid(pid), d, c) in rc_keys
                or _blank_match(_pid(pid), d, c) is not None
                or (_pid(pid), d) in testing_matches
                or (include_new_ids and _pid(pid) not in rc_ids)
            )
            for pid, d, c in zip(py_snbr["ID"], py_snbr["date_iso"], py_snbr["cortex_py"])
        ],
        index=py_snbr.index,
        dtype=bool,
    )
    cycle_report = _attach_cycle_counts(py_snbr, wanted, mem_files, xlsx_index)
    wanted_keys = {
        (int(pid), d)
        for pid, d, w in zip(py_snbr["ID"], py_snbr["date_iso"], wanted)
        if w and pd.notna(pid) and d
    }
    testing_fields, testing_report = _visit_testing_fields(
        py_visits, wanted_keys, mem_files, xlsx_index,
    )
    testing_fields, not_in_dictionary = _restrict_to_dictionary(
        testing_fields, _form_fields(redcap_dict_csv, _TMS_TESTING_FORM),
    )
    testing_report["not_in_dictionary"] = not_in_dictionary
    if "tt_tp_protocol" in not_in_dictionary:
        # No TMS Testing form in this project: its missing options are moot.
        testing_report["unmapped"] = []
    testing_report["several_rows"] = testing_several
    testing_report["rows_written"] = 0
    testing_report["cells_filled"] = 0
    testing_report["cells_changed"] = 0
    testing_report["per_field"] = {}

    py_rc = to_redcap_dataframe(py_snbr)
    py_rc["_record_id"] = pd.to_numeric(
        py_rc["record_id"], errors="coerce"
    ).astype("Int64")
    py_rc["_date_iso"] = py_snbr["date_iso"].values
    py_rc["_cortex_py"] = py_snbr["cortex_py"].values

    # The cycle fields are new to the project, so a REDCap export taken before
    # they were added has no such columns: treat them as empty rather than
    # leaving them out of the diff.
    shared_tms_cols = [
        c for c in TMS_VALUE_COLS
        if c in py_rc.columns and (c in rc_df.columns or c in REDCAP_CYCLE_COLS)
    ]

    # Participant-ID filter: by default, only emit rows for IDs already
    # registered in REDCap. When ``include_new_ids`` is True the filter is
    # skipped and new participants flow through as additional import rows.
    known_ids = set(rc_df["record_id"].dropna().unique())
    py_ids_all = set(py_rc["_record_id"].dropna().unique())
    new_ids_detected = sorted(
        int(pid) for pid in (py_ids_all - known_ids) if pd.notna(pid)
    )
    if include_new_ids:
        skipped_new_ids: list[int] = []
    else:
        skipped_new_ids = new_ids_detected
        py_rc = py_rc[py_rc["_record_id"].isin(known_ids)].copy()

    # -- 3. Match and diff -----------------------------------------------------
    import_rows: list[dict] = []
    # Parallel list tracking the OLD REDCap value for each changed cell
    # (None for newly-filled cells). Used by the xlsx change report.
    old_value_rows: list[dict] = []
    stats = {
        "matched": 0,
        "rows_changed": 0,
        "cells_changed": 0,
        "cells_filled": 0,
        "per_column": {},
        "per_participant": [],
        "skipped_new_ids": skipped_new_ids,
        "new_ids_added": [],
        "skipped_targets": dropped_targets,
        "overwrite": overwrite,
        "include_new_ids": include_new_ids,
        "cycle_counts": cycle_report,
        "blank_cortex": blank_report,
        "tms_testing": testing_report,
    }

    for _, py_row in py_rc.iterrows():
        pid = py_row["_record_id"]
        py_date = py_row.get("_date_iso", "")
        py_cortex = py_row.get("_cortex_py", "")
        if pd.isna(pid) or not py_date or not py_cortex:
            continue

        mask = (
            (rc_df["record_id"] == pid)
            & (rc_df["tt_test_date"] == py_date)
            & (rc_df["_cortex_py"] == py_cortex)
        )
        rc_match = rc_df[mask]
        blank_hit = None
        if len(rc_match) == 0:
            blank_hit = _blank_match(int(pid), py_date, py_cortex)
            if blank_hit is not None:
                rc_match = rc_df.loc[[blank_hit[1]]]
        is_new_participant = int(pid) in new_ids_detected

        # The TMS Testing row: the visit's one REDCap row on this date.
        testing_idx = testing_matches.get((int(pid), py_date))
        testing_row = rc_df.loc[testing_idx] if testing_idx is not None else None
        if len(rc_match) > 0 and testing_idx is not None \
                and rc_match.index[0] != testing_idx:
            testing_row, testing_idx = None, None

        if len(rc_match) == 0 and testing_idx is None and not is_new_participant:
            continue

        if len(rc_match) > 0:
            stats["matched"] += 1
            rc_row = rc_match.iloc[0]
            event_name = rc_row["redcap_event_name"]
            existing_key = rc_row["_record_key"]
        elif testing_row is not None:
            # No TMS Values row for this cortex (or none at all), but the
            # visit's TMS Testing form can still be filled.
            rc_row = None
            event_name = testing_row["redcap_event_name"]
            existing_key = testing_row["_record_key"]
        else:
            # New participant — no existing REDCap row. Emit the parsed values
            # with an empty event_name so the user can fill it before import.
            rc_row = None
            event_name = ""
            existing_key = None
            if int(pid) not in stats["new_ids_added"]:
                stats["new_ids_added"].append(int(pid))

        changed: dict[str, float | int | str] = {}
        old_vals: dict[str, float | int | None] = {}
        derived = testing_fields.get((int(pid), py_date))
        if derived and (testing_row is not None or rc_row is None):
            tt_changed, tt_old = testing_changes(derived, testing_row, overwrite=overwrite)
            if tt_changed:
                testing_report["rows_written"] += 1
            for col, value in tt_changed.items():
                changed[col] = value
                old_vals[col] = tt_old[col]
                testing_report["per_field"][col] = (
                    testing_report["per_field"].get(col, 0) + 1
                )
                if tt_old[col] in (None, 0):      # blank, or an unticked box
                    testing_report["cells_filled"] += 1
                else:
                    testing_report["cells_changed"] += 1
        if blank_hit is not None and fill_cortex:
            changed[CORTEX_COL] = _PY_CORTEX_TO_RC[py_cortex]
            old_vals[CORTEX_COL] = None
            stats["per_column"][CORTEX_COL] = stats["per_column"].get(CORTEX_COL, 0) + 1
            stats["cells_filled"] += 1
        # The TMS Values diff needs a values row for this cortex, or a record
        # REDCap has never seen. A visit matched on its TMS Testing row alone
        # contributes nothing here.
        values_cols = shared_tms_cols if (rc_row is not None or is_new_participant) else []
        for col in values_cols:
            # Skip the completion gates here — they're set after the per-value
            # diff loop based on which protocols actually contributed values.
            if col in REDCAP_COMPLETION_COLS:
                continue
            py_val = py_row.get(col)
            rc_val = rc_row.get(col) if rc_row is not None else None
            py_has = _is_valid_number(py_val)
            rc_has = _is_valid_number(rc_val)
            is_radio_int = col in REDCAP_RADIO_INT_COLS

            def _format(v: float) -> float | int:
                return int(round(float(v))) if is_radio_int else round(float(v), 2)

            if py_has and rc_has:
                if overwrite and abs(float(py_val) - float(rc_val)) > TOLERANCE:
                    changed[col] = _format(py_val)
                    old_vals[col] = _format(rc_val)
                    stats["per_column"][col] = (
                        stats["per_column"].get(col, 0) + 1
                    )
                    stats["cells_changed"] += 1
            elif py_has and not rc_has:
                changed[col] = _format(py_val)
                old_vals[col] = None
                stats["per_column"][col] = (
                    stats["per_column"].get(col, 0) + 1
                )
                stats["cells_filled"] += 1

        # Auto-set completion gates for any protocol that contributed a value.
        # Without this REDCap branching logic hides the imported per-ISI/CSP
        # values until a user manually flips the gate.
        for gate_col, prefixes in REDCAP_COMPLETION_GATE_FOR_PREFIX.items():
            contributed = any(
                col != gate_col
                and col not in REDCAP_COMPLETION_COLS
                and any(col.startswith(p) for p in prefixes)
                for col in changed
            )
            if not contributed:
                continue
            # If the existing REDCap row already has the gate set to 1, skip.
            rc_gate = rc_row.get(gate_col) if rc_row is not None else None
            if _is_valid_number(rc_gate) and int(round(float(rc_gate))) == 1:
                continue
            changed[gate_col] = 1
            old_vals[gate_col] = (
                int(round(float(rc_gate))) if _is_valid_number(rc_gate) else None
            )
            stats["per_column"][gate_col] = (
                stats["per_column"].get(gate_col, 0) + 1
            )
            if old_vals[gate_col] is None:
                stats["cells_filled"] += 1
            else:
                stats["cells_changed"] += 1

        if changed:
            record_id = format_record_id(
                pid, is_new=is_new_participant, existing_key=existing_key,
            )
            row = {"record_id": record_id, "redcap_event_name": event_name}
            row.update(changed)
            import_rows.append(row)
            old_value_rows.append({
                "record_id": record_id,
                "redcap_event_name": event_name,
                **old_vals,
            })
            stats["rows_changed"] += 1

    # -- 4. Build DataFrame & deduplicate --------------------------------------
    cycle_warnings = (
        _cycle_count_warnings(cycle_report)
        + _blank_cortex_warnings(blank_report)
        + _testing_warnings(testing_report)
    )
    if not import_rows:
        empty = pd.DataFrame(columns=REQUIRED_KEY_COLS)
        warn_list: list[str] = list(cycle_warnings)
        if skipped_new_ids:
            warn_list.append(
                f"Skipped {len(skipped_new_ids)} new participant ID(s) "
                f"not yet in REDCap: {skipped_new_ids}"
            )
        stats["quality_checks"] = {
            "status": "PASS" if not warn_list else "WARNINGS",
            "warnings": warn_list,
        }
        return empty, Path(), stats

    import_df = pd.DataFrame(import_rows)

    # Merge duplicate (record_id, event) rows
    key = ["record_id", "redcap_event_name"]
    if import_df.duplicated(subset=key, keep=False).any():
        merged_rows = []
        for (pid, evt), group in import_df.groupby(key, sort=False):
            merged = {"record_id": pid, "redcap_event_name": evt}
            for col in import_df.columns:
                if col in key:
                    continue
                vals = group[col].dropna()
                if len(vals) > 0:
                    merged[col] = vals.iloc[0]
            merged_rows.append(merged)
        import_df = pd.DataFrame(merged_rows)

    # Final column ordering
    tms_present = [c for c in EXPORT_VALUE_COLS if c in import_df.columns]
    import_df = import_df[REQUIRED_KEY_COLS + tms_present]

    # Cast radio/integer columns to nullable Int64 so the CSV writes "1", not
    # "1.0" (REDCap rejects floats for radio fields).
    for col in (*REDCAP_RADIO_INT_COLS, CORTEX_COL, *TT_INT_COLS):
        if col in import_df.columns:
            import_df[col] = pd.to_numeric(
                import_df[col], errors="coerce"
            ).astype("Int64")

    # Per-participant summary
    for _, row in import_df.iterrows():
        n = sum(1 for c in tms_present if pd.notna(row.get(c)))
        stats["per_participant"].append({
            "record_id": int(row["record_id"]),
            "event": row["redcap_event_name"],
            "columns_changed": n,
        })

    # -- 5. Quality checks -----------------------------------------------------
    qc_warnings: list[str] = []

    # Validate against template
    template_bad = _validate_against_template(import_df, redcap_template_csv)
    if template_bad:
        qc_warnings.append(
            f"Columns not in import template: {', '.join(template_bad)}"
        )

    # Validate against dictionary
    dict_warns = _validate_against_dictionary(import_df, redcap_dict_csv)
    qc_warnings.extend(dict_warns)

    qc_warnings.extend(cycle_warnings)

    # Surface new-participant handling (informational, not a failure).
    if skipped_new_ids:
        qc_warnings.append(
            f"Skipped {len(skipped_new_ids)} new participant ID(s) "
            f"not yet in REDCap: {skipped_new_ids}"
        )
    if stats["new_ids_added"]:
        qc_warnings.append(
            f"Added {len(stats['new_ids_added'])} new participant ID(s) "
            f"with EMPTY redcap_event_name — fill in the event name before "
            f"import: {stats['new_ids_added']}"
        )

    # Check all event names are valid
    valid_events = set(rc_df["redcap_event_name"].dropna().unique())
    bad_events = [
        e for e in import_df["redcap_event_name"] if e not in valid_events
    ]
    if bad_events:
        qc_warnings.append(f"Unknown event names: {bad_events}")

    # Check no non-finite values (numeric columns only: the TMS Testing
    # notes and dates are text)
    numeric_present = [c for c in tms_present if c not in TT_EXPORT_COLS or c in TT_INT_COLS]
    all_vals = import_df[numeric_present].values.flatten()
    non_nan = all_vals[~pd.isna(all_vals)]
    non_finite = sum(1 for v in non_nan if not np.isfinite(float(v)))
    if non_finite:
        qc_warnings.append(f"{non_finite} non-finite values detected")

    stats["quality_checks"] = {
        "status": "PASS" if not qc_warnings else "WARNINGS",
        "warnings": qc_warnings,
    }

    # -- 6. Write output -------------------------------------------------------
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
    output_path = output_dir / f"{OUTPUT_STEM}_{timestamp}.csv"
    import_df.to_csv(output_path, index=False)

    # Optional: write a human-readable xlsx change report
    if xlsx_report_dir is not None and import_rows:
        xlsx_path = _write_change_report_xlsx(
            import_rows=import_rows,
            old_value_rows=old_value_rows,
            output_dir=Path(xlsx_report_dir),
            timestamp=timestamp,
        )
        stats["xlsx_report_path"] = str(xlsx_path)

    return import_df, output_path, stats
