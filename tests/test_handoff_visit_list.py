"""handoff/visit_list.py -- the two append-only lists the lab and SRI share.

Hermetic: every list lives in ``tmp_path``. What is pinned is what the other
side relies on -- the key a visit is filed under, how the two files fold into
one status, that a OneDrive conflict copy is read rather than lost, and that a
missing folder raises instead of reading as an empty list.
"""

from __future__ import annotations

import json
from datetime import date, datetime

import pytest

from handoff.visit_list import (
    LAB_LIST_NAME, SRI_LIST_NAME, STATUS_BASELINE, STATUS_CLOSED, STATUS_EXPORTED,
    STATUS_NEW, STATUS_SENT, STATUS_SKIPPED, LabList, ListAlreadySetUp, SriList, VisitKey,
    read_state,
)

K80 = VisitKey.make("SNBR", 80, "18/08/2026")
K81 = VisitKey.make("snbr", 81, date(2026, 9, 1))
K82 = VisitKey.make("NIALS", 82, "20260902")


def _lines(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


# -- the key -------------------------------------------------------------------

def test_a_key_is_the_report_file_names_three_facts_normalised():
    assert K80 == VisitKey("SNBR", 80, "20260818")
    assert K81 == VisitKey("SNBR", 81, "20260901"), "study upper-cased, a date object accepted"
    assert VisitKey.make("SNBR", "080", datetime(2026, 8, 18, 14, 5)) == K80
    assert K80.label() == "SNBR-080 18/08/2026"
    assert VisitKey.make("", 7, "01/01/2026").participant_label() == "007"
    assert VisitKey.from_json(K82.to_json()) == K82


def test_a_date_it_cannot_read_is_refused():
    with pytest.raises(ValueError):
        VisitKey.make("SNBR", 80, "18-08-26")


# -- set-up ------------------------------------------------------------------------

def test_set_up_records_each_visit_once_and_never_runs_twice(tmp_path):
    lab = LabList(tmp_path)
    assert lab.set_up([K80, K81, K80]) == 2
    events = _lines(tmp_path / LAB_LIST_NAME)
    assert [e["event"] for e in events] == ["baseline", "baseline", "setup"], (
        "the setup line comes last, so an interrupted set-up can simply be run again"
    )
    assert all({"at", "user", "machine"} <= e.keys() for e in events)

    with pytest.raises(ListAlreadySetUp):
        LabList(tmp_path).set_up([K82])

    state = read_state(tmp_path)
    assert state.is_set_up and state.setup.visits == 2
    assert state.status(K80) == STATUS_BASELINE
    assert state.status(K82) == STATUS_NEW


def test_the_lists_hold_no_patient_identity(tmp_path):
    lab, sri = LabList(tmp_path), SriList(tmp_path)
    lab.set_up([K80])
    lab.record_export(K81, "report_SNBR_081_20260901.pdf", "fp", menu="one_visit", graphs=4)
    sri.record_sent(K81, "report_SNBR_081_20260901.pdf", sha256="ab" * 32, run_id="r", part=1)
    allowed = {"event", "key", "at", "user", "machine", "visits", "file", "fingerprint",
               "menu", "graphs", "sha256", "run_id", "part", "reason"}
    for name in (LAB_LIST_NAME, SRI_LIST_NAME):
        for event in _lines(tmp_path / name):
            assert set(event) <= allowed, set(event) - allowed
            if "key" in event:
                assert set(event["key"]) == {"study", "number", "visit"}


# -- how the two sides fold together ---------------------------------------------------

def test_status_moves_from_exported_to_sent_only_on_the_sri_side(tmp_path):
    lab_dir, sri_dir = tmp_path / "lab", tmp_path / "sri"
    lab_dir.mkdir(); sri_dir.mkdir()
    lab = LabList(lab_dir)
    lab.set_up([])
    lab.record_export(K80, "report_SNBR_080_20260818.pdf", "fp1")
    lab.record_skipped([(K81, "control")])

    state = read_state(lab_dir, sri_dir)
    assert state.status(K80) == STATUS_EXPORTED
    assert [e.key for e in state.awaiting()] == [K80]
    assert state.status(K81) == STATUS_SKIPPED

    SriList(sri_dir).record_sent(K80, "report_SNBR_080_20260818.pdf", run_id="run1", part=2)
    state = read_state(lab_dir, sri_dir)
    assert state.status(K80) == STATUS_SENT
    assert state.entry(K80).sent.part == 2
    assert state.awaiting() == []
    assert state.entry(K80).done


def test_a_later_export_replaces_the_earlier_one_and_the_first_send_stands(tmp_path):
    lab, sri = LabList(tmp_path), SriList(tmp_path)
    lab.record_export(K80, "report_SNBR_080_20260818.pdf", "old")
    lab.record_export(K80, "report_SNBR_080_20260818.pdf", "new")
    sri.record_sent(K80, "f", user="first", at="2026-10-01T09:00:00")
    sri.record_sent(K80, "f", user="second", at="2026-10-02T09:00:00")
    entry = read_state(tmp_path, tmp_path).entry(K80)
    assert entry.exported.fingerprint == "new"
    assert entry.sent.user == "first"


def test_closed_by_sri_is_done_too(tmp_path):
    LabList(tmp_path).record_export(K82, "report_NIALS_082_20260902.pdf", "fp")
    SriList(tmp_path).record_closed(K82, "report_NIALS_082_20260902.pdf", reason="not to send")
    state = read_state(tmp_path, tmp_path)
    assert state.status(K82) == STATUS_CLOSED
    assert state.entry(K82).done


def test_a_onedrive_conflict_copy_is_read_not_lost(tmp_path):
    """Two PCs wrote the lab list before it synced; OneDrive renamed one copy."""
    LabList(tmp_path).record_export(K80, "report_SNBR_080_20260818.pdf", "fp")
    other = tmp_path / "exported_by_lab-LABPC2.jsonl"
    line = {"event": "exported", "key": K81.to_json(), "file": "report_SNBR_081_20260901.pdf",
            "fingerprint": "fp", "at": "2026-10-01T10:00:00", "user": "u", "machine": "LABPC2"}
    other.write_text(json.dumps(line) + "\n", encoding="utf-8")

    state = read_state(tmp_path)
    assert {e.key for e in state.awaiting()} == {K80, K81}
    assert len(state.lab_files) == 2


def test_unreadable_lines_are_counted_not_fatal(tmp_path):
    LabList(tmp_path).record_export(K80, "f", "fp")
    with open(tmp_path / LAB_LIST_NAME, "a", encoding="utf-8") as fh:
        fh.write("{half a line\n")
        fh.write(json.dumps({"event": "exported", "key": {"number": "x"}}) + "\n")
    state = read_state(tmp_path)
    assert state.bad_lines == 2
    assert state.status(K80) == STATUS_EXPORTED


# -- folders -----------------------------------------------------------------------

def test_a_missing_folder_raises_rather_than_reading_as_empty(tmp_path):
    with pytest.raises(FileNotFoundError, match="Lab list folder"):
        read_state(tmp_path / "typo")
    with pytest.raises(FileNotFoundError, match="SRI list folder"):
        read_state(tmp_path, tmp_path / "typo")
    with pytest.raises(FileNotFoundError):
        LabList(tmp_path / "typo").record_export(K80, "f", "fp")
    assert not (tmp_path / "typo").exists(), "a typo'd folder is never created"


def test_no_sri_folder_and_no_sri_file_both_read_as_nothing_sent(tmp_path):
    LabList(tmp_path).record_export(K80, "f", "fp")
    assert read_state(tmp_path, "").status(K80) == STATUS_EXPORTED
    assert read_state(tmp_path, None).sri_files == []
    assert read_state(tmp_path, tmp_path).status(K80) == STATUS_EXPORTED
