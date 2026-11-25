"""handoff/visits.py -- which visits a "Prepare reports for new visits" run reports.

Built on the synthetic records of ``tests/_clinical_fixtures.py`` (nothing
real). Pinned: the key matches the report file name, patients only (with the
visit's own rows deciding), the visit count that picks the graph menu, the
fingerprint that decides whether a waiting report is rebuilt, and the plan.
"""

from __future__ import annotations

import pytest

from handoff.visit_list import HandoffState, VisitEntry, VisitKey, ExportRecord, SentRecord
from handoff.visits import (
    MENU_MULTI_VISIT, MENU_ONE_VISIT, SKIP_CONTROL, SKIP_UNTYPED, choose_graphs, data_visits,
    plan_run,
)
from processing.df_builder import build_mem_dataframe
from tests._clinical_fixtures import record


def _visits(records):
    return {v.key: v for v in data_visits(build_mem_dataframe(records))}


def _key(study, pid, date):
    return VisitKey.make(study, pid, date)


def test_one_visit_per_participant_and_date_keyed_like_the_report_file():
    visits = _visits([
        record(80, "22/04/2024", 96.5),
        record(80, "22/04/2024", 90.0, cortex="R", side="L"),   # second target, same visit
        record(80, "18/08/2026", 95.2),
        record(3, "05/03/2026", 70.0, study="NIALS"),
    ])
    assert set(visits) == {
        _key("SNBR", 80, "22/04/2024"), _key("SNBR", 80, "18/08/2026"),
        _key("NIALS", 3, "05/03/2026"),
    }
    follow_up = visits[_key("SNBR", 80, "18/08/2026")]
    assert follow_up.report_name == "report_SNBR_080_20260818.pdf"
    assert follow_up.visit_number == 2 and follow_up.menu == MENU_MULTI_VISIT
    assert visits[_key("SNBR", 80, "22/04/2024")].menu == MENU_ONE_VISIT
    assert visits[_key("NIALS", 3, "05/03/2026")].report_name == "report_NIALS_003_20260305.pdf"


def test_numbers_repeating_across_studies_are_counted_apart():
    visits = _visits([
        record(3, "01/03/2026", 88.0),
        record(3, "05/03/2026", 70.0, study="NIALS"),
    ])
    assert visits[_key("NIALS", 3, "05/03/2026")].visit_number == 1, (
        "SNBR-003's visit is someone else's, not NIALS-003's first"
    )


def test_patients_only_with_the_visits_own_rows_deciding():
    visits = _visits([
        record(80, "22/04/2024", 96.5, subject_type="Control"),
        record(80, "18/08/2026", 95.2, subject_type="Patient"),
        record(81, "01/02/2026", 90.0, subject_type="Control"),
        record(82, "01/02/2026", 90.0, subject_type=None),
        record(82, "01/05/2026", 91.0, subject_type=None),
        record(83, "01/02/2026", 90.0, subject_type="Patient"),
        record(83, "01/05/2026", 91.0, subject_type=None),
        # One visit whose rows disagree: a patient wins.
        record(84, "01/05/2026", 91.0, subject_type="Control"),
        record(84, "01/05/2026", 92.0, subject_type="Patient", cortex="R", side="L"),
    ])
    assert visits[_key("SNBR", 80, "22/04/2024")].skip_reason == SKIP_CONTROL
    assert visits[_key("SNBR", 80, "18/08/2026")].is_patient
    assert visits[_key("SNBR", 81, "01/02/2026")].skip_reason == SKIP_CONTROL
    assert visits[_key("SNBR", 82, "01/05/2026")].skip_reason == SKIP_UNTYPED
    assert visits[_key("SNBR", 83, "01/05/2026")].is_patient, "falls back to the latest typed visit"
    assert visits[_key("SNBR", 84, "01/05/2026")].is_patient


def test_the_fingerprint_changes_when_a_recording_joins_the_visit():
    before = _visits([record(80, "18/08/2026", 95.2)])
    again = _visits([record(80, "18/08/2026", 95.2)])
    extra = record(80, "18/08/2026", 95.2)
    extra["source_file"] = "SNBR-080-CSP-18082026.MEM"
    after = _visits([record(80, "18/08/2026", 95.2), extra])
    key = _key("SNBR", 80, "18/08/2026")
    assert before[key].fingerprint == again[key].fingerprint, "stable across builds"
    assert after[key].fingerprint != before[key].fingerprint


# -- the plan ----------------------------------------------------------------------

def _state(**entries):
    state = HandoffState()
    for key, entry in entries.items():
        state.entries[entry.key] = entry
    return state


def _export(fp):
    return ExportRecord(file="f.pdf", fingerprint=fp, at="2026-10-20T10:00:00", user="u", machine="m")


def test_the_plan_reports_new_patients_and_leaves_the_rest():
    visits = _visits([
        record(80, "18/08/2026", 95.2),                          # new patient
        record(81, "01/02/2026", 90.0, subject_type="Control"),  # control, first seen
        record(82, "01/02/2026", 90.0, subject_type="Control"),  # control, seen before
        record(83, "01/02/2026", 90.0),                          # waiting, unchanged
        record(84, "01/02/2026", 90.0),                          # waiting, changed
        record(85, "01/02/2026", 90.0),                          # sent
        record(86, "01/02/2026", 90.0),                          # baseline
    ])
    k = {pid: next(key for key in visits if key.number == pid) for pid in range(80, 87)}
    state = _state(
        a=VisitEntry(key=k[82], skipped_reason=SKIP_CONTROL),
        b=VisitEntry(key=k[83], exported=_export(visits[k[83]].fingerprint)),
        c=VisitEntry(key=k[84], exported=_export("stale")),
        d=VisitEntry(key=k[85], exported=_export("x"), sent=SentRecord(file="f", at="", user="", machine="")),
        e=VisitEntry(key=k[86], baseline=True),
    )
    plan = plan_run(list(visits.values()), state)
    assert {v.key.number for v in plan.export} == {80, 84}
    assert [v.key.number for v in plan.regenerate] == [84]
    assert [v.key.number for v in plan.waiting] == [83]
    assert {v.key.number for v in plan.done} == {85, 86}
    assert [(v.key.number, r) for v, r in plan.newly_skipped] == [(81, SKIP_CONTROL)]
    assert [(v.key.number, r) for v, r in plan.still_skipped] == [(82, SKIP_CONTROL)]


def test_a_skipped_control_later_typed_as_a_patient_is_reported():
    visits = _visits([record(81, "01/02/2026", 90.0, subject_type="Patient")])
    key = next(iter(visits))
    plan = plan_run(list(visits.values()), _state(a=VisitEntry(key=key, skipped_reason=SKIP_CONTROL)))
    assert [v.key for v in plan.export] == [key]


@pytest.mark.parametrize("menu, available, expected", [
    (["a", "b", "c"], ["b", "c", "d"], (["b", "c"], ["a"], False)),
    (["a"], ["b", "d"], (["b", "d"], ["a"], True)),
    ([], ["b", "d"], (["b", "d"], [], False)),
])
def test_choose_graphs_is_the_menu_minus_what_has_no_data(menu, available, expected):
    assert choose_graphs(menu, available) == expected
