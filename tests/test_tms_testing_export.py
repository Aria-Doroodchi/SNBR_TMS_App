"""The REDCap TMS Testing form (``tt_*``) derived from the .MEM files.

``parser.protocol_facts`` reads what one file says was done, ``processing.
redcap_testing`` turns a visit's rows and facts into the form's fields and
decides what to write against the REDCap row, and ``reports.redcap_exporter``
carries them into the import beside the TMS Values. Every file here is
synthetic: real .MEM files and REDCap exports are patient data.
"""

from __future__ import annotations

import csv
import sys
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from parser.mem_parser import TSICI_ISIS, _extract_tms_coil, initialize_record
from parser.protocol_facts import (
    EXPLORATORY_A_LICI,
    EXPLORATORY_A_SICI_VS_CS,
    EXPLORATORY_AB,
    EXPLORATORY_RMT_ONLY,
    EXPLORATORY_SRF,
    EXPLORATORY_T_LICI,
    EXPLORATORY_T_SICI_VS_CS,
    protocol_facts,
    read_protocol_facts,
)
from processing.redcap_testing import (
    LOCALIZATION_FIELDS,
    TT_EXPORT_COLS,
    TT_INT_COLS,
    build_testing_fields,
    file_token,
)
from processing.redcap_testing import testing_changes as _changes
from reports.redcap_exporter import generate_redcap_import

VISIT_DATE, VISIT_DATE_ISO = "18/08/2026", "2026-08-18"
TOKEN_A, TOKEN_B = "TP3C60818A", "TP3C60818B"


# ---------------------------------------------------------------------------
# A synthetic .MEM
# ---------------------------------------------------------------------------

def _mem(*, operator="LP", comment="", rmt=("RMT200",), tsici_lines=True,
         tsici_block="(n=10)", tsicf=True, tsicf_points=True, asici="(n=6)",
         asicf=False, csp=False, vs_cs=None, a_vs_cs=None, lici=None, srf=False,
         awiszus=False, ncross=()) -> list[str]:
    lines = [
        " File:              \tc:\\Qtrac\\Data\\TP3C60818A.QZD",
        " Name:              \tSNBR-042", " Protocol:          \tQTMSG18S",
        f" Date:              \t{VISIT_DATE}", " TMS Coil:          \tMagStim D70^2",
        " Stim/record:       \tL->R", " Muscle:            \tFDI",
        f" Operator:          \t{operator}", f" Comments:          \t{comment}", "",
        "  DERIVED EXCITABILITY VARIABLES", "",
        "  EXTRA VARIABLES (add here as required, e.g. Potassium = 4.5)", "",
    ]
    lines += [f"{name} = 50.0" for name in rmt]
    if tsici_lines:
        lines += ["T-SICI(70%)1.0ms = 27.5", "T-SICI(70%)2.5ms = 15.3"]
    if csp:
        lines += ["CSPs-80(ms) = 20.1", "CSPe-80(ms) = 90.2"]
    lines += [f"{name}-NCross = 5" for name in ncross]
    lines += ["", "  EXTRA WAVEFORMS", ""]
    if tsici_block is not None:
        lines += ["!T-SICIvISI(%RMT)(Parallel)", f"6\t200\t70\tLogRegress\t{tsici_block}".rstrip(),
                  "1.0\t80.0", "2.5\t70.0", ""]
    if tsicf:
        lines += ["!T-SICFvISI(%RMT)(Parallel)"]
        lines += (["14\t200\t70\tLogRegress", "1.0\t95.1", ""] if tsicf_points
                  else ["0\t200\t70\tLogRegress", ""])
    if asici is not None:
        lines += ["!A-SICIvISI(rel)", f"7\t200\t70\t1100\tGeometric\t{asici}".rstrip(),
                  "1.0\t40.0", ""]
    if asicf:
        lines += ["!A-SICFvISI(rel)", "14\t200\t70\t1100\tGeometric", "1.0\t140.0", ""]
    if vs_cs is not None:
        lines += ["!T-SICIvCS(%RMT)", f"4\t200\t{vs_cs}\tLogRegress", "50\t99.1", "60\t105", ""]
    if a_vs_cs is not None:
        lines += ["!A-SICIvCS(rel)", f"4\t1000\t200\t{a_vs_cs}\tGeometric", "50\t152", ""]
    if lici is not None:
        lines += ["!T-LICIvISI(%RMT)(Parallel)", "6\t200\t70\tLogRegress"]
        lines += [f"{isi}\t80.0" for isi in lici] + [""]
        lines += ["!A-LICIvISI(rel)", "6\t200\t70\t1000\tGeometric"]
        lines += [f"{isi}\t1.9" for isi in lici] + [""]
    if srf:
        lines += ["!TMS-SRF(%MSO)", "9\tGeometric", "49\t0.01", "55\t0.05", ""]
    if awiszus:
        lines += ["!AWISZUS(%RMT)", "11\t200\t1\tLogRegress", "0.0\t100", "40\t105.4", ""]
    return [line + "\n" for line in lines]


# ---------------------------------------------------------------------------
# parser.protocol_facts
# ---------------------------------------------------------------------------

def test_core_protocols_are_read_from_lines_blocks_and_run_counters():
    facts = protocol_facts(_mem(csp=True, asicf=True), f"SNBR-042-{TOKEN_A}.MEM")
    assert facts["core"] == {"T_SICI", "T_SICF", "A_SICI", "A_SICF", "CSP"}
    assert facts["token"] == TOKEN_A and facts["operator"] == "LP"
    assert facts["cycles"] == {"T_SICI": 10, "A_SICI": 6}
    assert facts["rmt"] == {200}
    assert facts["exploratory"] == {} and not facts["awiszus"]


def test_an_empty_waveform_block_is_not_a_run_but_its_counter_is():
    assert "T_SICF" not in protocol_facts(_mem(tsicf_points=False))["core"]
    assert "T_SICF" in protocol_facts(_mem(tsicf_points=False, ncross=("T-SICFp",)))["core"]


def test_vs_cs_isi_is_the_last_number_of_the_descriptor():
    facts = protocol_facts(_mem(vs_cs="2.5", a_vs_cs="1"))
    assert facts["exploratory"] == {EXPLORATORY_T_SICI_VS_CS: 2.5, EXPLORATORY_A_SICI_VS_CS: 1.0}


def test_lici_srf_and_ab_are_witnessed():
    facts = protocol_facts(_mem(lici=(50, 100, 150), srf=True, comment="TSICI AB 1MS 2.5MS"))
    assert facts["exploratory"][EXPLORATORY_T_LICI] == [50.0, 100.0, 150.0]
    assert facts["exploratory"][EXPLORATORY_A_LICI] == [50.0, 100.0, 150.0]
    assert facts["exploratory"][EXPLORATORY_SRF] is True
    assert facts["exploratory"][EXPLORATORY_AB] == [1.0, 2.5]


def test_ab_is_a_whole_word_in_the_comment():
    assert EXPLORATORY_AB not in protocol_facts(_mem(comment="ABSENT MEP"))["exploratory"]
    assert EXPLORATORY_AB in protocol_facts(_mem(comment="AB test"))["exploratory"]


def test_a_file_holding_only_thresholds_is_rmt_only():
    plain = protocol_facts(_mem(rmt=("RMT50", "RMT200"), tsici_lines=False,
                                tsici_block=None, tsicf=False, asici=None))
    assert plain["exploratory"] == {EXPLORATORY_RMT_ONLY: True} and plain["rmt"] == {50, 200}
    pest = protocol_facts(_mem(tsici_lines=False, tsici_block=None, tsicf=False,
                               asici=None, awiszus=True))
    assert pest["awiszus"] and EXPLORATORY_RMT_ONLY in pest["exploratory"]
    # thresholds beside a protocol are not "RMT only"
    assert EXPLORATORY_RMT_ONLY not in protocol_facts(_mem())["exploratory"]


def test_unreadable_file_gives_none(tmp_path):
    assert read_protocol_facts(tmp_path / "missing.MEM") is None
    path = tmp_path / f"SNBR-042-{TOKEN_A}.MEM"
    path.write_text("".join(_mem()), encoding="utf-8")
    assert read_protocol_facts(path)["token"] == TOKEN_A


@pytest.mark.parametrize("name,token", [
    ("SNBR-080-FU-RCX-TP3C60818B.MEM", "TP3C60818B"),
    ("SNBR-003_ALS_TMSC21115A.MEM", "TMSC21115A"),      # the pre-2023 spelling
    ("notes.txt", None),
])
def test_file_token_accepts_both_spellings(name, token):
    assert file_token(name) == token


# ---------------------------------------------------------------------------
# processing.redcap_testing: the visit -> tt_* values
# ---------------------------------------------------------------------------

def _row(cortex="L", muscle="FDI", side="R", coil="D70^2", token=TOKEN_A, **extra) -> dict:
    r = initialize_record()
    r.update(Study="SNBR", ID=42, Date=VISIT_DATE, Stimulated_cortex=cortex,
             Subject_type="Patient", Muscle=muscle, Recorded_side=side, TMS_coil=coil,
             source_file=f"SNBR-042-{token}.MEM", **extra)
    if cortex is not None:
        for isi in TSICI_ISIS[:6]:
            r[f"T_SICI_{isi}"] = 55.0
        if "T_SICI_isi_n" not in extra:
            r["T_SICI_isi_n"] = 2
    return r


def _facts(**kwargs) -> dict:
    name = kwargs.pop("name", f"SNBR-042-{TOKEN_A}.MEM")
    return protocol_facts(_mem(**kwargs), name)


def test_the_tested_side_and_coil_follow_the_recordings_and_no_cmap_means_no_localization():
    rows = pd.DataFrame([_row("L", "FDI", "R"), _row("R", "FDI", "L", token=TOKEN_B)])
    out, unmapped = build_testing_fields(rows, [_facts()])
    assert out["tt_yn"] == 1 and out["tt_date"] == VISIT_DATE_ISO
    assert out["tt_upper_yn"] == 1 and out["tt_upper___1"] == 1 and out["tt_upper___2"] == 1
    assert out["tt_upper_coil"] == 1
    assert "tt_lower_yn" not in out
    assert not set(out) & set(LOCALIZATION_FIELDS)
    assert set(LOCALIZATION_FIELDS) <= set(TT_EXPORT_COLS)
    assert unmapped == []


# ---------------------------------------------------------------------------
# The CMAP line -> the localization block
# ---------------------------------------------------------------------------

def test_the_cmap_line_is_read_from_the_mem():
    from parser.mem_parser import CMAP_BP_COLUMN, extract_cmap_baseline_peak, parse_mem_file
    assert extract_cmap_baseline_peak(["CMAP(baseline/peak)(mV) = 8.2"]) == 8.2
    assert extract_cmap_baseline_peak([" cmap (Baseline / Peak) (mV)=10,5 "]) == 10.5
    assert extract_cmap_baseline_peak(["Comments: TSICI CMAP(baseline/peak)(mV) = 6"]) == 6.0
    assert extract_cmap_baseline_peak(["CMAP(baseline/peak)(mV) = nnn"]) is None
    assert extract_cmap_baseline_peak(["Max CMAP 1ms (mV) = 9"]) is None


def test_the_unfilled_clinical_template_is_not_a_cmap():
    """SNBR-138-TH2C60223A.MEM: Qtrac's template pasted in, every field at 1."""
    from parser.mem_parser import extract_cmap_baseline_peak
    template = ["Height(cm) = 1", "Weight(kg) = 1", "CMAP(baseline/peak)(mV) = 1",
                "CMAP(peak/peak)(mV) = 1", "DML(ms) = 1", "MRC_strength(0-5) = 1",
                "MScan MUNE = 1"]
    assert extract_cmap_baseline_peak(template) is None
    # A template someone filled in is read.
    filled = [l.replace("Height(cm) = 1", "Height(cm) = 178") for l in template]
    assert extract_cmap_baseline_peak(filled) == 1.0
    filled = [l.replace("(baseline/peak)(mV) = 1", "(baseline/peak)(mV) = 9.3") for l in template]
    assert extract_cmap_baseline_peak(filled) == 9.3
    # A lone CMAP of 1 mV is a real (small) value.
    assert extract_cmap_baseline_peak(["T-SICIp-NArtMiss = 0", "CMAP(baseline/peak)(mV) = 1"]) == 1.0


def test_parse_mem_file_carries_the_cmap(tmp_path):
    from parser.mem_parser import CMAP_BP_COLUMN, parse_mem_file
    lines = _mem()
    lines.insert(9, " CMAP(baseline/peak)(mV) = 7.45")
    path = tmp_path / f"SNBR-042-{TOKEN_A}.MEM"
    path.write_text("\n".join(lines), encoding="utf-8")
    assert parse_mem_file(path)[CMAP_BP_COLUMN] == 7.45
    path.write_text("\n".join(_mem()), encoding="utf-8")
    assert parse_mem_file(path)[CMAP_BP_COLUMN] is None


def test_each_recording_with_a_cmap_is_one_localized_site():
    rows = pd.DataFrame([
        _row("L", "FDI", "R", CMAP_baseline_peak_mV=8.24),
        _row("R", "FDI", None, token=TOKEN_B, CMAP_baseline_peak_mV=7.0),
    ])
    out, unmapped = build_testing_fields(rows, [])
    assert {k: v for k, v in out.items() if k in LOCALIZATION_FIELDS} == {
        "tt_local_site1": "FDI", "tt_local_site_side1": 2, "tt_local_site_cmap1": "8.24",
        "tt_local_site_add1": 1,
        # no recorded side: contralateral to the stimulated cortex
        "tt_local_site2": "FDI", "tt_local_site_side2": 1, "tt_local_site_cmap2": "7",
        "tt_local_site_add2": 0,
    }
    assert unmapped == []
    # A blank REDCap block takes the whole block.
    changed, _ = _changes(out, {f: "" for f in LOCALIZATION_FIELDS})
    assert {k for k in changed if k in LOCALIZATION_FIELDS} == {
        k for k in out if k in LOCALIZATION_FIELDS
    }


def test_a_filled_block_only_gets_the_cmap_of_the_matching_site():
    rows = pd.DataFrame([
        _row("L", "FDI", "R", CMAP_baseline_peak_mV=8.2),
        _row("R", "FDI", "L", token=TOKEN_B, CMAP_baseline_peak_mV=7.9),
    ])
    out, _ = build_testing_fields(rows, [])
    rc = {f: "" for f in LOCALIZATION_FIELDS}
    rc.update({"tt_local_site1": "L FDI", "tt_local_site_side1": "1", "tt_local_site_cmap1": "",
               "tt_local_site_add1": "1",
               "tt_local_site2": "Upper Limb : R FDI", "tt_local_site_side2": "2",
               "tt_local_site_cmap2": "6.0", "tt_local_site_add2": "0"})
    changed, old = _changes(out, rc)
    loc = {k: v for k, v in changed.items() if k in LOCALIZATION_FIELDS}
    assert loc == {"tt_local_site_cmap1": "7.9"} and old["tt_local_site_cmap1"] is None
    changed, old = _changes(out, rc, overwrite=True)
    loc = {k: v for k, v in changed.items() if k in LOCALIZATION_FIELDS}
    assert loc == {"tt_local_site_cmap1": "7.9", "tt_local_site_cmap2": "8.2"}
    assert old["tt_local_site_cmap2"] == "6.0"
    # A site naming another muscle is not this recording's.
    rc["tt_local_site2"] = "R APB"
    changed, _ = _changes(out, rc, overwrite=True)
    assert "tt_local_site_cmap2" not in changed


def test_other_hand_muscles_and_the_leg_get_their_own_boxes():
    rows = pd.DataFrame([_row("L", "ADM", "R", coil="D70"), _row("L", "TA", "R", coil="DCC", token=TOKEN_B)])
    out, _ = build_testing_fields(rows, [])
    assert out["tt_upper___3"] == 1 and out["tt_upper_oth"] == "ADM" and out["tt_upper_coil"] == 2
    assert out["tt_lower_yn"] == 1 and out["tt_lower___1"] == 1 and out["tt_lower_coil"] == 4


def test_core_protocols_cycles_isi_menus_and_notes():
    rows = pd.DataFrame([_row(T_SICF_isi_n=1, A_SICI_isi_n=3)])
    out, unmapped = build_testing_fields(rows, [_facts(csp=True)], {"T_SICF": 6})
    assert all(out[f"tt_tp_protocol___{c}"] == 1 for c in (1, 2, 3, 5))
    assert "tt_tp_protocol___4" not in out
    assert out["tt_tp_tsicip_cycle___2"] == 1 and "tt_tp_tsicip_cycle___1" not in out   # 10
    assert out["tt_tp_asici_cycle___1"] == 1                                             # 6
    assert out["tt_tp_tsicfp_cycle___1"] == 1                                            # Excel 6
    assert out["tt_tp_tsicip_isis___1"] == 1     # parser class 2 = 6 ISIs -> box 1
    assert out["tt_tp_asici_isis___2"] == 1      # parser class 3 = 9 ISIs -> box 2
    assert out["tt_tp_tsicfp_isis___1"] == 1     # SICF classes map 1:1
    assert out["tt_tp_tsicip_note"] == TOKEN_A and out["tt_tp_csp_note"] == TOKEN_A
    assert out["tt_test_ra"] == "LP"
    assert unmapped == []


def test_a_short_run_or_short_menu_is_named_not_guessed():
    rows = pd.DataFrame([_row(T_SICI_isi_n=1)])
    out, unmapped = build_testing_fields(rows, [_facts(tsici_block="(n=4)")])
    assert not any(k.startswith("tt_tp_tsicip_cycle") for k in out)
    assert not any(k.startswith("tt_tp_tsicip_isis") for k in out)
    assert unmapped == ["T-SICI 4 cycles has no box", "T-SICI ISI menu 1 has no box"]


def test_seven_to_nine_cycles_count_as_six():
    out, _ = build_testing_fields(pd.DataFrame([_row()]), [_facts(tsici_block="(n=8)")])
    assert out["tt_tp_tsicip_cycle___1"] == 1


def test_without_facts_the_rows_still_name_the_protocols():
    out, _ = build_testing_fields(pd.DataFrame([_row(CSP_80=45.0)]), None)
    assert out["tt_tp_protocol___1"] == 1 and out["tt_tp_protocol___5"] == 1
    assert "tt_tp_tsicip_note" not in out and "tt_test_ra" not in out
    assert not any(k.startswith("tt_em") for k in out)


def test_exploratory_measures():
    facts = [
        _facts(vs_cs="1", lici=(50, 75, 100), comment="AB 2.5MS"),
        _facts(name=f"SNBR-042-{TOKEN_B}.MEM", rmt=("RMT50", "RMT200"), tsici_lines=False,
               tsici_block=None, tsicf=False, asici=None, awiszus=True, operator="AN"),
    ]
    out, _ = build_testing_fields(pd.DataFrame([_row()]), facts)
    assert out["tt_em_yn"] == 1
    assert out["tt_em_protocol___7"] == 1 and out["tt_em_tsicip_isis___1"] == 1
    assert out["tt_em_tsicip_note"] == TOKEN_A
    assert out["tt_em_protocol___9"] == 1 and out["tt_em_tlici_isis___2"] == 1   # 25 ms steps
    assert out["tt_em_protocol___10"] == 1 and out["tt_em_alici_isis___2"] == 1
    assert out["tt_em_protocol___1"] == 1 and out["tt_em_ab_isis___2"] == 1
    assert out["tt_em_protocol___12"] == 1
    assert out["tt_em_rmt"] == 1 and out["tt_em_rmt_method"] == 2 and out["tt_em_rmt_note"] == TOKEN_B
    assert out["tt_test_ra"] in ("LP", "AN")


def test_every_derived_field_is_an_export_column():
    rows = pd.DataFrame([_row("L", "ADM", "R"), _row("L", "TA", "R", token=TOKEN_B), _row(None, "APB", "L", token="TP3C60818C")])
    facts = [_facts(csp=True, asicf=True, vs_cs="2.5", a_vs_cs="2.5", lici=(50, 100), srf=True,
                    comment="AB 1MS 2.5MS 3MS"),
             _facts(name=f"SNBR-042-{TOKEN_B}.MEM", tsici_lines=False, tsici_block=None,
                    tsicf=False, asici=None)]
    out, _ = build_testing_fields(rows, facts, {"T_SICF": 10, "A_SICF": 3})
    assert set(out) <= set(TT_EXPORT_COLS)


# ---------------------------------------------------------------------------
# processing.redcap_testing: the write policy
# ---------------------------------------------------------------------------

def test_text_is_filled_only_when_blank():
    changed, old = _changes({"tt_tp_tsicip_note": TOKEN_A}, {"tt_tp_tsicip_note": "TP2C30426B"})
    assert changed == {}
    changed, old = _changes({"tt_tp_tsicip_note": TOKEN_A}, {"tt_tp_tsicip_note": ""})
    assert changed == {"tt_tp_tsicip_note": TOKEN_A} and old == {"tt_tp_tsicip_note": None}


def test_presence_boxes_are_only_ever_ticked():
    changed, _ = _changes({"tt_tp_protocol___1": 1}, {"tt_tp_protocol___1": "0", "tt_tp_protocol___2": "1"})
    assert changed == {"tt_tp_protocol___1": 1}
    assert _changes({"tt_tp_protocol___1": 1}, {"tt_tp_protocol___1": "1"})[0] == {}


def test_choice_boxes_untick_the_other_options_in_overwrite_mode():
    rc = {"tt_tp_tsicip_cycle___1": "0", "tt_tp_tsicip_cycle___2": "1"}
    changed, old = _changes({"tt_tp_tsicip_cycle___1": 1}, rc, overwrite=True)
    assert changed == {"tt_tp_tsicip_cycle___1": 1, "tt_tp_tsicip_cycle___2": 0}
    assert old == {"tt_tp_tsicip_cycle___1": 0, "tt_tp_tsicip_cycle___2": 1}


def test_radios_and_dates_are_corrected_in_overwrite_mode_and_agreement_is_silent():
    rc = {"tt_upper_coil": "1.0", "tt_date": "2026-08-18", "tt_yn": "1"}
    changed, old = _changes({"tt_upper_coil": 2, "tt_date": VISIT_DATE_ISO, "tt_yn": 1}, rc,
                            overwrite=True)
    assert changed == {"tt_upper_coil": 2} and old == {"tt_upper_coil": 1}
    changed, _ = _changes({"tt_date": "2026-08-18"}, {"tt_date": "2026-03-08"}, overwrite=True)
    assert changed == {"tt_date": "2026-08-18"}


def test_the_localization_block_would_be_left_alone_once_someone_filled_it():
    """The policy exists even though nothing derives the block today."""
    derived = {"tt_local_site1": "FDI", "tt_local_site_side1": 2, "tt_local_site_add1": 0, "tt_yn": 1}
    rc = {f: "" for f in LOCALIZATION_FIELDS}
    rc["tt_local_site_cmap1"] = "6.6"
    changed, _ = _changes(derived, rc)
    assert changed == {"tt_yn": 1}
    rc["tt_local_site_cmap1"] = ""
    changed, _ = _changes(derived, rc)
    assert set(changed) == set(derived)


def test_a_new_record_takes_everything():
    derived = {"tt_yn": 1, "tt_tp_tsicip_note": TOKEN_A, "tt_tp_protocol___1": 1}
    changed, old = _changes(derived, None)
    assert changed == derived and all(v is None for v in old.values())


# ---------------------------------------------------------------------------
# Through the exporter
# ---------------------------------------------------------------------------

_TMS_VALUES = ["cortex", "t_sici_p_1_0_ms", "tsicip_completion", "t_sici_p_cycles_n",
               "asici1000_completion", "a_sici_1000_cycles_n"]


def _redcap_world(directory: Path, rows: list[dict], *, tt_fields=None):
    directory.mkdir(parents=True, exist_ok=True)
    tt_fields = list(TT_EXPORT_COLS) if tt_fields is None else tt_fields
    cols = ["record_id", "redcap_event_name", "redcap_repeat_instance", "tt_test_date",
            "tt_operator"] + tt_fields + _TMS_VALUES
    export = directory / "export.csv"
    with open(export, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for row in rows:
            w.writerow({"record_id": "042", "redcap_event_name": "baseline_arm_2",
                        "tt_test_date": VISIT_DATE_ISO, "tt_operator": "AD", "cortex": "1", **row})
    dictionary = directory / "dict.csv"
    with open(dictionary, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Variable / Field Name", "Form Name"])
        w.writerow(["tt_test_date", "tms_testing"])
        w.writerow(["tt_operator", "tms_testing"])
        for field in sorted({c.split("___")[0] for c in tt_fields}):
            w.writerow([field, "tms_testing"])
        for field in _TMS_VALUES:
            w.writerow([field, "tms_values"])
    template = directory / "template.csv"
    with open(template, "w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerow(["record_id", "redcap_event_name", "tt_test_date", "tt_operator"]
                               + tt_fields + _TMS_VALUES)
    return export, dictionary, template


def _run(tmp_path, visits, rc_rows=({},), *, mem=True, **kwargs):
    files = _redcap_world(tmp_path / "redcap", list(rc_rows), tt_fields=kwargs.pop("tt_fields", None))
    mem_files = None
    if mem:
        folder = tmp_path / "mem"
        folder.mkdir(exist_ok=True)
        mem_files = {}
        for token, body in (
            (TOKEN_A, _mem(csp=True)),
            (TOKEN_B, _mem(tsici_lines=False, tsici_block=None, tsicf=False, asici=None, awiszus=True)),
        ):
            path = folder / f"SNBR-042-{token}.MEM"
            path.write_text("".join(body), encoding="utf-8")
            mem_files[path.name] = path
    return generate_redcap_import(pd.DataFrame(visits), *files, tmp_path / "out",
                                  mem_files=mem_files, xlsx_index={}, **kwargs)


def test_the_testing_form_reaches_the_import_as_integers_and_text(tmp_path):
    import_df, path, summary = _run(tmp_path, [_row()])
    row = import_df.iloc[0]
    assert row["record_id"] == "042"
    assert row["tt_yn"] == 1 and row["tt_date"] == VISIT_DATE_ISO
    assert row["tt_upper___1"] == 1 and row["tt_upper_coil"] == 1
    assert row["tt_tp_protocol___1"] == 1 and row["tt_tp_tsicip_cycle___2"] == 1
    assert row["tt_tp_tsicip_note"] == TOKEN_A and row["tt_test_ra"] == "LP"
    assert row["t_sici_p_1_0_ms"] == 55.0            # the values still come through
    text = path.read_text(encoding="utf-8")
    assert ".0," not in text.replace("55.0,", "")     # radios/boxes never "1.0"
    report = summary["tms_testing"]
    assert report["visits"] == 1 and report["rows_written"] == 1 and report["cells_filled"] > 5
    assert report["not_in_dictionary"] == []
    assert summary["quality_checks"]["status"] == "PASS"


def test_fields_already_right_are_not_resent(tmp_path):
    rc = {"tt_yn": "1", "tt_date": VISIT_DATE_ISO, "tt_upper_yn": "1", "tt_upper___1": "1",
          "tt_upper_coil": "1", "tt_tp_protocol___1": "1", "tt_tp_tsicip_cycle___2": "1",
          "tt_tp_tsicip_isis___1": "1", "tt_tp_tsicip_note": "my note", "tt_test_ra": "AD",
          "tt_tp_protocol___2": "1", "tt_tp_protocol___3": "1", "tt_tp_protocol___5": "1",
          "tt_tp_tsicfp_note": "x", "tt_tp_asici_note": "x", "tt_tp_csp_note": "x",
          "tt_tp_asici_cycle___1": "1", "t_sici_p_1_0_ms": "55",
          "tsicip_completion": "1", "t_sici_p_cycles_n": "10",
          "asici1000_completion": "1", "a_sici_1000_cycles_n": "6"}
    import_df, _, summary = _run(tmp_path, [_row()], rc_rows=[rc])
    assert import_df.empty
    assert summary["tms_testing"]["rows_written"] == 0


def test_a_coordinators_entry_is_corrected_or_kept_by_kind_in_overwrite_mode(tmp_path):
    rc = {"tt_upper_coil": "2", "tt_tp_tsicip_cycle___1": "1", "tt_tp_tsicip_note": "TP2C30426B",
          "tt_tp_protocol___4": "1", "tt_date": "2026-03-08"}
    import_df, _, _ = _run(tmp_path, [_row()], rc_rows=[rc], overwrite=True)
    row = import_df.iloc[0]
    assert row["tt_upper_coil"] == 1                              # radio corrected
    assert row["tt_tp_tsicip_cycle___2"] == 1 and row["tt_tp_tsicip_cycle___1"] == 0   # choice
    assert row["tt_date"] == VISIT_DATE_ISO                       # date corrected
    assert pd.isna(row.get("tt_tp_tsicip_note"))                  # text kept
    assert "tt_tp_protocol___4" not in import_df.columns or pd.isna(row["tt_tp_protocol___4"])  # never unticked


def test_the_form_is_filled_even_when_the_values_row_is_on_the_other_cortex(tmp_path):
    """The form is per visit; the values diff still needs the cortex to match."""
    import_df, _, summary = _run(tmp_path, [_row("L")], rc_rows=[{"cortex": "2"}])
    row = import_df.iloc[0]
    assert row["tt_upper___1"] == 1
    assert "t_sici_p_1_0_ms" not in import_df.columns
    assert summary["matched"] == 0


def test_a_visit_on_both_cortices_fills_both_upper_boxes_on_its_one_row(tmp_path):
    visits = [_row("L", side="R"), _row("R", side="L", token=TOKEN_B)]
    import_df, _, _ = _run(tmp_path, visits, rc_rows=[{"cortex": ""}])
    row = import_df.iloc[0]
    assert row["tt_upper___1"] == 1 and row["tt_upper___2"] == 1
    assert row["tt_em_protocol___12"] == 1 and row["tt_em_rmt_method"] == 2   # the PEST file


def test_several_redcap_rows_on_one_date_are_left_for_manual_entry(tmp_path):
    rows = [{"cortex": "1"}, {"redcap_event_name": "baseline_arm_3", "cortex": ""}]
    import_df, _, summary = _run(tmp_path, [_row()], rc_rows=rows)
    assert not any(c.startswith("tt_") for c in import_df.columns)
    assert summary["tms_testing"]["several_rows"] == [{"record_id": "042", "date": VISIT_DATE_ISO}]
    assert any("several rows" in w for w in summary["quality_checks"]["warnings"])


def test_a_repeating_event_is_left_for_manual_entry(tmp_path):
    rows = [{"redcap_event_name": "additional_followu_arm_2", "redcap_repeat_instance": "1"}]
    import_df, _, summary = _run(tmp_path, [_row()], rc_rows=rows)
    assert not any(c.startswith("tt_") for c in import_df.columns)
    assert any("repeating event" in w and "TMS Testing" in w
               for w in summary["quality_checks"]["warnings"])


def test_without_a_mem_folder_only_the_row_facts_are_written(tmp_path):
    import_df, _, summary = _run(tmp_path, [_row()], mem=False)
    row = import_df.iloc[0]
    assert row["tt_tp_protocol___1"] == 1 and row["tt_upper___1"] == 1
    assert "tt_tp_tsicip_note" not in import_df.columns
    assert "tt_test_ra" not in import_df.columns
    assert any("No MEM folder" in w and "TMS Testing" in w
               for w in summary["quality_checks"]["warnings"])


def test_the_dictionary_decides_which_fields_exist(tmp_path):
    import_df, _, summary = _run(tmp_path, [_row()], tt_fields=["tt_yn", "tt_upper___1"])
    assert set(c for c in import_df.columns if c.startswith("tt_")) == {"tt_yn", "tt_upper___1"}
    assert "tt_tp_protocol" in summary["tms_testing"]["not_in_dictionary"]
    assert summary["quality_checks"]["status"] == "PASS"


def test_the_match_key_and_unknown_fields_are_never_written(tmp_path):
    import_df, path, _ = _run(tmp_path, [_row()])
    assert "tt_test_date" not in import_df.columns and "tt_operator" not in import_df.columns
    assert "tt_test_date" not in path.read_text(encoding="utf-8").split("\n")[0]


def test_a_detail_the_form_cannot_hold_is_a_warning(tmp_path):
    _, _, summary = _run(tmp_path, [_row(T_SICI_isi_n=1)])
    assert any("ISI menu 1 has no box" in w for w in summary["quality_checks"]["warnings"])


def test_the_change_report_carries_the_form(tmp_path):
    pytest.importorskip("openpyxl")
    from openpyxl import load_workbook

    _, _, summary = _run(tmp_path, [_row()], rc_rows=[{"tt_upper_coil": "2"}],
                         xlsx_report_dir=tmp_path / "xlsx", overwrite=True)
    ws = load_workbook(summary["xlsx_report_path"]).active
    header = [c.value for c in ws[1]]
    assert "tt_upper_coil" in header and "tt_tp_tsicip_note" in header


def test_int_columns_cover_every_box_and_radio():
    assert all("___" in c or c.endswith(("_yn", "_coil", "_rmt", "_rmt_method"))
               or c.startswith("tt_local_site_side") or c.startswith("tt_local_site_add")
               for c in TT_INT_COLS)
    assert "tt_tp_tsicip_note" not in TT_INT_COLS and "tt_date" not in TT_INT_COLS


# ---------------------------------------------------------------------------
# Which recording the TMS Values row stands for
# ---------------------------------------------------------------------------

def test_fdi_outranks_the_other_hand_muscles_whatever_the_file_order(tmp_path):
    """SNBR-096, 10/01/2025: file B was ADM, file C was FDI, and REDCap holds FDI."""
    adm = _row("L", "ADM", "R", token=TOKEN_B)
    fdi = _row("L", "FDI", "R", token="TP3C60818C")
    for isi in TSICI_ISIS[:6]:
        adm[f"T_SICI_{isi}"] = 70.0
    import_df, _, summary = _run(tmp_path, [adm, fdi], rc_rows=[{"cortex": "1"}])
    assert import_df.iloc[0]["t_sici_p_1_0_ms"] == 55.0        # the FDI value
    assert summary["skipped_targets"] == ["Right ADM"]


@pytest.mark.parametrize("muscle,rank", [("FDI", 0), ("APB", 1), ("ADM", 1), ("TA", 2), (None, 3)])
def test_target_rank(muscle, rank):
    from reports.redcap_exporter import target_rank

    assert target_rank(muscle) == rank


# ---------------------------------------------------------------------------
# The coil header
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text,coil", [
    ("TMS Coil:\tMagStim D70^2", "D70^2"),
    ("TMS Coil:\tMagStim D70", "D70"),
    ("TMS Coil:\tMagStim Double Cone", "DCC"),
    ("TMS Coil:\tDCC", "DCC"),
    ("TMS Coil:\tMagStim 90mm", "90mm"),
    ("TMS Coil:\tunknown brand", None),
])
def test_the_coil_header_names_every_coil_the_lab_owns(text, coil):
    assert _extract_tms_coil(text) == coil


def test_the_panel_names_what_the_form_got():
    from gui.redcap_panel import tms_testing_lines

    text = tms_testing_lines({
        "visits": 12, "rows_written": 4, "cells_filled": 30, "cells_changed": 2,
        "mem_folder": False, "several_rows": [{"record_id": "133", "date": "2025-03-14"}],
        "unmapped": [{"record_id": 5, "date": "2024-02-13", "detail": "x"}],
        "not_in_dictionary": ["tt_em_protocol"],
    })
    assert "12 visits read, 4 rows written (30 fields filled, 2 corrected)" in text
    assert "no MEM folder" in text and "record 133 2025-03-14" in text
    assert "1 TMS Testing detail" in text and "tt_em_protocol" in text
    assert tms_testing_lines({}) == ""
