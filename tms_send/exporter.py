"""Build and publish a de-identified TMS result bundle for one visit.

Ported from the outreach repo's standalone exporter (``tms_export/exporter.py``, retired) so that
SNBR_TMS_App builds the bundles itself. Differences: the analysis modules come from this app in-process
(``tms_send._v2``), the manifest's ``generator`` names SNBR_TMS_App (version, commit and the archive CSV
file name, see :func:`generator_text`), the manifest carries ``data_hash`` (:func:`visit_data_hash`, as
``"<HASH_SPEC>:<sha256>"``), the free-text allow-lists and stricter study matching below, the app's
exclusions (``tms_send.exclusions``), and the logger is ``tms_send.exporter``.
The bundle contract (folder names, ``.partial`` build then rename, ``manifest.json`` last,
``BUNDLE_FORMAT``, every manifest key) is the one ``snbr_core/tms_results.py`` reads on the clinic side.

Pipeline (see the outreach repo's docs/VISUALIZATION_PLAN.md, "Bundle format")::

    archive DataFrame --prepare_frame--> de-identified frame
        --build_slides--> 4 matplotlib figures (V2's own plotting code)
        --export_bundle--> <outbox>/.<bundle>.partial/  (PNGs, report.pdf, manifest.json LAST)
                            then one atomic rename to <outbox>/<bundle>/

De-identification is by construction, then audited:
  * only V2's known archive columns are kept (unknown columns such as a stray name column are dropped);
  * the participant's ``source_file`` names (which V2 prints in a legend when a visit has several
    recordings, and which can carry initials) are replaced by neutral "recording N" labels, and the
    other participants' names (cohort data; V2 does not draw them today) by "Cohort recording N";
  * titles use only the study ID and the visit date. The ID is shown in full, as the clinic writes
    it: "AA-CNP-001" for a clinic ID, "AA-SNBR-195" for an SNBR ID (display only: the bundle folder
    ("CNP-001_20261120") and the manifest keep the "<study>-<number>" form that
    ``snbr_core.tms_results`` matches on);
  * the PDF cover is our own (study ID + visit date) instead of V2's summary page, which lists every
    visit date, age and sex;
  * the other free-text cells V2 can draw (the ``Muscle`` header, the stimulated cortex / recorded side
    from ``Stim/record``, the CMAP table's ``nerve_site`` / ``muscle`` cells) are allow-listed: a value
    made only of known words (muscles, nerves, sites, sides) is kept, anything else becomes "Other"
    (:func:`safe_muscle`, :func:`safe_side`, :func:`safe_nerve_site`);
  * every text drawn on every figure and the manifest are checked for long digit runs (MRN/health card,
    also grouped as ``123 456 789`` / ``12345-6789``, or after an MRN/HCN/OHIP keyword) and for any
    caller-supplied forbidden terms before anything is written to the outbox.

Rows of a visit are the rows whose ``Study`` cell matches the visit's study (:func:`study_matches`: exact,
or with the clinic's "AA"/"AA-" prefix; a blank cell is the default study SNBR). The number alone never
selects rows: another study's participant with the same number is never sent under this one's ID.

Python 3.10 compatible.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import os
import re
import shutil
import time
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, List, Optional, Sequence, Tuple

import pandas as pd

from . import ARCHIVE_FILE_PREFIX, DEFAULT_STUDIES as _DEFAULT_STUDIES, __version__
from ._v2 import V2, app_commit, load_v2

log = logging.getLogger("tms_send.exporter")

APP_NAME = "SNBR_TMS_App"

SCHEMA = 1
DEFAULT_STUDY = "SNBR"
# Slide 4 compares every visit with this study's ALS and healthy-control cohorts. V2 narrows the cohort
# to the participant's own study and pools *all* studies when that study has no controls (the clinic
# study CNP has none), and parts of its cohort code identify participants by number alone, so the
# exporter hands V2 a frame of reference rows only, for every visit (docs/EXPORTER_CNP_COHORT_PLAN.md,
# docs/SNBR_COHORT_AND_DARK_MODE_PLAN.md).
COHORT_REFERENCE_STUDY = "SNBR"
COHORT_ALL_STUDIES = "all studies"            # manifest "cohort" when V2 had to pool every study
_V2_POOLED_LABEL = "All studies"              # V2's cohort label when its study restriction falls back
_TEMP_ID_OFFSET = 7919                        # temporary participant number = max(ID) + this
ALL_STUDIES_CAPTION = ("Compared with all studies pooled: the archive has no usable SNBR ALS and "
                       "control rows for this measure.")
# Studies exported when the settings do not say: SNBR and the clinic's own IDs (AA-CNP-NNN, which V2
# stores as Study "CNP"); every clinic TMS patient is tested under a clinic ID (docs/MASTER_LOG_PLAN.md).
DEFAULT_STUDIES = ("SNBR", "CNP")
DPI = 170                       # PNG resolution (plan: 150-200)
NO_DATA_MESSAGE = "No data recorded for this visit."
MEM_ONLY_CAPTION = "No CMAP table this visit; value from the MEM."
# What a bundle contains. Raise it when bundles gain something fellows should see for visits that were
# already exported: the automatic exporter then re-exports, once, every visit the change affects
# (auto.py, ``needs_format_upgrade``). 2 = MEM CMAP (baseline/peak) on the cover, manifest and slide 1.
BUNDLE_FORMAT = 2
FAILED_CAPTION = "Plot could not be generated."
#: A measure of the visit's own participant that is blank because a user excluded it (Exclusion page,
#: ``core.user_settings.KEY_EXCLUDED_MEASUREMENTS``), not because nothing was recorded.
EXCLUDED_MESSAGE = "Excluded from analysis."
#: Participant numbers have at most this many digits; a longer "number" may be an MRN and never
#: becomes a bundle name.
MAX_PARTICIPANT_DIGITS = 4
#: What an unrecognised free-text value (muscle, side, nerve/site) is shown as.
OTHER = "Other"
FAILED_MESSAGE = "This plot could not be generated (see the exporter log on the TMS computer)."

BUNDLE_NAME_RE = re.compile(r"^(?P<study>[A-Z]+)-(?P<num>\d+)_(?P<date>\d{8})(?:_v(?P<ver>\d+))?$")

# (file name, section key, slide title, caption when there is no V2 caption)
SLIDE_SPECS = (
    ("slide_01_cmap.png", "cmap_table", "CMAP"),
    ("slide_02_munix.png", "munix_table", "MUNIX"),
    ("slide_03_tsici_profile.png", "profile__t_sici", "T-SICI profile"),
    ("slide_04_tsici_cohort.png", "t_sici_overall", "T-SICI vs SNBR ALS and healthy-control cohorts"),
)
PDF_NAME = "report.pdf"
MANIFEST_NAME = "manifest.json"

# Only these keys / characters of the CMAP and MUNIX JSON rows are ever drawn.
_CMAP_NUMERIC = ("latency_ms", "amplitude_mv")
_MUNIX_NUMERIC = ("num_sip", "a", "alpha", "munix", "musix")
_SAFE_TEXT = re.compile(r"[^A-Za-z0-9 /\-+().,&]")

# Text that looks like an MRN / health-card number. A run of 7+ digits blocks unless it is the
# fraction of a decimal number (``12.3456789``); "MRN.1234567" or "Smith,1234567" still block.
_LONG_DIGITS = re.compile(r"(?<!\d[.,])(?<!\d)\d{7,}(?!\d)")
_HEALTH_CARD = re.compile(r"\b\d{4}[- ]\d{3}[- ]\d{3}\b")
# Digit groups joined by single spaces / hyphens ("123 456 789", "12345-6789", "ABCD 1234 5678"): 7 or
# more digits in all block, unless the whole group is a date (2026-11-20, 20-11-2026).
_DIGIT_GROUPS = re.compile(r"(?<![\d.,])\d+(?:[ \-]\d+)+(?![\d])")
_DATE_GROUP = re.compile(r"\d{4}-\d{1,2}-\d{1,2}|\d{1,2}-\d{1,2}-\d{4}")
# An identifier keyword followed by digits ("MRN 123456", "OHIP: 1234", "hcn#12").
_ID_KEYWORD = re.compile(r"(?i)(?<![A-Za-z])(?:MRN|HCN|OHIP)(?![A-Za-z])[\s:#.,_\-]*\d")


class ExportError(Exception):
    """A bundle could not be produced."""


class VisitNotFound(ExportError):
    """The archive has no rows for that participant and visit date."""


class IdentityLeak(ExportError):
    """Something that looks like identity was about to be written into a bundle."""


class OutboxUnavailable(ExportError):
    """The outbox folder is not there (OneDrive signed out, drive gone): an environment problem, not a
    problem with the visit."""


def error_location(exc: BaseException) -> str:
    """Where *exc* was raised, without its message (which may carry a cell value):
    ``"ValueError at exporter.py:123 in build_slides"``."""
    import traceback

    where = ""
    try:
        frames = traceback.extract_tb(exc.__traceback__)
        if frames:
            last = frames[-1]
            where = f" at {Path(last.filename).name}:{last.lineno} in {last.name}"
    except Exception:                                    # noqa: BLE001
        where = ""
    return f"{exc.__class__.__name__}{where}"


# ----------------------------------------------------------------------------- ids and dates

def parse_participant(participant_id, default_study: str = DEFAULT_STUDY) -> Tuple[str, int]:
    """``"SNBR-195"`` / ``"snbr 195"`` / ``195`` / ``195.0`` -> ``("SNBR", 195)``.

    The clinic's own IDs carry an "AA-" prefix that V2 drops when it reads a .MEM file
    ("AA-CNP-012" is stored as Study "CNP", ID 12), so ``"AA-CNP-012"`` -> ``("CNP", 12)`` and
    ``"AA-SNBR-235"`` -> ``("SNBR", 235)``; "AASNBR-68" (no separator) keeps its study as typed.
    """
    if isinstance(participant_id, (int, float)) and not isinstance(participant_id, bool):
        return default_study, int(participant_id)
    text = " ".join(str(participant_id or "").upper().split())
    m = re.fullmatch(r"(?:AA[\s_\-]+(?=[A-Z]))?(?:([A-Z]+)[\s_\-]*)?(\d+)(?:\.0+)?", text)
    if not m:
        raise ValueError(f"Cannot read a study ID from {participant_id!r} (expected e.g. SNBR-195)")
    return (m.group(1) or default_study), int(m.group(2))


def parse_visit_date(value) -> dt.date:
    """Accepts a date, a datetime, ``YYYY-MM-DD`` or ``DD/MM/YYYY``."""
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    text = str(value or "").strip()
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%d/%m/%Y"):
        try:
            return dt.datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Cannot read a visit date from {value!r} (expected YYYY-MM-DD)")


def label_for(study: str, number: int) -> str:
    return f"{study}-{number:03d}"


# Studies whose IDs the clinic writes with the "AA-" prefix (V2 cannot hold it, see parse_participant).
_AA_STUDIES = ("CNP", "SNBR")


def display_label(study: str, number: int) -> str:
    """The ID as people read it: ``AA-CNP-001`` / ``AA-SNBR-195`` (other studies: ``CTMS-042``).
    Only for text drawn in the report; names, folders and the manifest use :func:`label_for`."""
    label = label_for(study, number)
    return f"AA-{label}" if study in _AA_STUDIES else label


def valid_participant_number(number) -> bool:
    """A participant number a bundle may carry: 0 .. 9999 (MAX_PARTICIPANT_DIGITS digits). A longer one
    may be an MRN typed into the ID field."""
    try:
        return 0 <= int(number) < 10 ** MAX_PARTICIPANT_DIGITS
    except (TypeError, ValueError, OverflowError):
        return False


def bundle_base_name(study: str, number: int, day: dt.date) -> str:
    """``SNBR-195_20261120`` (the number is zero-padded to 3 digits like V2's labels). Raises ExportError
    for a number with more than MAX_PARTICIPANT_DIGITS digits."""
    if not valid_participant_number(number):
        raise ExportError("the participant number is too long to be a study number; not exported")
    return f"{label_for(study, number)}_{day:%Y%m%d}"


def bundle_name(base: str, version: int) -> str:
    return base if version <= 1 else f"{base}_v{version}"


def _study_token(raw) -> str:
    text = "" if raw is None else str(raw).strip().upper()
    return "" if text in ("NAN", "NONE", "NA", "<NA>") else text


def _study_compact(text: str) -> str:
    """Upper case without separators: "AA-SNBR" -> "AASNBR", "snbr " -> "SNBR"."""
    return re.sub(r"[^A-Z0-9]", "", str(text or "").upper())


def study_matches(raw, study: str) -> bool:
    """Whether an archive ``Study`` cell belongs to *study*.

    The archive's Study column is untidy ("SNBR", "AASNBR", blank for old rows). A blank means the
    default study (V2 treats all historical data as SNBR). Otherwise the cell must be the study itself,
    or the study with the clinic's "AA" / "AA-" prefix ("AASNBR", "AA-CNP"); separators and case are
    ignored. Nothing else matches: "XSNBR" or "NIALS" is never SNBR.
    """
    tok = _study_token(raw)
    if not tok:
        return _study_compact(study) == DEFAULT_STUDY
    cell, wanted = _study_compact(tok), _study_compact(study)
    return bool(wanted) and (cell == wanted or cell == "AA" + wanted)


def canonical_study(raw) -> str:
    """The study a ``Study`` cell stands for, as study matching reads it: blank -> DEFAULT_STUDY, the
    "AA" prefix dropped for the clinic's own studies ("AASNBR" -> "SNBR", "AA-CNP" -> "CNP"), other
    cells upper case without separators. Used to count participants."""
    tok = _study_token(raw)
    if not tok:
        return DEFAULT_STUDY
    cell = _study_compact(tok)
    if cell.startswith("AA") and cell[2:] in _DEFAULT_STUDIES:
        return cell[2:]
    return cell


def study_mask(df: pd.DataFrame, study: str) -> pd.Series:
    """Rows of *df* whose Study cell matches *study* (no Study column: every cell is blank)."""
    if "Study" not in df.columns:
        return pd.Series(_study_compact(study) == DEFAULT_STUDY, index=df.index, dtype=bool)
    return df["Study"].map(lambda v: study_matches(v, study)).astype(bool)


# ----------------------------------------------------------------------------- frame handling

def _numeric_ids(df: pd.DataFrame) -> pd.Series:
    return pd.to_numeric(df["ID"], errors="coerce")


def _normalised_dates(df: pd.DataFrame) -> pd.Series:
    """The ``Date`` column as ``DD/MM/YYYY`` text (unparseable cells left as they were)."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        parsed = pd.to_datetime(df["Date"], dayfirst=True, errors="coerce")
    text = parsed.dt.strftime("%d/%m/%Y")
    return text.where(parsed.notna(), df["Date"].astype("string"))


def participant_rows(df: pd.DataFrame, study: str, number: int) -> pd.DataFrame:
    """Rows of one participant: the number AND a Study cell matching *study* (:func:`study_matches`).
    Rows of another study with the same number are never included, even when *study* has none."""
    rows = df[_numeric_ids(df) == number]
    if rows.empty:
        return rows
    return rows[study_mask(rows, study)]


def visit_rows(df: pd.DataFrame, study: str, number: int, day: dt.date) -> pd.DataFrame:
    rows = participant_rows(df, study, number)
    if rows.empty or "Date" not in rows.columns:
        return rows.iloc[0:0]
    return rows[_normalised_dates(rows) == day.strftime("%d/%m/%Y")]


# ----------------------------------------------------------------------------- the visit data hash
#
# A visit is re-sent (``_v2``, ...) when its hash changes. Spec 1 (the outreach exporter's) hashed every
# column of the visit's rows, so a new archive column re-sent every visit. Spec 2 hashes a fixed list of
# the columns a bundle actually draws, canonicalised, so only a change the clinic would see re-sends.
# Raise HASH_SPEC (and add a new list) when a bundle starts to use another column; the sender migrates
# stored hashes (sender.py, "hash_spec").

HASH_SPEC = 2
HASH_COLUMNS = {
    2: ("Study", "ID", "Date", "Subject_type", "Stimulated_cortex", "Muscle", "Recorded_side",
        "CMAP_baseline_peak_mV", "CMAP_table", "MUNIX_table",
        "T_SICI_1.0ms", "T_SICI_1.5ms", "T_SICI_2ms", "T_SICI_2.5ms", "T_SICI_3.0ms", "T_SICI_3.5ms",
        "T_SICI_4ms", "T_SICI_5ms", "T_SICI_7ms", "T_SICI_avg", "T_SICI_isi_n"),
}
_TEXT_HASH_COLUMNS = ("Subject_type", "Stimulated_cortex", "Muscle", "Recorded_side")
_JSON_HASH_COLUMNS = ("CMAP_table", "MUNIX_table")


def _blank(value) -> bool:
    if value is None:
        return True
    try:
        if pd.isna(value):
            return True
    except (TypeError, ValueError):
        pass
    return str(value).strip().lower() in ("", "nan", "none", "<na>", "nat")


def _canon_number(value) -> str:
    if _blank(value):
        return ""
    try:
        num = float(str(value).strip())
    except (TypeError, ValueError):
        return "s:" + str(value).strip()
    if num != num:                                       # NaN
        return ""
    if num == int(num) and abs(num) < 1e15:
        return str(int(num))
    return format(round(num, 6), ".10g")


def _canon_json(value) -> str:
    if _blank(value):
        return ""
    text = str(value).strip()
    try:
        data = json.loads(text)
    except ValueError:
        return "s:" + text
    if data in (None, [], {}):
        return ""

    def norm(obj):
        if isinstance(obj, dict):
            return {str(k): norm(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [norm(v) for v in obj]
        if isinstance(obj, bool) or obj is None:
            return obj
        if isinstance(obj, (int, float)):
            return _canon_number(obj)
        return str(obj).strip()
    return json.dumps(norm(data), sort_keys=True, separators=(",", ":"))


def _canon_cell(column: str, value) -> str:
    if column == "Study":
        return canonical_study(value)
    if column == "Date":
        if _blank(value):
            return ""
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            parsed = pd.to_datetime(str(value).strip(), dayfirst=True, errors="coerce")
        return parsed.strftime("%Y-%m-%d") if not pd.isna(parsed) else "s:" + str(value).strip()
    if column in _JSON_HASH_COLUMNS:
        return _canon_json(value)
    if column in _TEXT_HASH_COLUMNS:
        return "" if _blank(value) else " ".join(str(value).split())
    return _canon_number(value)


def _hash_spec1(rows: pd.DataFrame) -> str:
    """The outreach exporter's hash (every column); kept only to migrate stored hashes."""
    cols = sorted(str(c) for c in rows.columns)
    rows = rows[cols].copy()
    rows = rows.sort_values(cols, kind="mergesort", na_position="last")
    blob = rows.to_csv(index=False, float_format="%.10g", lineterminator="\n")
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _hash_rows(rows: pd.DataFrame, spec: int) -> str:
    if spec == 1:
        return _hash_spec1(rows)
    columns = HASH_COLUMNS[spec]
    lines = []
    for _, row in rows.iterrows():
        lines.append("\x1f".join(_canon_cell(c, row[c] if c in rows.columns else None) for c in columns))
    blob = f"spec{spec}\n" + "\x1f".join(columns) + "\n" + "\n".join(sorted(lines))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def visit_data_hash(df: pd.DataFrame, study: str, number: int, day: dt.date, spec: int = HASH_SPEC) -> str:
    """sha256 of the visit's own rows, independent of row order and of every column a bundle does not
    use (HASH_COLUMNS[spec], values canonicalised: dates as ISO, numbers rounded to 6 decimals, NaN and
    blank alike, the Study cell as study matching reads it; ``source_file`` is never part of it).
    "" if the visit has no rows. *spec* 1 is the old every-column hash (for migrating stored hashes)."""
    rows = visit_rows(df, study, number, day)
    if rows.empty:
        return ""
    return _hash_rows(rows, spec)


def manifest_data_hash(data_hash: str) -> str:
    """The manifest's ``data_hash`` value: ``"<spec>:<hex>"`` (the spec says how to compare it)."""
    return f"{HASH_SPEC}:{data_hash}" if data_hash else ""


def split_manifest_data_hash(value) -> Tuple[int, str]:
    """``"2:ab12..."`` -> ``(2, "ab12...")``; ``(0, "")`` when absent or unreadable."""
    m = re.fullmatch(r"(\d+):([0-9a-f]{64})", str(value or ""))
    return (int(m.group(1)), m.group(2)) if m else (0, "")


# ----------------------------------------------------------------------------- free text allow-lists
#
# Header fields V2 keeps verbatim when it does not recognise them (``Muscle:``, the cortex before ``->``
# of ``Stim/record:``) and the CMAP report's nerve/site and muscle cells are free text: a technician may
# have typed anything into them. A value is drawn only when every word of it is a known word; anything
# else becomes OTHER. The vocabulary comes from the parsers (parser/recording_target.py's muscles,
# parser/cmap_parser.py's nerve/site rows as the CMAP reports write them).

KNOWN_MUSCLES = frozenset((
    "FDI", "APB", "ADM", "TA",                            # parser.recording_target._KNOWN_MUSCLES
    "ADQ", "AH", "AHB", "ADH", "EDB", "EDC", "ECR", "FCR", "FCU", "FPL", "FDP", "FDS", "BB", "BIC", "BICEPS",
    "TRI", "TRICEPS", "DELT", "DELTOID", "SOL", "GAS", "GASTROC", "MG", "LG", "VL", "VM", "RF", "QUAD",
    "PL", "PB", "TP", "EHL", "EIP", "FDB", "FHB", "OP", "SCM", "TRAP", "BR", "PT", "IP", "ABD", "DI",
    "THENAR", "HYPOTHENAR",
))
_SIDE_WORDS = {"L": "L", "R": "R", "LT": "L", "RT": "R", "LEFT": "Left", "RIGHT": "Right",
               "BILATERAL": "Bilateral", "BIL": "Bilateral", "B": "Bilateral"}
_NERVE_SITE_WORDS = frozenset((
    "ULNAR", "ULN", "MEDIAN", "MED", "RADIAL", "RAD", "PERONEAL", "PER", "FIBULAR", "FIB", "TIBIAL", "TIB",
    "SURAL", "FEMORAL", "AXILLARY", "MUSCULOCUTANEOUS", "ACCESSORY", "SPINAL", "PHRENIC", "FACIAL",
    "DEEP", "SUPERFICIAL", "COMMON", "POSTERIOR", "ANTERIOR", "INTEROSSEOUS", "MOTOR", "SENSORY",
    "NERVE", "CMAP", "SITE", "STIM", "REC",
    "WRIST", "WR", "ELBOW", "ELB", "BELOW", "ABOVE", "BE", "AE", "BELOWELBOW", "ABOVEELBOW", "ARM",
    "FOREARM", "UPPER", "LOWER", "MID", "AXILLA", "ERB", "ERBS", "POINT", "PALM", "KNEE", "ANKLE", "HEAD",
    "POPLITEAL", "FOSSA", "CP", "FOOT", "DORSUM", "SHOULDER", "NECK", "THUMB", "FINGER", "DIGIT",
    "TO", "AND", "AT", "OF", "THE",
)) | KNOWN_MUSCLES | frozenset(_SIDE_WORDS)
_WORD_SPLIT = re.compile(r"[\s/\-,()&.+'’:;_]+")


def _words(value) -> Optional[List[str]]:
    """The words of a cell, upper case; None for a blank cell."""
    if _blank(value):
        return None
    return [w for w in _WORD_SPLIT.split(str(value).upper()) if w]


def safe_muscle(value):
    """A ``Muscle`` value made only of known muscle (and side) words, else OTHER; blank stays blank."""
    words = _words(value)
    if words is None:
        return value if value is None or (isinstance(value, float) and value != value) else ""
    if words and all(w in KNOWN_MUSCLES or w in _SIDE_WORDS for w in words):
        return " ".join(str(value).split()).upper()
    return OTHER


def safe_side(value):
    """A cortex / recorded-side value: L, R, Left, Right or Bilateral (kept as written), else OTHER."""
    words = _words(value)
    if words is None:
        return value if value is None or (isinstance(value, float) and value != value) else ""
    if len(words) == 1 and words[0] in _SIDE_WORDS:
        return str(value).strip()
    return OTHER


def safe_nerve_site(value) -> str:
    """A CMAP ``nerve_site`` / ``muscle`` cell made only of known words (nerves, sites, muscles, sides
    and numbers up to two digits), cleaned to the safe characters; else OTHER; blank -> ""."""
    words = _words(value)
    if not words:
        return ""
    if all(w in _NERVE_SITE_WORDS or (w.isdigit() and len(w) <= 2) for w in words):
        return _clean_text(value)
    return OTHER


def _sanitise_free_text(df: pd.DataFrame) -> pd.DataFrame:
    """Allow-list the free-text columns V2 may draw (in place on a copy the caller owns)."""
    for column, fn in (("Muscle", safe_muscle), ("Stimulated_cortex", safe_side),
                       ("Recorded_side", safe_side)):
        if column in df.columns:
            df[column] = df[column].astype("object").map(fn)
    return df


def prepare_frame(v2: V2, data_df: pd.DataFrame, study: str, number: int) -> pd.DataFrame:
    """A copy of the archive that is safe to hand to V2's plotting code.

    Whitelists V2's known columns, narrows the participant to one study (rows of another study with
    the same number are dropped), normalises dates to DD/MM/YYYY, allow-lists the free-text columns
    (``Muscle``, ``Stimulated_cortex``, ``Recorded_side``) and replaces file names by neutral labels.
    """
    allowed = [c for c in v2.output_column_order() if c in data_df.columns]
    missing = {"ID", "Date"} - set(allowed)
    if missing:
        raise ExportError(f"Archive has no {', '.join(sorted(missing))} column")
    df = data_df[allowed].copy()
    df["Date"] = _normalised_dates(df)
    _sanitise_free_text(df)
    ids = _numeric_ids(df)
    mine = ids == number
    if mine.any():
        same = study_mask(df, study)
        df = df[~(mine & ~same)]                   # another study's participant with this number: dropped
        mine = (_numeric_ids(df) == number) & study_mask(df, study)
    if "source_file" in df.columns:
        df["source_file"] = df["source_file"].astype("object")
        if mine.any():
            names = ["Recording %d" % (i + 1) for i in range(int(mine.sum()))]
            df.loc[mine, "source_file"] = names
        # Other participants' file names carry initials too. V2 does not draw them today (the cohort
        # plots show only means and the participant's own point), but they must not be one library
        # change away from a legend: one neutral label per distinct file keeps "same file" intact.
        others = ~mine & df["source_file"].notna()
        if others.any():
            labels = {}
            for value in df.loc[others, "source_file"]:
                labels.setdefault(value, "Cohort recording %d" % (len(labels) + 1))
            df.loc[others, "source_file"] = df.loc[others, "source_file"].map(labels)
    return df.reset_index(drop=True)


def reference_cohort_frame(v2: V2, data_df: pd.DataFrame, study: str, number: int):
    """``(temp_id, frame)`` for slide 4 of any visit (SNBR visits too).

    The frame holds the reference study's rows (``study_matches(..., "SNBR")``: also blank and
    "AASNBR"; no CNP, NIALS, ... rows) plus this participant's own rows (every date), the latter
    re-labelled ``Study = SNBR`` and given ``temp_id``, a number no row uses, because V2 identifies the
    participant by number only. A copy: *data_df* is never changed. Prepared like ``prepare_frame``.
    """
    if "ID" not in data_df.columns:
        raise ExportError("Archive has no ID column")
    ids = _numeric_ids(data_df)
    own = (ids == number) & study_mask(data_df, study)
    ref = study_mask(data_df, COHORT_REFERENCE_STUDY) & ~own
    top = ids.max()
    temp = int(max(0 if pd.isna(top) else top, number)) + _TEMP_ID_OFFSET
    frame = data_df[ref | own].copy()
    own_rows = own[ref | own]
    frame["ID"] = frame["ID"].astype("object")
    frame.loc[own_rows, "ID"] = temp
    if "Study" in frame.columns:
        frame["Study"] = frame["Study"].astype("object")
        frame.loc[own_rows, "Study"] = COHORT_REFERENCE_STUDY
    else:
        frame["Study"] = COHORT_REFERENCE_STUDY
    return temp, prepare_frame(v2, frame, COHORT_REFERENCE_STUDY, temp)


# ----------------------------------------------------------------------------- figures

@dataclass
class BuiltSlide:
    filename: str
    key: str
    title: str
    caption: str
    has_data: bool
    item: object                      # reports.pdf_layout.ReportItem
    texts: List[str] = field(default_factory=list)
    error: str = ""
    cohort: str = ""                  # slide 4: "SNBR" or COHORT_ALL_STUDIES

    @property
    def figure(self):
        return self.item.figure


def _figure_texts(fig) -> List[str]:
    """Every string drawn on *fig*: titles, labels, ticks, legends, annotations and table cells
    (``findobj`` does not descend into table cells, so those are read explicitly)."""
    from matplotlib.text import Text

    out = []
    for obj in fig.findobj(Text):
        try:
            s = obj.get_text()
        except Exception:
            continue
        if s and s.strip():
            out.append(str(s))
    for ax in fig.get_axes():
        for table in getattr(ax, "tables", []):
            for cell in table.get_celld().values():
                s = cell.get_text().get_text()
                if s and s.strip():
                    out.append(str(s))
    return out


def _is_message_figure(fig) -> bool:
    """V2's message figure is a single axis with the axes turned off and nothing plotted in it."""
    axes = fig.get_axes()
    return bool(axes) and all(not ax.axison for ax in axes) and not any(
        ax.lines or ax.collections or ax.patches or ax.images or ax.tables for ax in axes)


def _clean_text(value, limit: int = 60) -> str:
    return _SAFE_TEXT.sub("", str(value or ""))[:limit].strip()


def _clean_rows(rows: Iterable[dict], numeric_keys: Sequence[str], text_keys: Sequence[str]) -> List[dict]:
    """Only *numeric_keys* (as floats) and *text_keys* (allow-listed by :func:`safe_nerve_site`)."""
    out = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        clean = {k: safe_nerve_site(row.get(k)) for k in text_keys}
        for k in numeric_keys:
            v = row.get(k)
            try:
                clean[k] = float(v) if v is not None and v != "" else None
            except (TypeError, ValueError):
                clean[k] = None
        out.append(clean)
    return out


def _relabel(fig, v2_label: str, label: str) -> None:
    """V2 names every participant ``SNBR-nnn``; show the real, full ID (``AA-CNP-001``) instead.
    A label already shown in full (``AA-SNBR-195`` contains ``SNBR-195``) is left alone."""
    if v2_label == label:
        return
    from matplotlib.text import Text

    pattern = re.compile(r"(?<![A-Za-z0-9\-])" + re.escape(v2_label))
    for obj in fig.findobj(Text):
        s = obj.get_text()
        if v2_label in s:
            obj.set_text(pattern.sub(label, s))
    # V2's cohort plot labels its x tick with the participant ("SNBR-001 / date / value") from a
    # categorical axis, which re-creates those texts on every draw: fix the labels in place (this
    # only finds them once the figure has been drawn once, so callers relabel again after a draw).
    for ax in fig.get_axes():
        for axis in (ax.xaxis, ax.yaxis):
            try:
                texts = [t.get_text() for t in axis.get_majorticklabels()]
                if not any(v2_label in t for t in texts):
                    continue
                axis.set_ticks(list(axis.get_majorticklocs()))
                axis.set_ticklabels([pattern.sub(label, t) for t in texts])
            except Exception:
                log.debug("Could not relabel the tick labels of %s", axis, exc_info=True)


def _fit_titles(fig) -> None:
    """Shrink a title that runs off the figure (titles are centred on the axes, which are off-centre
    when the y-axis label is wide; V2's long cohort titles are clipped at the right otherwise)."""
    try:
        fig.canvas.draw()
        width = fig.bbox.width
        for ax in fig.get_axes():
            for t in (ax.title, ax._left_title, ax._right_title):
                if not t.get_text():
                    continue
                box = t.get_window_extent()
                centre = (box.x0 + box.x1) / 2.0
                room = 2.0 * min(centre, width - centre) * 0.97
                if box.width > room > 0:
                    t.set_fontsize(t.get_fontsize() * room / box.width)
    except Exception:
        pass


def _tidy_profile_legend(fig) -> None:
    """V2 labels overlaid recordings by file name ("MEM file"); we show neutral labels, and no legend
    at all when there is only one entry."""
    for ax in fig.get_axes():
        legend = ax.get_legend()
        if legend is None:
            continue
        if len(legend.get_texts()) <= 1:
            legend.remove()
        elif legend.get_title().get_text() == "MEM file":
            legend.set_title("Recording")


def _message(v2: V2, label: str, title: str, message: str = NO_DATA_MESSAGE):
    return v2.build_message_figure(f"{label} | {title}", message)


def strongest_arm(rows: pd.DataFrame, label: str = "") -> str:
    """The side the TMS was recorded on: "left" or "right" when every row that names a side agrees,
    otherwise "" (no side recorded, or conflicting sides - the conflict is logged, never guessed)."""
    if rows is None or rows.empty or "Recorded_side" not in rows.columns:
        return ""
    sides = set()
    for raw in rows["Recorded_side"]:
        if raw is None or (isinstance(raw, float) and pd.isna(raw)):
            continue
        text = str(raw).strip().lower()
        if text in ("l", "left"):
            sides.add("left")
        elif text in ("r", "right"):
            sides.add("right")
    if len(sides) > 1:
        log.warning("Conflicting recorded sides %s for %s; strongest arm not recorded", sorted(sides), label)
        return ""
    return next(iter(sides), "")


CMAP_BP_COLUMN = "CMAP_baseline_peak_mV"      # V2's column for the MEM's CMAP(baseline/peak)(mV) line
NOT_RECORDED = "Not recorded"


def _fallback_cmap_text(rows: pd.DataFrame) -> str:
    """Our copy of V2's ``report_builder._cmap_text`` for a V2 without it."""
    entries: List[Tuple[str, str]] = []
    for _, row in rows.iterrows():
        value = pd.to_numeric(row.get(CMAP_BP_COLUMN), errors="coerce")
        if pd.isna(value):
            continue
        side = {"l": "Left", "left": "Left", "r": "Right", "right": "Right"}.get(
            str(row.get("Recorded_side") or "").strip().lower(), "")
        muscle = str(row.get("Muscle") or "").strip().upper()
        label = " ".join(x for x in (side, "" if muscle in ("NAN", "NONE", "<NA>") else muscle) if x)
        text = f"{round(float(value), 2):g} mV"
        if (label, text) not in entries:
            entries.append((label, text))
    if not entries:
        return ""
    if len(entries) == 1:
        return entries[0][1]
    return ", ".join(f"{label} {text}".strip() for label, text in entries)


def cmap_baseline_peak(v2: V2, rows: pd.DataFrame) -> str:
    """The visit's MEM CMAP (baseline/peak), e.g. ``"6.6 mV"`` or ``"Right FDI 6.6 mV, Left FDI 7 mV"``;
    ``""`` when not recorded (or the archive has no such column: older V2)."""
    if rows is None or rows.empty or CMAP_BP_COLUMN not in rows.columns:
        return ""
    rows = _sanitise_free_text(rows.copy())        # the muscle is printed: allow-listed (OTHER)
    if getattr(v2, "cmap_text", None) is not None:
        try:
            text = str(v2.cmap_text(rows) or "").strip()
            return "" if text == NOT_RECORDED else text
        except Exception as exc:                  # never let a label break the export
            log.warning("V2 _cmap_text failed (%s); using the exporter's own", exc.__class__.__name__)
    return _fallback_cmap_text(rows)


def _arm_label(arm: str) -> str:
    return arm.capitalize() if arm in ("left", "right") else "Not recorded"


def _cover_figure(label: str, day: dt.date, arm: str = "", cmap_bp: str = ""):
    import matplotlib.pyplot as plt

    fig = plt.figure(figsize=(7.7, 1.9))
    fig.text(0.0, 0.94, f"{label} | TMS results", fontsize=15, fontweight="bold",
             color="#1F2A36", ha="left", va="top")
    fig.text(0.0, 0.64, f"Study ID: {label}", fontsize=11, color="#36495C", ha="left", va="top")
    fig.text(0.0, 0.45, f"Visit date: {day:%Y-%m-%d}", fontsize=11, color="#36495C", ha="left", va="top")
    fig.text(0.0, 0.26, f"Strongest arm: {_arm_label(arm)}", fontsize=11, fontweight="bold",
             color="#1F2A36", ha="left", va="top")
    fig.text(0.0, 0.07, f"CMAP (baseline/peak): {cmap_bp or NOT_RECORDED}", fontsize=11, fontweight="bold",
             color="#1F2A36", ha="left", va="top")
    return fig


def build_slides(data_df: pd.DataFrame, participant_id, visit_date, *,
                 v2: Optional[V2] = None, v2_path: Optional[str] = None,
                 outlier_bounds: Optional[dict] = None,
                 excluded_measures: Iterable[str] = ()) -> List[BuiltSlide]:
    """The four slides (CMAP, MUNIX, T-SICI profile, T-SICI vs cohorts) as matplotlib figures.

    Section sources in V2 (commit in V2_VERSION.txt):
      * CMAP / MUNIX: ``report_builder._build_cmap_table_figure`` / ``_build_munix_table_figure`` on
        the rows of the *raw* archive frame, exactly like V2's GUI. (``build_report_figures`` cannot be
        used for these: it drops the CMAP/MUNIX columns while normalising, so ``cmap_table`` and
        ``munix_table`` always come back empty.)
      * T-SICI profile: ``processing.visualizer.plot_measure_profile("t_sici")`` (V2's registry key
        ``profile__t_sici``; ``report_builder`` has no single-visit profile section).
      * T-SICI cohorts: ``report_builder.build_report_figures(included_sections=["t_sici_overall"])``.
    A slide without data is V2's message figure with ``has_data`` False; its message is
    EXCLUDED_MESSAGE instead of NO_DATA_MESSAGE when the measure is in *excluded_measures* (the
    participant's manual exclusions, ``tms_send.exclusions``).

    *outlier_bounds* (``{measure: {"lower", "upper"}}``, the app's cohort-wide outlier bounds) blank the
    out-of-range values of the OTHER participants before the cohort is drawn, exactly like the app's
    own plots; the visit's own participant is exempt (its values are what the clinic needs).
    """
    from . import exclusions as _excl

    v2 = v2 or load_v2(v2_path)
    study, number = parse_participant(participant_id)
    day = parse_visit_date(visit_date)
    if not valid_participant_number(number):
        raise ExportError("the participant number is too long to be a study number; not exported")
    label = label_for(study, number)
    shown = display_label(study, number)              # what the report says ("AA-CNP-001")
    date_str = day.strftime("%d/%m/%Y")
    excluded = set(excluded_measures or ())

    if outlier_bounds and "ID" in data_df.columns:
        own_participant = (_numeric_ids(data_df) == number) & study_mask(data_df, study)
        data_df = _excl.apply_outlier_bounds(data_df, outlier_bounds, exempt=own_participant)

    df = prepare_frame(v2, data_df, study, number)
    rows = visit_rows(df, study, number, day)
    if rows.empty:
        raise VisitNotFound(f"No data for {label} on {day:%Y-%m-%d}")
    v2_label = v2.format_participant_label(number)

    built: List[BuiltSlide] = []

    def finish(spec, fig, caption, has_data, error="", cohort="", extra_labels=()):
        for old in extra_labels:                      # slide 4's temporary participant label
            _relabel(fig, old, shown)
        _relabel(fig, v2_label, shown)
        _fit_titles(fig)                              # draws: tick labels (re)created by V2 exist now
        for old in extra_labels:
            _relabel(fig, old, shown)
        _relabel(fig, v2_label, shown)
        texts = _figure_texts(fig)
        for old in extra_labels:
            if any(old in t for t in texts):
                _close(fig)
                raise ExportError("slide 4: a temporary participant label was left in the figure")
        built.append(BuiltSlide(
            filename=spec[0], key=spec[1], title=spec[2], caption=caption or "", has_data=has_data,
            item=v2.ReportItem(figure=fig, caption=(caption or None) if has_data else None,
                               section_key=spec[1]),
            texts=texts, error=error, cohort=cohort if has_data else ""))

    def guarded(spec, fn):
        try:
            fn(spec)
        except Exception as exc:                      # one broken plot must not block the other three
            # Class and place only: an exception message may quote a cell value.
            log.warning("Slide %s for %s failed: %s", spec[1], label, error_location(exc))
            finish(spec, _message(v2, shown, spec[2], FAILED_MESSAGE), FAILED_CAPTION, False,
                   error=exc.__class__.__name__)

    def no_data(spec, measure=""):
        """The message slide for a section without data: "Excluded from analysis." when the user
        excluded that measure for this participant, else "No data recorded for this visit."."""
        text = EXCLUDED_MESSAGE if measure and measure in excluded else NO_DATA_MESSAGE
        return finish(spec, _message(v2, shown, spec[2], text), text, False)

    # --- 1 CMAP ---------------------------------------------------------------------------------
    def cmap(spec):
        mem = cmap_baseline_peak(v2, rows)            # the MEM's CMAP(baseline/peak) line, "" if none
        recs = _clean_rows(v2.extract_cmap_rows(rows, date_str), _CMAP_NUMERIC, ("nerve_site", "muscle"))
        if not recs:
            if mem:
                fig = _message(v2, shown, spec[2], f"CMAP (baseline/peak) from the MEM: {mem}")
                return finish(spec, fig, MEM_ONLY_CAPTION, True)
            return finish(spec, _message(v2, shown, spec[2]), NO_DATA_MESSAGE, False)
        fig = v2.build_cmap_table_figure(shown, recs, date_str)
        caption = f"CMAP: {len(recs)} nerve/site recording(s) this visit."
        if mem:
            caption += f" MEM CMAP (baseline/peak): {mem}."
        finish(spec, fig, caption, True)

    # --- 2 MUNIX --------------------------------------------------------------------------------
    def munix(spec):
        recs = _clean_rows(v2.extract_munix_rows(rows, date_str), _MUNIX_NUMERIC, ())
        if not recs:
            return finish(spec, _message(v2, shown, spec[2]), NO_DATA_MESSAGE, False)
        fig = v2.build_munix_table_figure(shown, recs, date_str)
        finish(spec, fig, f"MUNIX: {len(recs)} recording(s) this visit.", True)

    # --- 3 T-SICI profile (single visit) ---------------------------------------------------------
    def profile(spec):
        try:
            fig, _ax, matched = v2.plot_measure_profile(
                measure="t_sici", participant_id=number, mem_date=date_str, data_df=rows,
                title=f"{shown} | {date_str} | T-SICI", show=False)
        except ValueError:
            return no_data(spec, "t_sici")
        v2.enlarge_axes_fonts(fig)
        _tidy_profile_legend(fig)
        caption = ""
        try:
            mean = pd.to_numeric(matched["T_SICI_avg"], errors="coerce").mean()
            if pd.notna(mean):
                caption = f"T-SICI profile: visit mean {v2.format_value(mean)}"
        except Exception:
            pass
        finish(spec, fig, caption, True)

    # --- 4 T-SICI vs SNBR ALS / healthy-control cohorts ------------------------------------------
    def overall(pid, frame):
        """V2's t_sici_overall item for participant *pid* in *frame*, or None (no data)."""
        items = v2.build_report_figures(
            pid, frame, included_sections=["t_sici_overall"], mem_date=date_str)
        figs = [it for it in items if getattr(it, "section_key", None) == "t_sici_overall"]
        it = figs[0] if figs else None
        for extra in items:
            if extra is not it:
                _close(extra.figure)
        if it is not None and _is_message_figure(it.figure):
            _close(it.figure)
            it = None
        return it

    def pooled(fig) -> bool:
        return any(_V2_POOLED_LABEL in t for t in _figure_texts(fig))

    def cohort(spec):
        temp_labels = ()
        # Every visit (SNBR too): the SNBR reference rows plus this visit's own rows under a
        # temporary SNBR number. Other studies' rows never reach V2, so V2 neither pools every study
        # (CNP has no controls) nor drops an SNBR participant whose number another study reuses
        # (V2 keys parts of its cohort code on the number alone).
        temp, ref_frame = reference_cohort_frame(v2, data_df, study, number)
        it = overall(temp, ref_frame)
        if it is not None and pooled(it.figure):
            _close(it.figure)                         # no usable SNBR cohort: use V2's own fallback
            it = None
        if it is not None:
            temp_labels = (v2.format_participant_label(temp),)
        if it is None:
            it = overall(number, df)
        if it is None:
            return no_data(spec, "t_sici")
        caption = it.caption or ""
        for old in temp_labels:                       # V2's caption may name the participant too
            caption = caption.replace(old, shown)
        scope = COHORT_REFERENCE_STUDY
        if pooled(it.figure):
            scope = COHORT_ALL_STUDIES
            caption = f"{ALL_STUDIES_CAPTION} {caption}".strip()
        finish(spec, it.figure, caption, True, cohort=scope, extra_labels=temp_labels)

    for spec, fn in zip(SLIDE_SPECS, (cmap, munix, profile, cohort)):
        guarded(spec, fn)
    return built


def _close(fig) -> None:
    try:
        import matplotlib.pyplot as plt

        plt.close(fig)
    except Exception:
        pass


# ----------------------------------------------------------------------------- identity audit

def looks_like_identifier(text: str) -> bool:
    """True for text holding something that may be an MRN / health-card number: 7+ digits in a row (not
    a decimal's fraction), 7+ digits in groups joined by spaces or hyphens (dates excepted), or an
    MRN / HCN / OHIP keyword followed by digits."""
    text = str(text or "")
    if _LONG_DIGITS.search(text) or _HEALTH_CARD.search(text) or _ID_KEYWORD.search(text):
        return True
    for m in _DIGIT_GROUPS.finditer(text):
        group = m.group(0)
        if _DATE_GROUP.fullmatch(group):
            continue
        if sum(c.isdigit() for c in group) >= 7:
            return True
    return False


def audit_text(texts: Iterable[str], forbidden_terms: Iterable[str] = (), where: str = "bundle") -> None:
    """Raise IdentityLeak if any text looks like an MRN / health-card number or holds a forbidden term."""
    terms = [t.strip().lower() for t in forbidden_terms if t and t.strip()]
    for text in texts:
        if looks_like_identifier(text):
            raise IdentityLeak(f"{where}: text with a long digit run (MRN / health card?) was blocked")
        low = text.lower()
        for term in terms:
            if term in low:
                raise IdentityLeak(f"{where}: a forbidden identity term was found in the text; export blocked")


# ----------------------------------------------------------------------------- bundle writing

# Archive file names that may be named in logs: the app's own (``df_<timestamp>.csv``, written by
# tms_send.sender.save_archive) and the app's CSV export default (``SNBR_MEM_parsed_<timestamp>.csv``),
# with a timestamp that is a real date and time. Any other name (a tech may have typed anything, even a
# patient's name) is shown as "(other file)".
_SAFE_ARCHIVE_NAME = re.compile(
    r"^(?P<stem>%s|SNBR_MEM_parsed_)(?P<stamp>\d{8}(?:\d{6}|_\d{6})?)(?:_\d{1,3})?\.csv$"
    % re.escape(ARCHIVE_FILE_PREFIX))
_SAVED_ARCHIVE_NAME = re.compile(r"^%s(?P<stamp>\d{14})\.csv$" % re.escape(ARCHIVE_FILE_PREFIX))
OTHER_FILE = "(other file)"


def _real_stamp(stamp: str) -> bool:
    for fmt in ("%Y%m%d%H%M%S", "%Y%m%d_%H%M%S", "%Y%m%d"):
        try:
            dt.datetime.strptime(stamp, fmt)
            return True
        except ValueError:
            continue
    return False


def safe_archive_name(name) -> str:
    """*name* (a file name or path) when it is one of the app's own archive names with a real
    timestamp, else ``""``."""
    base = Path(str(name or "")).name
    m = _SAFE_ARCHIVE_NAME.match(base)
    return base if m and _real_stamp(m.group("stamp")) else ""


def log_archive_name(name) -> str:
    """An archive file name as the log may show it: :func:`safe_archive_name` or "(other file)"."""
    return safe_archive_name(name) or OTHER_FILE


def generator_text(archive_name: str = "", saved_this_run: bool = False) -> str:
    """The manifest's ``generator``: ``SNBR_TMS_App tms_send 1.0.0 (6a65240) / archive df_....csv``.
    The commit is shown when known. The archive's name only when *saved_this_run* (``save_archive``
    wrote that file in this send) and it is ``df_<YYYYMMDDHHMMSS>.csv`` with a real date and time;
    any other archive is ``archive (other file)``."""
    text = f"{APP_NAME} tms_send {__version__}"
    commit = app_commit()
    if commit:
        text += f" ({commit})"
    if archive_name:
        base = Path(str(archive_name)).name
        m = _SAVED_ARCHIVE_NAME.match(base)
        ok = saved_this_run and m is not None and _real_stamp(m.group("stamp"))
        text += f" / archive {base if ok else OTHER_FILE}"
    return text


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def existing_versions(folder: Path, base: str) -> List[int]:
    """Versions of *base* present in *folder* (directories, or ``<name>.json`` receipts)."""
    found: List[int] = []
    if not folder.is_dir():
        return found
    for entry in folder.iterdir():
        name = entry.name[:-5] if entry.suffix == ".json" and entry.is_file() else entry.name
        m = BUNDLE_NAME_RE.match(name)
        if not m or f"{m.group('study')}-{m.group('num')}_{m.group('date')}" != base:
            continue
        found.append(int(m.group("ver") or 1))
    return found


def next_version(outbox: Path, base: str, receipts: Optional[Path] = None, floor: int = 0) -> int:
    """One more than the highest version already in the outbox, already delivered, or recorded locally."""
    seen = existing_versions(outbox, base) + [floor]
    if receipts is not None:
        seen += existing_versions(receipts, base)
    return max(seen) + 1


@dataclass
class ExportResult:
    path: Path
    version: int
    manifest: dict
    slides: List[BuiltSlide]

    @property
    def errors(self) -> List[str]:
        return [f"{s.key}: {s.error}" for s in self.slides if s.error]


def _rename_dir(src: Path, dst: Path, attempts: int = 5) -> None:
    """Rename with a few retries (OneDrive / antivirus can hold a handle on a new folder for a moment)."""
    for i in range(attempts):
        try:
            if dst.exists():
                raise FileExistsError(str(dst))
            os.rename(src, dst)
            return
        except FileExistsError:
            raise
        except PermissionError:
            if i == attempts - 1:
                raise
            time.sleep(0.5 * (i + 1))


def partial_name(name: str, pid: Optional[int] = None) -> str:
    """The folder a bundle is built in: ``.<bundle>.<pid>.partial`` (the bridge skips ``.*.partial``;
    the pid tells two app windows' leftovers apart)."""
    return f".{name}.{os.getpid() if pid is None else pid}.partial"


def export_bundle_result(data_df: pd.DataFrame, participant_id, visit_date, outbox, version: Optional[int] = None,
                         *, receipts=None, min_version: int = 0, v2: Optional[V2] = None,
                         v2_path: Optional[str] = None, forbidden_terms: Iterable[str] = (),
                         dpi: int = DPI, archive_name: str = "", archive_saved_this_run: bool = False,
                         data_hash: str = "", outlier_bounds: Optional[dict] = None,
                         excluded_measures: Iterable[str] = ()) -> ExportResult:
    """Build one bundle (see :func:`export_bundle`). *archive_name*: the archive CSV's file name, named
    in the manifest's ``generator`` only with *archive_saved_this_run* (see :func:`generator_text`).
    *data_hash*: the visit's :func:`visit_data_hash` (computed here when not given), written to the
    manifest as ``data_hash``. *outlier_bounds* / *excluded_measures*: see :func:`build_slides`."""
    v2 = v2 or load_v2(v2_path)
    study, number = parse_participant(participant_id)
    day = parse_visit_date(visit_date)
    base = bundle_base_name(study, number, day)       # ExportError for a number that is too long
    outbox = Path(outbox)
    if not outbox.is_dir():
        if not outbox.parent.is_dir():
            raise OutboxUnavailable("The outbox folder is unavailable (is OneDrive running?)")
        outbox.mkdir()
    receipts_path = Path(receipts) if receipts else None
    data_hash = data_hash or visit_data_hash(data_df, study, number, day)

    slides = build_slides(data_df, participant_id, visit_date, v2=v2, outlier_bounds=outlier_bounds,
                          excluded_measures=excluded_measures)
    cover = None
    try:
        label = label_for(study, number)
        prepared = prepare_frame(v2, data_df, study, number)
        own_rows = visit_rows(prepared, study, number, day)
        arm = strongest_arm(own_rows, label)
        cmap_bp = cmap_baseline_peak(v2, own_rows)
        cover = _cover_figure(display_label(study, number), day, arm, cmap_bp)
        audit_text([t for s in slides for t in s.texts] + _figure_texts(cover) +
                   [s.title for s in slides] + [s.caption for s in slides],
                   forbidden_terms, where=base)

        explicit = version is not None
        for attempt in range(4):
            ver = int(version) if explicit else next_version(outbox, base, receipts_path, min_version)
            if ver < 1:
                raise ValueError("version must be >= 1")
            name = bundle_name(base, ver)
            final = outbox / name
            if final.exists():
                if explicit:
                    raise FileExistsError(f"{final} already exists; published bundles are never edited")
                continue
            break
        else:
            raise ExportError(f"Could not find a free version name for {base}")

        partial = outbox / partial_name(name)
        if partial.exists():                          # our own leftover (same pid): never another's
            shutil.rmtree(partial, ignore_errors=True)
        partial.mkdir()
        try:
            for s in slides:
                s.figure.savefig(partial / s.filename, dpi=dpi, facecolor="white",
                                 metadata={"Software": APP_NAME})
            items = [v2.ReportItem(figure=cover, caption=None, section_key="summary")]
            items += [s.item for s in slides]
            v2.render_figures_to_pdf(items, partial / PDF_NAME)

            files = [s.filename for s in slides] + [PDF_NAME]
            manifest = {
                "schema": SCHEMA,
                "study": study,
                "participant_id": str(number),
                "visit_date": day.isoformat(),
                "version": ver,
                "generated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
                "generator": generator_text(archive_name, archive_saved_this_run),
                "strongest_arm": arm,
                "cmap_baseline_peak": cmap_bp,
                **({"cohort": s4[0]} if (s4 := [s.cohort for s in slides if s.cohort]) else {}),
                "slides": [{"file": s.filename, "key": s.key, "title": s.title,
                            "caption": s.caption, "has_data": s.has_data} for s in slides],
                "pdf": PDF_NAME,
                "sha256": {f: _sha256(partial / f) for f in files},
                "data_hash": manifest_data_hash(data_hash),
            }
            # ``generator`` is built only from fixed text, a hex commit and a whitelisted file name
            # (generator_text); it is left out here because a timestamped file name or an all-digit
            # short commit would trip the long-digit rule; ``sha256`` and ``data_hash`` are hex digests.
            # Every other key is audited as before.
            audit_text([json.dumps({k: v for k, v in manifest.items()
                                    if k not in ("sha256", "generator", "data_hash")})],
                       forbidden_terms, where=f"{name} manifest")
            # manifest.json is written last: its presence means the bundle is complete
            with open(partial / MANIFEST_NAME, "w", encoding="utf-8", newline="\n") as fh:
                json.dump(manifest, fh, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            _rename_dir(partial, final)
        except BaseException:
            shutil.rmtree(partial, ignore_errors=True)
            raise
        return ExportResult(path=final, version=ver, manifest=manifest, slides=slides)
    finally:
        for s in slides:
            _close(s.figure)
        if cover is not None:
            _close(cover)


def export_bundle(data_df: pd.DataFrame, participant_id, visit_date, outbox, version: Optional[int] = None,
                  **kwargs) -> Path:
    """Write one bundle into *outbox* and return its folder.

    *version* None picks the next free version (``name``, ``name_v2``, ...), counting bundles still in
    the outbox and, when ``receipts=`` is given, delivered ones. Extra keyword arguments are passed to
    :func:`export_bundle_result` (``receipts``, ``min_version``, ``forbidden_terms``, ``v2_path``, ``dpi``,
    ``archive_name``, ``archive_saved_this_run``, ``data_hash``, ``outlier_bounds``, ``excluded_measures``).
    Raises VisitNotFound when the archive has no rows for the visit and IdentityLeak when the identity
    audit blocks it; in both cases nothing is left in the outbox.
    """
    return export_bundle_result(data_df, participant_id, visit_date, outbox, version, **kwargs).path
