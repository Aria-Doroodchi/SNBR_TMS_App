"""Quality check: the parsed TMS data against what the coordinators entered in REDCap.

Read-only. Lines every SNBR participant-visit of the data frame up with its
REDCap row (record + ``tt_test_date``) and compares, field by field, the two
forms the app can now fill:

* **TMS Values** (``rmt50``, ``t_sici_p_1_0_ms`` ... the measured numbers),
  matched on record + date + cortex exactly as the export does;
* **TMS Testing** (``tt_*``: done, side, coil, protocols, cycles, ISI menus,
  exploratory measures, file names, operator), derived from the ``.MEM`` files
  by ``processing.redcap_testing`` and compared with the hand entry.

Every cell lands in one of four bins -- *agree*, *REDCap blank* (the data has
it, REDCap does not), *data blank* (REDCap has it, the files do not show it)
or *differ* -- and the differences are listed one per row with both values,
so a person can decide which side is the human error.

Usage
-----
    python scripts/compare_tms_testing.py --redcap SNBR_DATA_2026-10-28_1449.csv
        --dictionary SNBR_DataDictionary_2026-10-28.csv --out <folder>
        [--df archive.csv | --mem-dir Y:/... --csp-dir ... --cmap-dir ...]
        [--xlsx-dir Y:/...]

Writes ``tms_redcap_qc_<timestamp>.xlsx`` (Summary, Testing differences,
Values differences, Coverage, Dates) and prints the summary.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

_SCRIPT_DIR = Path(__file__).resolve().parent
_PROJECT_ROOT = _SCRIPT_DIR.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from parser.cycle_counts import read_xlsx_cycle_counts          # noqa: E402
from parser.mem_parser import iter_mem_files                      # noqa: E402
from parser.protocol_facts import read_protocol_facts             # noqa: E402
from parser.recording_target import MUSCLE_COLUMN                 # noqa: E402
from parser.xlsx_parser import index_workbooks, tokens_in         # noqa: E402
from processing.df_builder import build_combined_dataframe, load_existing_csv  # noqa: E402
from processing.redcap_mapper import (                            # noqa: E402
    REDCAP_COLUMN_ORDER,
    REDCAP_COMPLETION_COLS,
    REDCAP_RADIO_INT_COLS,
    to_redcap_dataframe,
)
from processing.redcap_testing import (                           # noqa: E402
    LOCALIZATION_FIELDS,
    TT_EXPORT_COLS,
    TT_INT_COLS,
    build_testing_fields,
)
from reports.redcap_exporter import _attach_cycle_counts, target_rank  # noqa: E402

TOLERANCE = 0.01
_RC_CORTEX = {"1": "L", "2": "R", "1.0": "L", "2.0": "R"}
_PY_CORTEX = {"L": 1, "R": 2}
_ISO = re.compile(r"\d{4}-\d{2}-\d{2}$")
VALUE_COLS = [c for c in REDCAP_COLUMN_ORDER if c not in REDCAP_COMPLETION_COLS]
_TOKEN = re.compile(r"[A-Z]{2,4}\d{1,2}[A-Z]?\d{4,5}[A-Z]")


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _iso(d) -> str | None:
    try:
        return datetime.strptime(str(d).strip(), "%d/%m/%Y").strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        return None


def _blank(v) -> bool:
    return v is None or (isinstance(v, float) and np.isnan(v)) or str(v).strip() == ""


def _num(v):
    try:
        f = float(v)
        return f if np.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _fmt(v) -> str:
    if _blank(v):
        return ""
    f = _num(v)
    if f is None:
        return str(v)
    return str(int(f)) if f == int(f) else f"{f:.2f}".rstrip("0").rstrip(".")


def _event_label(row) -> str:
    inst = row.get("redcap_repeat_instance")
    return f"{row['redcap_event_name']}" + ("" if _blank(inst) else f" #{_fmt(inst)}")


# ---------------------------------------------------------------------------
# inputs
# ---------------------------------------------------------------------------

def load_dataframe(args) -> pd.DataFrame:
    if args.df:
        return load_existing_csv(args.df)
    if not args.mem_dir:
        raise SystemExit("give --df <archive.csv> or --mem-dir <folder(s)>")
    return build_combined_dataframe(args.mem_dir, csp_dir=args.csp_dir or None,
                                    cmap_dir=args.cmap_dir or None)


def load_redcap(path) -> pd.DataFrame:
    rc = pd.read_csv(path, low_memory=False, dtype=str)
    rc["_key"] = rc["record_id"].fillna("").str.strip()
    rc["_pid"] = pd.to_numeric(rc["_key"], errors="coerce")
    rc["_date"] = rc["tt_test_date"].fillna("").str.strip()
    rc["_cortex"] = rc["cortex"].map(lambda v: _RC_CORTEX.get(str(v).strip())) if "cortex" in rc else None
    return rc


def dictionary_forms(path) -> dict[str, str]:
    dd = pd.read_csv(path, dtype=str, encoding="utf-8-sig")
    return dict(zip(dd["Variable / Field Name"], dd["Form Name"]))


# ---------------------------------------------------------------------------
# the comparison
# ---------------------------------------------------------------------------

def compare(df: pd.DataFrame, rc: pd.DataFrame, forms: dict, mem_files, xlsx_index) -> dict:
    out: dict = {"testing": [], "values": [], "coverage": [], "dates": [], "summary": []}
    snbr_all = df
    snbr = df[df["Study"] == "SNBR"].copy()
    snbr["ID"] = pd.to_numeric(snbr["ID"], errors="coerce")
    snbr = snbr[snbr["ID"].notna()]
    snbr["date_iso"] = snbr["Date"].map(_iso)
    snbr["cortex_py"] = snbr["Stimulated_cortex"].map(lambda v: None if _blank(v) else str(v).strip().upper())

    rc_tt = rc[(rc["_pid"].notna()) & rc["_date"].str.match(_ISO)]
    rc_by_visit: dict = defaultdict(list)
    for idx, row in rc_tt.iterrows():
        rc_by_visit[(int(row["_pid"]), row["_date"])].append(idx)

    data_visits = {(int(p), d) for p, d in zip(snbr["ID"], snbr["date_iso"]) if d}
    rc_visits = set(rc_by_visit)
    for pid, date in sorted(data_visits - rc_visits):
        rows = snbr[(snbr["ID"] == pid) & (snbr["date_iso"] == date)]
        in_redcap = (rc["_pid"] == pid).any()
        out["coverage"].append({
            "kind": "data only" if in_redcap else "participant not in REDCap",
            "record_id": f"{pid:03d}", "date": date,
            "detail": "; ".join(sorted(set(str(s) for s in rows["source_file"]))),
        })
    by_token = _files_by_token(snbr_all)
    for pid, date in sorted(rc_visits - data_visits):
        row = rc.loc[rc_by_visit[(pid, date)][0]]
        notes = " ".join(str(row.get(f, "")) for f in rc.columns if f.endswith("_note"))
        named = sorted(set(_TOKEN.findall(notes.upper().replace(" ", ""))))
        located = [f"{t}: {by_token[t]}" for t in named if t in by_token]
        done = row.get("tt_done")
        out["coverage"].append({
            "kind": "REDCap only (no parsed recording on that date)",
            "record_id": row["_key"], "date": date, "detail": _event_label(row),
            "tt_done": _fmt(done), "reason": _fmt(row.get("tt_done_no")),
            "files named in REDCap": ", ".join(named),
            "those files on the share": "; ".join(located) or ("not found" if named else ""),
        })

    # -- dates: tt_date against tt_test_date -----------------------------------
    for _, row in rc_tt.iterrows():
        if not _blank(row.get("tt_date")) and row["tt_date"].strip() != row["_date"]:
            out["dates"].append({"record_id": row["_key"], "event": _event_label(row),
                                 "tt_date": row["tt_date"], "tt_test_date": row["_date"],
                                 "parsed visit on tt_date": (int(row["_pid"]), row["tt_date"].strip()) in data_visits,
                                 "parsed visit on tt_test_date": (int(row["_pid"]), row["_date"]) in data_visits})

    # -- TMS Testing -----------------------------------------------------------
    tt_fields = [c for c in TT_EXPORT_COLS if forms.get(c.split("___")[0]) == "tms_testing"]
    tt_bins: dict[str, Counter] = {c: Counter() for c in tt_fields}
    facts_cache: dict = {}
    xlsx_cache: dict = {}
    both = sorted(data_visits & rc_visits)
    several = 0
    for pid, date in both:
        if len(rc_by_visit[(pid, date)]) > 1:
            several += 1
            continue
        rc_row = rc.loc[rc_by_visit[(pid, date)][0]]
        rows = snbr[(snbr["ID"] == pid) & (snbr["date_iso"] == date)]
        facts = None
        if mem_files is not None:
            facts = []
            for cell in rows["source_file"]:
                for name in str(cell).split(";"):
                    path = mem_files.get(name.strip())
                    if path is None:
                        continue
                    if path not in facts_cache:
                        facts_cache[path] = read_protocol_facts(path)
                    if facts_cache[path]:
                        facts.append(facts_cache[path])
        xlsx_cycles: dict = {}
        if xlsx_index:
            for cell in rows["source_file"]:
                for token in sorted(tokens_in(cell)):
                    path = xlsx_index.get(token)
                    if path is None:
                        continue
                    if path not in xlsx_cache:
                        xlsx_cache[path] = read_xlsx_cycle_counts(path)
                    for m, n in xlsx_cache[path].items():
                        xlsx_cycles.setdefault(m, n)
        derived, _ = build_testing_fields(rows, facts, xlsx_cycles)
        sources = "; ".join(sorted(set(str(s) for s in rows["source_file"])))
        for field in tt_fields:
            have = derived.get(field)
            theirs = rc_row.get(field)
            bin_, note = _compare_tt(field, have, theirs)
            if bin_ is None:
                continue
            tt_bins[field][bin_] += 1
            if bin_ != "agree":
                out["testing"].append({
                    "record_id": rc_row["_key"], "event": _event_label(rc_row), "date": date,
                    "field": field, "result": bin_, "REDCap": _fmt(theirs),
                    "from the files": _fmt(have), "note": note, "source files": sources,
                })
    for field in tt_fields:
        b = tt_bins[field]
        if sum(b.values()):
            out["summary"].append({"form": "tms_testing", "field": field, **{k: b.get(k, 0) for k in
                                   ("agree", "REDCap blank", "data blank", "differ")}})

    # -- TMS Values ------------------------------------------------------------
    narrowed = snbr.copy()
    narrowed["_rank"] = (narrowed[MUSCLE_COLUMN].map(target_rank)
                         if MUSCLE_COLUMN in narrowed.columns else 0)
    narrowed["_suffix"] = narrowed["source_file"].map(lambda f: Path(str(f)).stem[-1].upper() if pd.notna(f) else "Z")
    narrowed = (narrowed.sort_values(["_rank", "_suffix"]).drop_duplicates(["ID", "date_iso"]).drop(columns=["_rank", "_suffix"]))
    wanted = pd.Series(True, index=narrowed.index)
    _attach_cycle_counts(narrowed, wanted, mem_files, xlsx_index)
    py_rc = to_redcap_dataframe(narrowed)
    py_rc["_pid"] = narrowed["ID"].values
    py_rc["_date"] = narrowed["date_iso"].values
    py_rc["_cortex"] = narrowed["cortex_py"].values
    value_cols = [c for c in VALUE_COLS if c in rc.columns and c in py_rc.columns]
    v_bins: dict[str, Counter] = {c: Counter() for c in value_cols + ["cortex"]}
    for _, py_row in py_rc.iterrows():
        pid, date, cortex = int(py_row["_pid"]), py_row["_date"], py_row["_cortex"]
        if not date or (pid, date) not in rc_by_visit:
            continue
        candidates = rc.loc[rc_by_visit[(pid, date)]]
        exact = candidates[candidates["_cortex"] == cortex]
        if len(exact) == 1:
            rc_row = exact.iloc[0]
        elif len(candidates) == 1 and _blank(candidates.iloc[0]["cortex"]):
            rc_row = candidates.iloc[0]
            v_bins["cortex"]["REDCap blank"] += 1
        else:
            v_bins["cortex"]["differ" if len(candidates) == 1 else "data blank"] += 1
            out["values"].append({
                "record_id": candidates.iloc[0]["_key"], "event": _event_label(candidates.iloc[0]),
                "date": date, "cortex": cortex, "field": "cortex",
                "result": "differ" if len(candidates) == 1 else "several REDCap rows",
                "REDCap": _fmt(candidates.iloc[0]["cortex"]), "from the files": _PY_CORTEX.get(cortex, ""),
                "source files": str(narrowed.loc[py_row.name, "source_file"]),
            })
            continue
        if cortex and rc_row["_cortex"] == cortex:
            v_bins["cortex"]["agree"] += 1
        for col in value_cols:
            have, theirs = _num(py_row.get(col)), _num(rc_row.get(col))
            if have is None and theirs is None:
                continue
            if have is None:
                bin_ = "data blank"
            elif theirs is None:
                bin_ = "REDCap blank"
            else:
                if col in REDCAP_RADIO_INT_COLS:
                    bin_ = "agree" if int(round(have)) == int(round(theirs)) else "differ"
                else:
                    bin_ = "agree" if abs(have - theirs) <= TOLERANCE else "differ"
            v_bins[col][bin_] += 1
            if bin_ != "agree":
                out["values"].append({
                    "record_id": rc_row["_key"], "event": _event_label(rc_row), "date": date,
                    "cortex": cortex, "field": col, "result": bin_,
                    "REDCap": _fmt(theirs), "from the files": _fmt(have),
                    "source files": str(narrowed.loc[py_row.name, "source_file"]),
                })
    for col in ["cortex"] + value_cols:
        b = v_bins[col]
        if sum(b.values()):
            out["summary"].append({"form": "tms_values", "field": col, **{k: b.get(k, 0) for k in
                                   ("agree", "REDCap blank", "data blank", "differ")}})
    out["counts"] = {
        "data visits (SNBR)": len(data_visits), "REDCap TMS visits": len(rc_visits),
        "in both": len(both), "data only": len(data_visits - rc_visits),
        "REDCap only": len(rc_visits - data_visits), "several REDCap rows": several,
    }
    return out


def _files_by_token(df: pd.DataFrame) -> dict[str, str]:
    """``{token: "<file> (<Study>-<ID>, <date>)"}`` over every parsed row."""
    out: dict[str, str] = {}
    for _, row in df.iterrows():
        for name in str(row.get("source_file", "")).split(";"):
            name = name.strip()
            token = _TOKEN.search(Path(name).stem.upper().replace(" ", ""))
            if token:
                out.setdefault(token.group(0), f"{name} ({row.get('Study')}-{_fmt(row.get('ID'))}, {row.get('Date')})")
    return out


def _compare_tt(field: str, have, theirs) -> tuple[str | None, str]:
    """Bin one TMS Testing field. ``None`` when neither side says anything."""
    group = field.split("___")[0] if "___" in field else None
    is_presence = group in ("tt_upper", "tt_lower", "tt_tp_protocol", "tt_em_protocol")
    is_box = "___" in field
    if field in LOCALIZATION_FIELDS:
        return None, ""          # not derived (processing.redcap_testing)
    if is_box:
        mine = 1 if have == 1 else 0
        theirs_i = int(round(float(theirs))) if not _blank(theirs) and _num(theirs) is not None else 0
        if mine == theirs_i:
            return ("agree" if mine == 1 else None), ""
        if mine == 1:
            return "REDCap blank", "ticked by the files, not in REDCap"
        return "data blank", ("REDCap ticked, nothing in the files" if is_presence
                              else "REDCap ticked, the files say another option")
    if field in TT_INT_COLS or field == "tt_date":
        if have is None and _blank(theirs):
            return None, ""
        if have is None and (field.endswith("_yn") or re.match(r"tt_local_site_add\d$", field)) \
                and _num(theirs) in (0.0, 99.0):
            return "agree", ""       # the files show nothing and REDCap says No / N-A
        if have is None:
            return "data blank", ""
        if _blank(theirs):
            return "REDCap blank", ""
        if field == "tt_date":
            return ("agree" if str(theirs).strip() == str(have) else "differ"), ""
        return ("agree" if _num(theirs) is not None and int(round(_num(theirs))) == int(have) else "differ"), ""
    # text: the file tokens should appear in the note; the operator initials should match
    if have is None and _blank(theirs):
        return None, ""
    if have is None:
        return "data blank", ""
    if _blank(theirs):
        return "REDCap blank", ""
    if field == "tt_test_ra":
        return ("agree" if str(theirs).strip().upper() == str(have).upper() else "differ"), ""
    if field in ("tt_upper_oth", "tt_lower_oth") or field.startswith("tt_local_site"):
        return ("agree" if str(have).upper() in str(theirs).upper() else "differ"), ""
    mine = {t for t in str(have).split(", ")}
    found = set(_TOKEN.findall(str(theirs).upper().replace(" ", "")))
    if mine & found or mine <= found:
        return "agree", ""
    return "differ", "the note names another file" if found else "the note holds no file name"


# ---------------------------------------------------------------------------
# output
# ---------------------------------------------------------------------------

def write_report(result: dict, out_dir: Path) -> Path:
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter

    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"tms_redcap_qc_{datetime.now():%Y%m%d%H%M%S}.xlsx"
    wb = Workbook()

    def sheet(title, rows, first=False):
        ws = wb.active if first else wb.create_sheet()
        ws.title = title
        if not rows:
            ws.append(["nothing to report"])
            return
        header = list(rows[0].keys())
        ws.append(header)
        for c in ws[1]:
            c.font = Font(bold=True)
        for r in rows:
            ws.append([r.get(h, "") for h in header])
        for i, h in enumerate(header, start=1):
            width = max(len(str(h)), *(len(str(r.get(h, ""))) for r in rows))
            ws.column_dimensions[get_column_letter(i)].width = min(max(10, width + 2), 60)
        ws.freeze_panes = "A2"

    counts = [{"what": k, "n": v} for k, v in result["counts"].items()]
    sheet("Summary", counts + [{"what": "", "n": ""}] + result["summary"], first=True)
    sheet("Testing differences", result["testing"])
    sheet("Values differences", result["values"])
    sheet("Coverage", result["coverage"])
    sheet("Dates", result["dates"])
    wb.save(path)
    return path


def print_summary(result: dict) -> None:
    print("Coverage:")
    for k, v in result["counts"].items():
        print(f"  {k:28s} {v}")
    print("\nPer field (agree / REDCap blank / data blank / differ):")
    for row in result["summary"]:
        print(f"  {row['form']:12s} {row['field']:28s} {row['agree']:5d} {row['REDCap blank']:5d} "
              f"{row['data blank']:5d} {row['differ']:5d}")
    print(f"\nTesting differences: {len(result['testing'])}")
    print(f"Values differences:  {len(result['values'])}")
    print(f"Date mismatches (tt_date vs tt_test_date): {len(result['dates'])}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--redcap", required=True, help="REDCap data export CSV")
    ap.add_argument("--dictionary", required=True, help="REDCap data dictionary CSV")
    ap.add_argument("--out", required=True, help="folder for the xlsx report")
    ap.add_argument("--df", help="archive CSV (the full data frame); else parse the folders")
    ap.add_argument("--mem-dir", nargs="*", help="MEM folder(s); also used to read the files")
    ap.add_argument("--csp-dir", nargs="*")
    ap.add_argument("--cmap-dir", nargs="*")
    ap.add_argument("--xlsx-dir", nargs="*", help="Qtrac Excel export folder(s), for the SICF cycles")
    args = ap.parse_args(argv)

    df = load_dataframe(args)
    rc = load_redcap(args.redcap)
    forms = dictionary_forms(args.dictionary)
    mem_files = ({p.name: p for p in iter_mem_files(args.mem_dir, recursive=True)}
                 if args.mem_dir else None)
    xlsx_index = index_workbooks(args.xlsx_dir, recursive=True) if args.xlsx_dir else None
    result = compare(df, rc, forms, mem_files, xlsx_index)
    path = write_report(result, Path(args.out))
    print_summary(result)
    print(f"\nReport: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
