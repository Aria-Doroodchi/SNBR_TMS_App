"""The REDCap **TMS Testing** form (``tt_*``) derived from a visit's recordings.

The TMS Values form (``processing.redcap_mapper``) carries the measured numbers,
one row per record, date and cortex. The TMS Testing form describes the whole
session once per visit: was it done, on which side(s) and muscle(s), with which
coil, which core protocols ran with how many cycles and which ISI menu, which
exploratory measures were tried, the Qtrac file names and the operator. The
coordinators have filled it by hand from the Qtrac screen; this module derives
the same fields from the ``.MEM`` files (``parser.protocol_facts``), the
DataFrame rows of the visit and, for the SICF cycle counts, the Qtrac Excel
export.

Two steps, both pure:

* :func:`build_testing_fields` — the visit's rows + per-file facts → the
  ``tt_*`` values the data supports, plus the things it could not map;
* :func:`testing_changes` — those values against the REDCap row → what to
  write, under the policy below.

Write policy (every rule the lab's choice, 2026-10-28):

* **Presence check boxes** (``tt_upper``, ``tt_lower``, ``tt_tp_protocol``,
  ``tt_em_protocol``) are only ever **ticked**. A protocol absent from the
  files on the share is not evidence it was not run (a file may be missing),
  so a tick the coordinator made is never removed; the QC script reports it.
* **Choice check boxes** (cycles 6/10, the ISI menus) and **radios** (coil, yes/no,
  RMT level and method) are filled when REDCap has nothing there (no option of
  the group ticked / a blank radio). Only in **overwrite** mode (the export's
  ``overwrite`` flag, off by default) are they corrected when the data says
  otherwise, the other options of a choice group then unticked.
* **Free text** (the QZD-file notes, ``tt_upper_oth``, the operator) is
  filled only when blank: a coordinator's note is never overwritten.
* **The localization block** (site / side / CMAP / another site) is derived
  only from the baseline-to-peak CMAP the operator writes into the ``.MEM``
  (``CMAP(baseline/peak)(mV) = n``, column ``CMAP_baseline_peak_mV``): one
  site per recording (muscle + side) that carries a value. With no such
  line nothing in the block is derived. ``testing_changes`` writes the
  block as a whole only when every one of its fields is blank; when the
  coordinator already entered sites, only the **CMAP** of the site with the
  same side (and muscle, when the site names one) is filled — when blank,
  or corrected in overwrite mode. A site never entered is never added.
* ``tt_done`` (was it *successfully* completed), the reasons, the ``_no``
  notes and ``tt_test_date`` (the match key) are never written.
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import datetime

import numpy as np
import pandas as pd

from parser.mem_parser import CSP_RMT_LEVELS, TSICI_ISIS, TSICF_ISIS, A_SICI_ISIS, ASICF_ISIS
from parser.protocol_facts import (
    CORE_MEASURES,
    EXPLORATORY_A_LICI,
    EXPLORATORY_A_SICI_VS_CS,
    EXPLORATORY_AB,
    EXPLORATORY_RMT_ONLY,
    EXPLORATORY_SRF,
    EXPLORATORY_T_LICI,
    EXPLORATORY_T_SICI_VS_CS,
)
from parser.mem_parser import CMAP_BP_COLUMN
from parser.recording_target import HAND_MUSCLES, MUSCLE_COLUMN, SIDE_COLUMN
from parser.xlsx_parser import acquisition_token

# ---------------------------------------------------------------------------
# The form
# ---------------------------------------------------------------------------

# Core protocols: tt_tp_protocol check-box code and the field prefix of its
# cycle / ISI / note trio.
CORE_PROTOCOL_CODE = {"T_SICI": 1, "T_SICF": 2, "A_SICI": 3, "A_SICF": 4, "CSP": 5}
CORE_PROTOCOL_PREFIX = {
    "T_SICI": "tt_tp_tsicip", "T_SICF": "tt_tp_tsicfp",
    "A_SICI": "tt_tp_asici", "A_SICF": "tt_tp_asicf",
}
CSP_NOTE_FIELD = "tt_tp_csp_note"

# Exploratory measures: tt_em_protocol code and field prefix.
EXPLORATORY_CODE = {
    EXPLORATORY_AB: 1, EXPLORATORY_T_SICI_VS_CS: 7, EXPLORATORY_A_SICI_VS_CS: 8,
    EXPLORATORY_T_LICI: 9, EXPLORATORY_A_LICI: 10, EXPLORATORY_SRF: 11,
    EXPLORATORY_RMT_ONLY: 12,
}
EXPLORATORY_PREFIX = {
    EXPLORATORY_AB: "tt_em_ab", EXPLORATORY_T_SICI_VS_CS: "tt_em_tsicip",
    EXPLORATORY_A_SICI_VS_CS: "tt_em_asici", EXPLORATORY_T_LICI: "tt_em_tlici",
    EXPLORATORY_A_LICI: "tt_em_alici", EXPLORATORY_RMT_ONLY: "tt_em_rmt",
}

# Coil radio on tms_testing (NOT the tms_values tms_coil codes).
TT_COIL_CODE = {"D70^2": 1, "D70": 2, "90mm": 3, "DCC": 4}
# RMT-only level radio (1 = 50 µV, 2 = 200 µV, 3 = 1000 µV) and method
# (1 = 4-2-1 tracking, 2 = Best PEST).
TT_RMT_LEVEL_CODE = {50: 1, 200: 2, 1000: 3}
TT_RMT_METHOD_TRACKING, TT_RMT_METHOD_PEST = 1, 2

# Cycle check box: 1 = 6 cycles, 2 = 10 cycles. The lab records a 10-cycle run
# cut short (7-9) as 6; anything else has no box.
CYCLE_CODE = {10: 2, 9: 1, 8: 1, 7: 1, 6: 1}
# ISI menu check boxes from the parser's *_isi_n classes.
# SICI: parser 2 (6 ISIs, 1-3.5) -> box 1, parser 3 (9 ISIs, 1-7) -> box 2;
# the 3-ISI short menu (parser 1) has no core box. Box 3 (up to 30 ms) is not
# recognised: the parser stops at 7 ms.
SICI_ISI_BOX = {2: 1, 3: 2}
# SICF: the four tms_values codes are the four boxes, in order.
SICF_ISI_BOX = {1: 1, 2: 2, 3: 3, 4: 4}
# vs-CS ISI boxes: 1 = 1 ms, 2 = 2.5 ms. AB test: 1 = 1 ms, 2 = 2.5 ms, 3 = 3 ms.
VS_CS_ISI_BOX = {1.0: 1, 2.5: 2}
AB_ISI_BOX = {1.0: 1, 2.5: 2, 3.0: 3}

MAX_SITES = 4

_PRESENCE_GROUPS = {
    "tt_upper": (1, 2, 3), "tt_lower": (1, 2, 3),
    "tt_tp_protocol": (1, 2, 3, 4, 5),
    "tt_em_protocol": tuple(range(1, 14)),
}
_CHOICE_GROUPS = {
    **{f"{p}_cycle": (1, 2) for p in CORE_PROTOCOL_PREFIX.values()},
    "tt_tp_tsicip_isis": (1, 2, 3), "tt_tp_asici_isis": (1, 2, 3),
    "tt_tp_tsicfp_isis": (1, 2, 3, 4), "tt_tp_asicf_isis": (1, 2, 3, 4),
    "tt_em_tsicip_isis": (1, 2), "tt_em_asici_isis": (1, 2),
    "tt_em_tlici_isis": (1, 2), "tt_em_alici_isis": (1, 2),
    "tt_em_ab_isis": (1, 2, 3),
}
_RADIO_FIELDS = (
    "tt_yn", "tt_upper_yn", "tt_lower_yn", "tt_upper_coil", "tt_lower_coil",
    "tt_em_yn", "tt_em_rmt", "tt_em_rmt_method",
)
_DATE_FIELDS = ("tt_date",)
_TEXT_FIELDS = (
    ("tt_upper_oth", "tt_lower_oth", "tt_test_ra", CSP_NOTE_FIELD)
    + tuple(f"{p}_note" for p in CORE_PROTOCOL_PREFIX.values())
    + tuple(f"{p}_note" for p in EXPLORATORY_PREFIX.values())
)
LOCALIZATION_FIELDS = tuple(
    f"tt_local_site{i}{suffix}"
    for i in range(1, MAX_SITES + 1)
    for suffix in ("", "_side", "_cmap", "_add")
    if not (i == MAX_SITES and suffix == "_add")
)
# The dictionary spells the per-site fields tt_local_site1 / tt_local_site_side1.
LOCALIZATION_FIELDS = tuple(
    re.sub(r"tt_local_site(\d)_(side|cmap|add)", r"tt_local_site_\2\1", f)
    for f in LOCALIZATION_FIELDS
)


def _checkbox(group: str, code: int) -> str:
    return f"{group}___{code}"


# Every tms_testing column the export may write, in form order.
TT_EXPORT_COLS: list[str] = (
    ["tt_yn", "tt_date", "tt_upper_yn"]
    + [_checkbox("tt_upper", c) for c in _PRESENCE_GROUPS["tt_upper"]]
    + ["tt_upper_oth", "tt_upper_coil", "tt_lower_yn"]
    + [_checkbox("tt_lower", c) for c in _PRESENCE_GROUPS["tt_lower"]]
    + ["tt_lower_oth", "tt_lower_coil"]
    + list(LOCALIZATION_FIELDS)
    + [_checkbox("tt_tp_protocol", c) for c in _PRESENCE_GROUPS["tt_tp_protocol"]]
)
for _measure in ("T_SICI", "T_SICF", "A_SICI", "A_SICF"):
    _p = CORE_PROTOCOL_PREFIX[_measure]
    TT_EXPORT_COLS += [_checkbox(f"{_p}_cycle", c) for c in _CHOICE_GROUPS[f"{_p}_cycle"]]
    TT_EXPORT_COLS += [_checkbox(f"{_p}_isis", c) for c in _CHOICE_GROUPS[f"{_p}_isis"]]
    TT_EXPORT_COLS.append(f"{_p}_note")
TT_EXPORT_COLS += [CSP_NOTE_FIELD, "tt_em_yn"]
TT_EXPORT_COLS += [_checkbox("tt_em_protocol", c) for c in _PRESENCE_GROUPS["tt_em_protocol"]]
for _name in (EXPLORATORY_AB, EXPLORATORY_T_SICI_VS_CS, EXPLORATORY_A_SICI_VS_CS,
              EXPLORATORY_T_LICI, EXPLORATORY_A_LICI):
    _p = EXPLORATORY_PREFIX[_name]
    TT_EXPORT_COLS += [_checkbox(f"{_p}_isis", c) for c in _CHOICE_GROUPS[f"{_p}_isis"]]
    TT_EXPORT_COLS.append(f"{_p}_note")
TT_EXPORT_COLS += ["tt_em_rmt", "tt_em_rmt_method", "tt_em_rmt_note", "tt_test_ra"]

# Columns that hold integer codes (REDCap rejects "1.0" for a radio / check box).
TT_INT_COLS: tuple[str, ...] = tuple(
    c for c in TT_EXPORT_COLS
    if "___" in c or c in _RADIO_FIELDS
    or re.match(r"tt_local_site_(side|add)\d$", c)
)
TT_TEXT_COLS: tuple[str, ...] = tuple(
    c for c in TT_EXPORT_COLS if c not in TT_INT_COLS and c not in _DATE_FIELDS
)
# A check box column's group name, e.g. "tt_tp_protocol___3" -> "tt_tp_protocol".
_GROUP_OF = {c: c.split("___")[0] for c in TT_EXPORT_COLS if "___" in c}


# ---------------------------------------------------------------------------
# Step 1: the visit's rows + facts -> tt_* values
# ---------------------------------------------------------------------------

_LEGACY_TOKEN = re.compile(r"([A-Z]{3,4}\d{5}[A-Z])$")


def file_token(name) -> str | None:
    """The Qtrac acquisition token of *name*, accepting the pre-2023 spelling.

    ``acquisition_token`` wants ``TP3C60818B`` (protocol letters, version
    digit, ``C``, date, suffix); the older exports are ``TMSC21115A``.
    """
    token = acquisition_token(name)
    if token:
        return token
    match = _LEGACY_TOKEN.search(str(name).rsplit(".", 1)[0].strip().upper())
    return match.group(1) if match else None


def _iso_date(value) -> str | None:
    try:
        return datetime.strptime(str(value).strip(), "%d/%m/%Y").strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        return None


def _clean(value) -> str | None:
    if value is None or (isinstance(value, float) and np.isnan(value)):
        return None
    text = str(value).strip()
    return text or None


def _rows_have(rows: pd.DataFrame, columns: list[str]) -> bool:
    present = [c for c in columns if c in rows.columns]
    return bool(present) and bool(rows[present].notna().any().any())


_MEASURE_COLUMNS = {
    "T_SICI": [f"T_SICI_{i}" for i in TSICI_ISIS],
    "T_SICF": [f"T_SICF_{i}" for i in TSICF_ISIS],
    "A_SICI": [f"A_SICI_{i}" for i in A_SICI_ISIS],
    "A_SICF": [f"A_SICF_{i}" for i in ASICF_ISIS],
    "CSP": [f"CSP_{level}" for level in CSP_RMT_LEVELS],
}
_ISI_CLASS_COLUMN = {
    "T_SICI": "T_SICI_isi_n", "T_SICF": "T_SICF_isi_n",
    "A_SICI": "A_SICI_isi_n", "A_SICF": "A_SICF_isi_n",
}


def _most_common(values) -> str | None:
    tally = Counter(v for v in values if v)
    return max(tally, key=lambda v: (tally[v], v)) if tally else None


def _join_tokens(tokens) -> str | None:
    seen: list[str] = []
    for t in tokens:
        if t and t not in seen:
            seen.append(t)
    return ", ".join(seen) if seen else None


def build_testing_fields(
    rows: pd.DataFrame,
    facts: list[dict] | None = None,
    xlsx_cycles: dict[str, int] | None = None,
) -> tuple[dict, list[str]]:
    """``(tt_* values, unmapped)`` for one visit.

    *rows* are every DataFrame row of the visit (all recordings, both cortices,
    peripheral ones too), *facts* the :func:`parser.protocol_facts.protocol_facts`
    of its source files (``None`` when no MEM folder is available: the core
    protocols are then read from the rows' values and no note, cycle,
    exploratory measure or operator can be given), *xlsx_cycles* the
    ``{"T_SICF": n, "A_SICF": n}`` counts from the Qtrac Excel export.

    *unmapped* names what the data showed but the form cannot hold (a 3-ISI
    SICI run, a 4-cycle run, a coil the radio lacks), for the run summary.
    The localization block is not derived (module docstring).
    """
    facts = facts or []
    xlsx_cycles = xlsx_cycles or {}
    out: dict = {}
    unmapped: list[str] = []

    dates = {_iso_date(d) for d in rows["Date"]} - {None} if "Date" in rows.columns else set()
    out["tt_yn"] = 1
    if len(dates) == 1:
        out["tt_date"] = next(iter(dates))

    # -- tested site & side ------------------------------------------------
    cortex = rows["Stimulated_cortex"] if "Stimulated_cortex" in rows.columns else pd.Series(dtype=object)
    muscles = rows[MUSCLE_COLUMN] if MUSCLE_COLUMN in rows.columns else pd.Series(dtype=object)
    coils = rows["TMS_coil"] if "TMS_coil" in rows.columns else pd.Series(dtype=object)

    upper_coils: list[str] = []
    lower_coils: list[str] = []
    for idx in rows.index:
        cx = _clean(cortex.get(idx))
        muscle = _clean(muscles.get(idx))
        coil = _clean(coils.get(idx))
        if cx not in ("L", "R") or muscle is None:
            continue
        if muscle in HAND_MUSCLES:
            out["tt_upper_yn"] = 1
            if muscle == "FDI":
                out[_checkbox("tt_upper", 1 if cx == "L" else 2)] = 1
            else:
                out[_checkbox("tt_upper", 3)] = 1
                out.setdefault("tt_upper_oth", muscle)
            upper_coils.append(coil)
        elif muscle == "TA":
            out["tt_lower_yn"] = 1
            out[_checkbox("tt_lower", 1 if cx == "L" else 2)] = 1
            lower_coils.append(coil)
    for field, found in (("tt_upper_coil", upper_coils), ("tt_lower_coil", lower_coils)):
        coil = _most_common(found)
        if coil is None:
            continue
        if coil in TT_COIL_CODE:
            out[field] = TT_COIL_CODE[coil]
        else:
            unmapped.append(f"coil {coil!r} has no {field} option")

    # -- localization: the CMAP written into the .MEM ----------------------
    sites = _cmap_sites(rows)
    if len(sites) > MAX_SITES:
        unmapped.append(
            f"{len(sites)} recordings carry a CMAP; the form holds {MAX_SITES}"
        )
    sites = sites[:MAX_SITES]
    for i, (muscle, side, value) in enumerate(sites, start=1):
        if muscle:
            out[f"tt_local_site{i}"] = muscle
        if side in SIDE_CODE:
            out[f"tt_local_site_side{i}"] = SIDE_CODE[side]
        out[f"tt_local_site_cmap{i}"] = format_cmap(value)
        if i < MAX_SITES:
            out[f"tt_local_site_add{i}"] = 1 if i < len(sites) else 0

    # -- core protocols ------------------------------------------------------
    ran: dict[str, list[str]] = {m: [] for m in CORE_MEASURES}
    cycles: dict[str, set[int]] = {m: set() for m in CORE_MEASURES}
    for fact in facts:
        for measure in fact.get("core", ()):
            ran[measure].append(fact.get("token"))
        for measure, n in (fact.get("cycles") or {}).items():
            cycles[measure].add(int(n))
    for measure, n in xlsx_cycles.items():
        if measure in cycles:
            cycles[measure].add(int(n))
    visit_tokens = [file_token(n) for n in _source_names(rows)]
    for measure in CORE_MEASURES:
        if not ran[measure] and _rows_have(rows, _MEASURE_COLUMNS[measure]):
            ran[measure].append(None)      # the rows hold values; file unknown
    for measure in CORE_MEASURES:
        if not ran[measure]:
            continue
        out[_checkbox("tt_tp_protocol", CORE_PROTOCOL_CODE[measure])] = 1
        tokens = [t for t in ran[measure] if t]
        if not tokens and measure == "CSP" and facts:
            tokens = visit_tokens  # the CSP folder's file is not in source_file
        note_field = CSP_NOTE_FIELD if measure == "CSP" else f"{CORE_PROTOCOL_PREFIX[measure]}_note"
        note = _join_tokens(tokens)
        if note:
            out[note_field] = note
        if measure == "CSP":
            continue
        prefix = CORE_PROTOCOL_PREFIX[measure]
        for n in sorted(cycles[measure]):
            box = CYCLE_CODE.get(n)
            if box is None:
                unmapped.append(f"{measure.replace('_', '-')} {n} cycles has no box")
            else:
                out[_checkbox(f"{prefix}_cycle", box)] = 1
        isi_col = _ISI_CLASS_COLUMN[measure]
        classes = set()
        if isi_col in rows.columns:
            classes = {int(v) for v in rows[isi_col].dropna()}
        box_of = SICI_ISI_BOX if measure in ("T_SICI", "A_SICI") else SICF_ISI_BOX
        for cls in sorted(classes):
            box = box_of.get(cls)
            if box is None:
                unmapped.append(f"{measure.replace('_', '-')} ISI menu {cls} has no box")
            else:
                out[_checkbox(f"{prefix}_isis", box)] = 1

    # -- exploratory measures ------------------------------------------------
    rmt_only: list[dict] = []
    for fact in facts:
        for name, detail in (fact.get("exploratory") or {}).items():
            code = EXPLORATORY_CODE.get(name)
            if code is None:
                continue
            out["tt_em_yn"] = 1
            out[_checkbox("tt_em_protocol", code)] = 1
            prefix = EXPLORATORY_PREFIX.get(name)
            if prefix is None:
                continue                       # SRF has no note or ISI field
            note = _join_tokens([fact.get("token")])
            if note and name != EXPLORATORY_RMT_ONLY:
                out[f"{prefix}_note"] = _join_tokens(
                    [out.get(f"{prefix}_note"), note]
                )
            if name in (EXPLORATORY_T_SICI_VS_CS, EXPLORATORY_A_SICI_VS_CS):
                box = VS_CS_ISI_BOX.get(detail) if isinstance(detail, float) else None
                if box is not None:
                    out[_checkbox(f"{prefix}_isis", box)] = 1
            elif name in (EXPLORATORY_T_LICI, EXPLORATORY_A_LICI):
                isis = [float(v) for v in (detail or [])]
                if isis:
                    fine = any(v % 50 for v in isis)
                    out[_checkbox(f"{prefix}_isis", 2 if fine else 1)] = 1
            elif name == EXPLORATORY_AB:
                for isi in detail or []:
                    box = AB_ISI_BOX.get(float(isi))
                    if box is not None:
                        out[_checkbox(f"{prefix}_isis", box)] = 1
            elif name == EXPLORATORY_RMT_ONLY:
                rmt_only.append(fact)
    if rmt_only:
        levels = sorted(set().union(*(f.get("rmt") or set() for f in rmt_only)))
        if levels:
            out["tt_em_rmt"] = TT_RMT_LEVEL_CODE[levels[0]]
        out["tt_em_rmt_method"] = (
            TT_RMT_METHOD_PEST if any(f.get("awiszus") for f in rmt_only)
            else TT_RMT_METHOD_TRACKING
        )
        note = _join_tokens(f.get("token") for f in rmt_only)
        if note:
            out["tt_em_rmt_note"] = note

    # -- operator ------------------------------------------------------------
    operator = _most_common(f.get("operator") for f in facts)
    if operator:
        out["tt_test_ra"] = operator

    return out, unmapped


# Side radio of the localization block.
SIDE_CODE = {"L": 1, "R": 2}
_CONTRALATERAL = {"L": "R", "R": "L"}


def format_cmap(value) -> str:
    """A CMAP amplitude as the coordinators type it: ``8.2``, ``10``, ``0.15``."""
    return f"{round(float(value), 2):g}"


def _cmap_sites(rows: pd.DataFrame) -> list[tuple[str | None, str | None, float]]:
    """``(muscle, side, CMAP mV)`` per recording of the visit holding a CMAP.

    The side is the recorded side, else the side contralateral to the
    stimulated cortex. One entry per muscle + side, the first value kept,
    in file order.
    """
    if CMAP_BP_COLUMN not in rows.columns:
        return []
    ordered = rows.sort_values("source_file", na_position="last") if "source_file" in rows.columns else rows
    sites: list[tuple[str | None, str | None, float]] = []
    seen: set = set()
    for _, row in ordered.iterrows():
        value = pd.to_numeric(row.get(CMAP_BP_COLUMN), errors="coerce")
        if pd.isna(value):
            continue
        muscle = _clean(row.get(MUSCLE_COLUMN))
        muscle = muscle.upper() if muscle else None
        side = _clean(row.get(SIDE_COLUMN))
        side = side.upper()[:1] if side else None
        if side not in SIDE_CODE:
            side = _CONTRALATERAL.get(_clean(row.get("Stimulated_cortex")) or "")
        key = (muscle, side)
        if key in seen:
            continue
        seen.add(key)
        sites.append((muscle, side, float(value)))
    return sites


def _source_names(rows: pd.DataFrame) -> list[str]:
    names: list[str] = []
    if "source_file" not in rows.columns:
        return names
    for cell in rows["source_file"]:
        if _clean(cell) is None:
            continue
        for name in str(cell).split(";"):
            name = name.strip()
            if name and name not in names:
                names.append(name)
    return names


# ---------------------------------------------------------------------------
# Step 2: tt_* values against the REDCap row -> what to write
# ---------------------------------------------------------------------------

def _rc_blank(value) -> bool:
    return _clean(value) is None


def _rc_int(value) -> int | None:
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return None


def _kind(field: str) -> str:
    group = _GROUP_OF.get(field)
    if group in _PRESENCE_GROUPS:
        return "presence"
    if group in _CHOICE_GROUPS:
        return "choice"
    if field in _RADIO_FIELDS or re.match(r"tt_local_site_(side|add)\d$", field):
        return "radio"
    if field in _DATE_FIELDS:
        return "date"
    return "text"


def testing_changes(derived: dict, rc_row, *, overwrite: bool = False) -> tuple[dict, dict]:
    """``(changed, old_values)`` for one REDCap row under the module's policy.

    *rc_row* is the REDCap export row (a mapping) or ``None`` for a record
    REDCap has never seen, in which case everything derived is written.

    With *overwrite* False (the default, the lab's choice of 2026-10-28) only
    what REDCap left empty is written: a blank text, date or radio; a choice
    group with no option ticked; a presence box still at 0. Nothing a person
    entered is changed or unticked. With *overwrite* True the choice boxes,
    radios and dates are corrected to what the files say and the other
    options of a choice group come off; text is still filled only when
    blank and presence boxes are still only ticked.
    """
    changed: dict = {}
    old: dict = {}

    def get(field):
        if rc_row is None:
            return None
        try:
            return rc_row[field]
        except (KeyError, IndexError):
            return None

    localization_in_use = rc_row is not None and any(
        not _rc_blank(get(f)) for f in LOCALIZATION_FIELDS
    )
    # A choice group someone already answered (any option ticked) is left
    # alone in fill-only mode.
    answered_groups = {
        group for group, codes in _CHOICE_GROUPS.items()
        if any(_rc_int(get(_checkbox(group, c))) == 1 for c in codes)
    }
    if localization_in_use:
        _fill_site_cmaps(derived, get, changed, old, overwrite)
    for field, value in derived.items():
        if field in LOCALIZATION_FIELDS and localization_in_use:
            continue
        kind = _kind(field)
        current = get(field)
        if kind == "text":
            if _rc_blank(current):
                changed[field] = value
                old[field] = None
        elif kind == "presence":
            if _rc_int(current) != int(value):
                changed[field] = int(value)
                old[field] = _rc_int(current)
        elif kind == "choice":
            if not overwrite and _GROUP_OF[field] in answered_groups:
                continue
            if _rc_int(current) != int(value):
                changed[field] = int(value)
                old[field] = _rc_int(current)
        elif kind == "radio":
            if _rc_blank(current) or (overwrite and _rc_int(current) != int(value)):
                changed[field] = int(value)
                old[field] = _rc_int(current)
        elif kind == "date":
            if _rc_blank(current) or (overwrite and _clean(current) != value):
                changed[field] = value
                old[field] = _clean(current)
    if not overwrite:
        return changed, old
    # A choice group is exclusive in practice: when the data ticks one option,
    # the options it does not support come off.
    for group, codes in _CHOICE_GROUPS.items():
        ticked = {c for c in codes if derived.get(_checkbox(group, c)) == 1}
        if not ticked:
            continue
        for code in codes:
            field = _checkbox(group, code)
            if code not in ticked and _rc_int(get(field)) == 1:
                changed[field] = 0
                old[field] = 1
    return changed, old


def _fill_site_cmaps(derived: dict, get, changed: dict, old: dict, overwrite: bool) -> None:
    """Put each derived CMAP on the coordinator's site with the same side.

    Used when REDCap's localization block is already filled in. A site
    matches on its side radio; when the site's text names a muscle it must
    be the recording's muscle too. The CMAP is written when the site's is
    blank, or (overwrite) when it differs by more than 0.01 mV.
    """
    used: set[int] = set()
    for i in range(1, MAX_SITES + 1):
        cmap = derived.get(f"tt_local_site_cmap{i}")
        side = derived.get(f"tt_local_site_side{i}")
        if cmap is None or side is None:
            continue
        muscle = (derived.get(f"tt_local_site{i}") or "").upper()
        best = None
        for j in range(1, MAX_SITES + 1):
            if j in used or _rc_int(get(f"tt_local_site_side{j}")) != int(side):
                continue
            text = (_clean(get(f"tt_local_site{j}")) or "").upper()
            names_muscle = bool(re.search(r"\b(FDI|APB|ADM|TA)\b", text))
            if muscle and names_muscle and not re.search(rf"\b{re.escape(muscle)}\b", text):
                continue
            best = j
            break
        if best is None:
            continue
        used.add(best)
        field = f"tt_local_site_cmap{best}"
        current = _clean(get(field))
        if current is None:
            changed[field] = cmap
            old[field] = None
        elif overwrite:
            try:
                differs = abs(float(current.replace(",", ".")) - float(cmap)) > 0.01
            except ValueError:
                differs = True
            if differs:
                changed[field] = cmap
                old[field] = current
