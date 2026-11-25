"""A REDCap row with a blank ``cortex`` is an empty form, and must still be filled.

``cortex`` sits on the tms_values form, so it is blank exactly when nobody has
entered that visit's TMS values yet -- 133 of the 255 TMS rows in the export of
2026-08-11, none of which held a single value. The exporter used to match a
parsed visit on record + date + cortex, so those forms could never be filled.

A blank cortex now matches on record + date when the visit leaves no doubt:

* the parsed visit was recorded on exactly one cortex (rows with none, such as
  peripheral SR/SD recordings, do not count), and
* REDCap holds only that one TMS row for the record and date, outside any
  repeating event (the import carries no ``redcap_repeat_instance``).

The values are filled and so is ``cortex`` (1 = Left, 2 = Right), but only when
the data dictionary puts ``cortex`` on tms_values. A visit recorded on both
cortices, or a date with several REDCap rows, is named for manual entry. A row
whose cortex is set matches exactly as before. ``tt_test_date``, the match key,
is never written (the TMS Testing fields the export derives are another story:
see test_tms_testing_export.py).
"""

from __future__ import annotations

import csv
import sys
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from parser.mem_parser import TSICI_ISIS, initialize_record
from reports.redcap_exporter import generate_redcap_import

VISIT_DATE = "15/04/2026"
VISIT_DATE_ISO = "2026-04-15"
TOKEN = "TP3C60415A"

_TMS_VALUES = ["cortex", "t_sici_p_1_0_ms", "t_sici_p_cycles_n", "tsicip_completion"]
_TMS_TESTING = ["tt_test_date", "tt_operator"]


def _visit(cortex="L", muscle="FDI", side="R", token=TOKEN, **extra) -> dict:
    r = initialize_record()
    r.update(
        Study="SNBR", ID=42, Date=VISIT_DATE, Stimulated_cortex=cortex,
        Subject_type="Patient", Muscle=muscle, Recorded_side=side,
        source_file=f"SNBR-042-{token}.MEM", **extra,
    )
    if cortex is not None:
        for isi in TSICI_ISIS:
            r[f"T_SICI_{isi}"] = 55.0
    return r


def _redcap_files(directory: Path, rows: list[dict], *, cortex_form="tms_values"):
    """Export, dictionary and template; *rows* override the default REDCap row."""
    directory.mkdir(parents=True, exist_ok=True)
    cols = ["record_id", "redcap_event_name", "redcap_repeat_instance",
            "tt_test_date", "tt_operator",
            "cortex", "t_sici_p_1_0_ms", "tsicip_completion"]
    export = directory / "export.csv"
    with open(export, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for row in rows:
            w.writerow({"record_id": "042", "redcap_event_name": "baseline_arm_2",
                        "tt_test_date": VISIT_DATE_ISO, "tt_operator": "AD",
                        "cortex": "", **row})
    dictionary = directory / "dict.csv"
    with open(dictionary, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Variable / Field Name", "Form Name"])
        for field in _TMS_TESTING:
            w.writerow([field, "tms_testing"])
        for field in _TMS_VALUES:
            w.writerow([field, cortex_form if field == "cortex" else "tms_values"])
    template = directory / "template.csv"
    with open(template, "w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerow(["record_id", "redcap_event_name"] + _TMS_TESTING + _TMS_VALUES)
    return export, dictionary, template


def _run(tmp_path, visits, rc_rows=({},), **kwargs):
    files = _redcap_files(tmp_path / "redcap", list(rc_rows),
                          cortex_form=kwargs.pop("cortex_form", "tms_values"))
    return generate_redcap_import(pd.DataFrame(visits), *files, tmp_path / "out", **kwargs)


# ---------------------------------------------------------------------------
# The match
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("cortex,code", [("L", 1), ("R", 2)])
def test_a_blank_cortex_row_is_filled_and_given_the_cortex(tmp_path, cortex, code):
    import_df, path, summary = _run(tmp_path, [_visit(cortex)])
    assert len(import_df) == 1
    row = import_df.iloc[0]
    assert row["record_id"] == "042"
    assert row["redcap_event_name"] == "baseline_arm_2"
    assert row["t_sici_p_1_0_ms"] == 55.0
    assert row["cortex"] == code
    assert row["tsicip_completion"] == 1
    assert summary["blank_cortex"]["matched"] == 1
    # (the fixture has no MEM/Excel folder, so only the cycle-count warnings remain)
    assert not any("cortex" in w for w in summary["quality_checks"]["warnings"])
    # the radio code is written as an integer, never "1.0"
    header, line = path.read_text(encoding="utf-8").splitlines()[:2]
    assert line.split(",")[header.split(",").index("cortex")] == str(code)


def test_the_cycle_counts_reach_a_blank_cortex_row(tmp_path):
    mem = tmp_path / "mem" / f"SNBR-042-{TOKEN}.MEM"
    mem.parent.mkdir()
    mem.write_text(
        "Name: SNBR-042\n\n!T-SICIvISI(%RMT)(Parallel)\n"
        "6\t200\t70\tLogRegress\t(n=10)\n1.0\t80.0\n\n",
        encoding="utf-8",
    )
    import_df, _, summary = _run(tmp_path, [_visit("L")], mem_files={mem.name: mem})
    assert import_df.iloc[0]["t_sici_p_cycles_n"] == 10
    assert summary["cycle_counts"]["found"]["T_SICI"] == 1


def test_a_cortex_less_recording_does_not_make_the_visit_ambiguous(tmp_path):
    """A peripheral SR/SD row on the same day has no cortex; the visit is still one-sided."""
    peripheral = _visit(None, muscle="APB", side=None, token="TP3C60415B")
    import_df, _, summary = _run(tmp_path, [_visit("R"), peripheral])
    assert import_df.iloc[0]["cortex"] == 2
    assert summary["blank_cortex"]["matched"] == 1


def test_a_visit_on_both_cortices_is_left_for_manual_entry(tmp_path):
    visits = [_visit("L", side="R"), _visit("R", side="L", token="TP3C60415B")]
    import_df, _, summary = _run(tmp_path, visits)
    assert import_df.empty
    assert summary["blank_cortex"]["both_cortices"] == [
        {"record_id": "042", "date": VISIT_DATE_ISO}
    ]
    warnings = summary["quality_checks"]["warnings"]
    assert any("042" in w and "both cortices" in w for w in warnings)


def test_two_blank_redcap_rows_on_one_date_are_left_for_manual_entry(tmp_path):
    rows = [{"redcap_event_name": "baseline_arm_2"}, {"redcap_event_name": "baseline_arm_3"}]
    import_df, _, summary = _run(tmp_path, [_visit("L")], rc_rows=rows)
    assert import_df.empty
    assert summary["blank_cortex"]["several_redcap_rows"] == [
        {"record_id": "042", "date": VISIT_DATE_ISO}
    ]
    assert any("042" in w for w in summary["quality_checks"]["warnings"])


def test_a_blank_row_in_a_repeating_event_is_left_for_manual_entry(tmp_path):
    """Without a repeat instance, two follow-ups would merge into one import row."""
    rows = [{"redcap_event_name": "additional_followu_arm_2", "redcap_repeat_instance": "1"}]
    import_df, _, summary = _run(tmp_path, [_visit("L")], rc_rows=rows)
    assert import_df.empty
    assert summary["blank_cortex"]["repeating_event"] == [
        {"record_id": "042", "date": VISIT_DATE_ISO}
    ]
    assert any("repeating event" in w for w in summary["quality_checks"]["warnings"])


def test_a_blank_row_beside_a_set_one_on_the_same_date_is_not_guessed(tmp_path):
    rows = [{"cortex": "1"}, {"redcap_event_name": "baseline_arm_3"}]
    import_df, _, summary = _run(tmp_path, [_visit("R")], rc_rows=rows)
    assert import_df.empty
    assert summary["blank_cortex"]["matched"] == 0


def test_a_blank_row_with_no_parsed_visit_is_counted_not_filled(tmp_path):
    import_df, _, summary = _run(tmp_path, [_visit("L")],
                                 rc_rows=[{"tt_test_date": "2026-01-01"}])
    assert import_df.empty
    assert summary["blank_cortex"]["no_parsed_visit"] == 1


def test_a_parsed_visit_with_no_cortex_is_counted_not_filled(tmp_path):
    import_df, _, summary = _run(tmp_path, [_visit(None)])
    assert import_df.empty
    assert summary["blank_cortex"]["no_parsed_cortex"] == 1


# ---------------------------------------------------------------------------
# What stays as it was
# ---------------------------------------------------------------------------

def test_a_set_cortex_matches_as_before_and_is_not_rewritten(tmp_path):
    import_df, _, summary = _run(tmp_path, [_visit("L")], rc_rows=[{"cortex": "1"}])
    assert import_df.iloc[0]["t_sici_p_1_0_ms"] == 55.0
    assert "cortex" not in import_df.columns
    assert summary["blank_cortex"]["matched"] == 0


def test_a_set_cortex_naming_the_other_side_still_does_not_match(tmp_path):
    import_df, _, _ = _run(tmp_path, [_visit("L")], rc_rows=[{"cortex": "2"}])
    assert import_df.empty


def test_the_match_key_and_unlisted_tms_testing_fields_are_never_written(tmp_path):
    """``tt_test_date`` is the key; a tms_testing field the export does not
    derive (here ``tt_operator``) is never touched. The derived TMS Testing
    fields are covered by tests/test_tms_testing_export.py."""
    import_df, path, _ = _run(tmp_path, [_visit("L")])
    assert not set(import_df.columns) & set(_TMS_TESTING)
    assert "tt_test_date" not in path.read_text(encoding="utf-8")


def test_cortex_is_not_written_unless_the_dictionary_puts_it_on_tms_values(tmp_path):
    import_df, _, summary = _run(tmp_path, [_visit("L")], cortex_form="tms_testing")
    assert "cortex" not in import_df.columns
    assert import_df.iloc[0]["t_sici_p_1_0_ms"] == 55.0
    assert any("'cortex'" in w for w in summary["quality_checks"]["warnings"])
