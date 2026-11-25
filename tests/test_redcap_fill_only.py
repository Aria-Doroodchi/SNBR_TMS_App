"""Fill-only (the default) against overwrite mode in the REDCap export.

The lab's choice of 2026-10-28: while the hand entries are being checked, the
export writes only what REDCap holds nothing for. ``overwrite=True`` is the
switch on the REDCap page that also corrects differing values; it is greyed
out until a REDCap data export is found in the data directory. "Include new
participants" is the other switch (``include_new_ids``).
"""

from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from processing.redcap_testing import testing_changes as _changes
from tests.test_tms_testing_export import TOKEN_A, VISIT_DATE_ISO, _row, _run


# ---------------------------------------------------------------------------
# processing.redcap_testing.testing_changes
# ---------------------------------------------------------------------------

def test_fill_only_leaves_an_answered_choice_group_alone():
    rc = {"tt_tp_tsicip_cycle___1": "0", "tt_tp_tsicip_cycle___2": "1"}
    assert _changes({"tt_tp_tsicip_cycle___1": 1}, rc) == ({}, {})
    changed, _ = _changes({"tt_tp_tsicip_cycle___1": 1}, rc, overwrite=True)
    assert changed == {"tt_tp_tsicip_cycle___1": 1, "tt_tp_tsicip_cycle___2": 0}


def test_fill_only_ticks_an_unanswered_choice_group():
    rc = {"tt_tp_tsicip_cycle___1": "0", "tt_tp_tsicip_cycle___2": "0"}
    changed, _ = _changes({"tt_tp_tsicip_cycle___1": 1}, rc)
    assert changed == {"tt_tp_tsicip_cycle___1": 1}


def test_fill_only_keeps_a_differing_radio_or_date_and_fills_a_blank_one():
    rc = {"tt_upper_coil": "2", "tt_date": "2026-03-08", "tt_em_rmt": ""}
    derived = {"tt_upper_coil": 1, "tt_date": VISIT_DATE_ISO, "tt_em_rmt": 1}
    changed, _ = _changes(derived, rc)
    assert changed == {"tt_em_rmt": 1}
    changed, _ = _changes(derived, rc, overwrite=True)
    assert changed == {"tt_upper_coil": 1, "tt_date": VISIT_DATE_ISO, "tt_em_rmt": 1}


def test_presence_boxes_and_text_behave_the_same_in_both_modes():
    rc = {"tt_tp_protocol___1": "0", "tt_tp_protocol___2": "1", "tt_tp_tsicip_note": "mine"}
    derived = {"tt_tp_protocol___1": 1, "tt_tp_tsicip_note": TOKEN_A}
    for overwrite in (False, True):
        changed, _ = _changes(derived, rc, overwrite=overwrite)
        assert changed == {"tt_tp_protocol___1": 1}


# ---------------------------------------------------------------------------
# reports.redcap_exporter
# ---------------------------------------------------------------------------

def test_fill_only_is_the_default_and_corrects_nothing(tmp_path):
    rc = {"t_sici_p_1_0_ms": "40", "tt_upper_coil": "2", "tt_tp_tsicip_cycle___1": "1"}
    import_df, _, summary = _run(tmp_path, [_row()], rc_rows=[rc])
    row = import_df.iloc[0]
    assert "t_sici_p_1_0_ms" not in import_df.columns            # 55 vs 40 kept
    assert "tt_upper_coil" not in import_df.columns              # 1 vs 2 kept
    assert "tt_tp_tsicip_cycle___2" not in import_df.columns     # answered group kept
    assert row["t_sici_p_cycles_n"] == 10 and row["tt_upper___1"] == 1   # blanks filled
    assert summary["overwrite"] is False and summary["cells_changed"] == 0
    assert summary["tms_testing"]["cells_changed"] == 0


def test_overwrite_corrects_values_and_the_form(tmp_path):
    rc = {"t_sici_p_1_0_ms": "40", "tt_upper_coil": "2", "tt_tp_tsicip_cycle___1": "1"}
    import_df, _, summary = _run(tmp_path, [_row()], rc_rows=[rc], overwrite=True)
    row = import_df.iloc[0]
    assert row["t_sici_p_1_0_ms"] == 55.0
    assert row["tt_upper_coil"] == 1
    assert row["tt_tp_tsicip_cycle___2"] == 1 and row["tt_tp_tsicip_cycle___1"] == 0
    assert summary["overwrite"] is True and summary["cells_changed"] >= 1


def test_a_matching_value_is_not_resent_in_either_mode(tmp_path):
    rc = {"t_sici_p_1_0_ms": "55", "tsicip_completion": "1"}
    for overwrite in (False, True):
        import_df, _, _ = _run(tmp_path / str(overwrite), [_row()], rc_rows=[rc], overwrite=overwrite)
        assert "t_sici_p_1_0_ms" not in import_df.columns


# ---------------------------------------------------------------------------
# The REDCap page
# ---------------------------------------------------------------------------

@pytest.fixture
def redcap_panel(tk_root):
    from gui.controller import AppController
    from gui.redcap_panel import RedcapPanel

    panel = RedcapPanel(tk_root, AppController(), on_next=lambda: None, on_back=lambda: None)
    yield panel
    panel.destroy()


def test_the_overwrite_switch_is_greyed_out_without_a_redcap_export(redcap_panel, tmp_path):
    redcap_panel._data_var.set(str(tmp_path))
    assert redcap_panel._overwrite_switch.cget("state") == "disabled"
    assert not redcap_panel._overwrite.get()
    assert "Greyed out" in redcap_panel._overwrite_hint.cget("text")

    (tmp_path / "SNBR_DATA_2026-10-28_1449.csv").write_text("record_id\n", encoding="utf-8")
    redcap_panel._data_var.set(str(tmp_path) + "/")   # a change fires the trace
    assert redcap_panel._overwrite_switch.cget("state") == "normal"

    redcap_panel._overwrite.set(True)
    redcap_panel._data_var.set("")
    assert redcap_panel._overwrite_switch.cget("state") == "disabled"
    assert not redcap_panel._overwrite.get()           # turned back off, not just greyed


def test_the_page_passes_both_switches_to_the_export(redcap_panel, monkeypatch, tmp_path):
    seen = {}

    def fake_export(**kwargs):
        seen.update(kwargs)
        return {"rows_changed": 0, "quality_checks": {}, "overwrite": kwargs["overwrite"]}

    monkeypatch.setattr(redcap_panel._controller, "run_redcap_export", fake_export)
    monkeypatch.setattr(redcap_panel, "_on_success", lambda summary: None)
    (tmp_path / "SNBR_DATA_2026-10-28_1449.csv").write_text("record_id\n", encoding="utf-8")
    for var in (redcap_panel._data_var, redcap_panel._dict_var,
                redcap_panel._template_var, redcap_panel._export_var):
        var.set(str(tmp_path))
    redcap_panel._overwrite.set(True)
    redcap_panel._include_new_ids.set(True)
    redcap_panel._generate_worker(str(tmp_path), str(tmp_path), str(tmp_path), str(tmp_path),
                                  True, None, True)
    assert seen["overwrite"] is True and seen["include_new_ids"] is True


def test_the_result_line_names_the_mode(redcap_panel):
    from gui.theme import SUCCESS_COLOR  # noqa: F401  (the page imports it)

    redcap_panel._on_success({"rows_changed": 0, "quality_checks": {}, "overwrite": False})
    assert "fill-only" in redcap_panel._status_var.get()
    redcap_panel._on_success({"rows_changed": 3, "cells_filled": 5, "cells_changed": 1,
                              "quality_checks": {}, "overwrite": True})
    assert "overwrite mode" in redcap_panel._status_var.get()


def test_redcap_data_available():
    from gui.controller import AppController

    assert not AppController.redcap_data_available("")
    assert not AppController.redcap_data_available(r"C:\no\such\folder")
    data_dir = Path(__file__).resolve().parents[1] / "tests"
    assert not AppController.redcap_data_available(str(data_dir))
