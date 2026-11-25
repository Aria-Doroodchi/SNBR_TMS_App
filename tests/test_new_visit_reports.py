"""The lab-to-SRI hand-off, end to end: both apps' controllers, one synced folder.

The analysis app's controller sets the list up, exports reports for the new
patient visits, and is run again after the dispatch app's controller stamped,
packed and marked them sent -- the round trip the two computers make through
OneDrive, played out in ``tmp_path``.

Only the parse is replaced: ``parse_and_build`` returns a frame built from the
synthetic records of ``tests/_clinical_fixtures.py``, so every figure, PDF,
list line and ledger event is the real code's. Nothing here is real data.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pytest

openpyxl = pytest.importorskip("openpyxl")
pypdf = pytest.importorskip("pypdf")

from core.user_settings import KEY_MEM_DIR, save_defaults
from dispatch import settings as ds
from dispatch_gui.controller import DispatchController
from gui.controller import AppController
from handoff.visit_list import LAB_LIST_NAME, SRI_LIST_NAME, ListAlreadySetUp
from processing.df_builder import build_mem_dataframe
from tests._clinical_fixtures import record, records, write_roster

ONE_VISIT = ["visit_table", "profile__t_sici", "profile__csp"]
MULTI_VISIT = ["visit_table", "over_time__t_sici", "profile__t_sici"]
BASELINE_VISITS = 17      # every visit in tests/_clinical_fixtures.records()

NEW_RECORDS = [
    record(80, "20/10/2026", 94.0),                            # SNBR-080's third visit
    record(300, "21/10/2026", 85.0),                           # a new patient's first
    record(301, "21/10/2026", 85.0, subject_type="Control"),
    record(302, "21/10/2026", 85.0, subject_type=None),
]


def _lines(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


@pytest.fixture(autouse=True)
def _close_figures():
    yield
    plt.close("all")


@pytest.fixture
def world(tmp_path, monkeypatch):
    transfer = tmp_path / "pt_report_transfer"
    paths = {
        "list": transfer / "list",
        "reports": transfer / "reports",
        "mem": tmp_path / "mem",
        "identified": tmp_path / "identified",
        "ledger": tmp_path / "sri_share" / "ledger.jsonl",
        "roster": tmp_path / "roster.xlsx",
    }
    for key in ("list", "reports", "mem"):
        paths[key].mkdir(parents=True)
    save_defaults(**{KEY_MEM_DIR: [str(paths["mem"])]})
    write_roster(paths["roster"], rows=[
        ("AA-SNBR-080", "Jane Doe", "1234567"),
        ("SNBR-300", "Pat New", "3000000"),
    ])

    data = {"records": records()}

    def parse_and_build(self):
        self._dataframe = build_mem_dataframe(data["records"])
        return self._dataframe

    monkeypatch.setattr(AppController, "parse_and_build", parse_and_build)
    monkeypatch.setattr(AppController, "_CSV_ARCHIVE_DIR", tmp_path / "no_archive")
    paths["data"] = data
    return paths


def _lab_app(world) -> AppController:
    ctrl = AppController()
    assert ctrl.save_handoff_settings(
        str(world["list"]), str(world["list"]), str(world["reports"]), ONE_VISIT, MULTI_VISIT,
    ) == []
    return ctrl


def _sri_app(world) -> DispatchController:
    ds.save_settings(**{
        ds.KEY_ROSTER_PATH: str(world["roster"]),
        ds.KEY_REPORTS_DIR: str(world["reports"]),
        ds.KEY_IDENTIFIED_DIR: str(world["identified"]),
        ds.KEY_LEDGER_PATH: str(world["ledger"]),
        ds.KEY_LAB_LIST_DIR: str(world["list"]),
        ds.KEY_SRI_LIST_DIR: str(world["list"]),
    })
    return DispatchController()


# -- the analysis app's side ----------------------------------------------------------

def test_nothing_runs_until_the_list_is_set_up_and_set_up_runs_once(world):
    ctrl = _lab_app(world)
    assert any("not set up" in p for p in ctrl.handoff_problems())
    with pytest.raises(ValueError, match="not set up"):
        ctrl.prepare_new_visit_reports()

    result = ctrl.setup_handoff_list()
    assert result["visits"] == BASELINE_VISITS
    assert result["latest"] == "18/08/2026"
    assert ctrl.handoff_problems() == []
    with pytest.raises(ListAlreadySetUp):
        ctrl.setup_handoff_list()

    summary = ctrl.prepare_new_visit_reports()
    assert summary["exported"] == [] and summary["done"] == BASELINE_VISITS, (
        "every visit already in the data counts as sent"
    )
    assert list(world["reports"].iterdir()) == []


def test_new_patient_visits_get_one_report_each_from_their_menu(world):
    ctrl = _lab_app(world)
    ctrl.setup_handoff_list()
    world["data"]["records"] += NEW_RECORDS

    summary = ctrl.prepare_new_visit_reports()

    assert summary["failed"] == []
    by_visit = {item["visit"]: item for item in summary["exported"]}
    assert set(by_visit) == {"SNBR-080 20/10/2026", "SNBR-300 21/10/2026"}
    follow_up, first = by_visit["SNBR-080 20/10/2026"], by_visit["SNBR-300 21/10/2026"]
    assert follow_up["menu"] == "two or more visits"
    assert "T-SICI Over Time" in follow_up["graphs"]
    assert first["menu"] == "one visit"
    assert "T-SICI Over Time" not in first["graphs"]
    assert first["missing"] == ["CSP Profile"], "a menu graph with no data is left out and named"

    files = sorted(p.name for p in world["reports"].iterdir())
    assert files == ["report_SNBR_080_20261020.pdf", "report_SNBR_300_20261021.pdf"], (
        "the dispatch app's own naming, nothing partial left behind"
    )
    for name in files:
        pages = len(pypdf.PdfReader(str(world["reports"] / name)).pages)
        assert pages >= 2, f"{name}: cover plus graphs"

    assert sorted(summary["newly_skipped"]) == [
        ("SNBR-301 21/10/2026", "control"), ("SNBR-302 21/10/2026", "no subject type"),
    ]
    events = _lines(world["list"] / LAB_LIST_NAME)
    assert sum(e["event"] == "exported" for e in events) == 2
    assert sum(e["event"] == "skipped" for e in events) == 2


def test_a_waiting_report_is_left_alone_unless_its_visit_changed(world):
    ctrl = _lab_app(world)
    ctrl.setup_handoff_list()
    world["data"]["records"] += NEW_RECORDS
    ctrl.prepare_new_visit_reports()
    first_bytes = (world["reports"] / "report_SNBR_300_20261021.pdf").stat().st_mtime_ns

    again = ctrl.prepare_new_visit_reports()
    assert again["exported"] == []
    assert sorted(again["waiting"]) == ["SNBR-080 20/10/2026", "SNBR-300 21/10/2026"]
    assert again["newly_skipped"] == [] and again["still_skipped"] == 2, (
        "controls are named once, not on every run"
    )

    late = record(300, "21/10/2026", 85.0, cortex="R", side="L")
    late["source_file"] = "SNBR-300-RCX-21102026.MEM"
    world["data"]["records"].append(late)
    time.sleep(0.05)
    rebuilt = ctrl.prepare_new_visit_reports()
    assert [i["visit"] for i in rebuilt["exported"]] == ["SNBR-300 21/10/2026"]
    assert rebuilt["exported"][0]["regenerated"]
    assert rebuilt["waiting"] == ["SNBR-080 20/10/2026"]
    assert (world["reports"] / "report_SNBR_300_20261021.pdf").stat().st_mtime_ns != first_bytes
    assert sorted(p.name for p in world["reports"].iterdir()) == [
        "report_SNBR_080_20261020.pdf", "report_SNBR_300_20261021.pdf",
    ], "rebuilt over the same file, never a _2 copy"


# -- the round trip --------------------------------------------------------------------

def test_sri_marking_reports_sent_closes_the_loop_for_the_lab(world):
    lab = _lab_app(world)
    lab.setup_handoff_list()
    world["data"]["records"] += NEW_RECORDS
    lab.prepare_new_visit_reports()

    sri = _sri_app(world)
    worklist = sri.load()
    assert {i.report.path.name for i in worklist.proposed()} == {
        "report_SNBR_080_20261020.pdf", "report_SNBR_300_20261021.pdf",
    }
    rows = sri.handoff_rows()
    assert [(r.visit, r.status, r.in_folder) for r in rows] == [
        ("SNBR-300 21/10/2026", "waiting at SRI", True),
        ("SNBR-080 20/10/2026", "waiting at SRI", True),
    ]
    assert "2 waiting to be sent" in sri.handoff_summary()

    batch = sri.prepare_batch(worklist.proposed())
    assert {e.filename for e in batch.entries} == {
        "Jane_Doe_1234567_20261020.pdf", "Pat_New_3000000_20261021.pdf",
    }
    first = next(e for e in batch.entries if e.filename.startswith("Pat_New"))
    sri.mark_sent([first])
    assert sum(e["event"] == "sent" for e in _lines(world["list"] / SRI_LIST_NAME)) == 1

    halfway = lab.prepare_new_visit_reports()
    assert halfway["waiting"] == ["SNBR-080 20/10/2026"]
    assert halfway["done"] == BASELINE_VISITS + 1

    sri.mark_sent(batch.entries)
    sent = [e for e in _lines(world["list"] / SRI_LIST_NAME) if e["event"] == "sent"]
    assert len(sent) == 2, "each report declared once"
    assert all("Jane" not in json.dumps(e) and "1234567" not in json.dumps(e) for e in sent), (
        "the shared list never carries a name or an MRN"
    )

    final = lab.prepare_new_visit_reports()
    assert final["exported"] == [] and final["waiting"] == []
    assert final["done"] == BASELINE_VISITS + 2
    statuses = {row["visit"]: row["status"] for row in lab.handoff_overview()["rows"]}
    assert statuses == {"SNBR-080 20/10/2026": "sent", "SNBR-300 21/10/2026": "sent"}

    # A follow-up recorded after all that is new again, and only it.
    world["data"]["records"].append(record(300, "27/10/2026", 84.0))
    nxt = lab.prepare_new_visit_reports()
    assert [(i["visit"], i["menu"]) for i in nxt["exported"]] == [
        ("SNBR-300 27/10/2026", "two or more visits"),
    ]


# -- the dispatch app's side ----------------------------------------------------------

def test_first_run_does_not_close_what_the_lab_handed_over(world):
    """The ledger's first run closes reports exported before this week. A
    report the lab's list says is waiting must survive that, however old."""
    lab = _lab_app(world)
    lab.setup_handoff_list()
    world["data"]["records"] += NEW_RECORDS
    lab.prepare_new_visit_reports()
    last_month = time.mktime((datetime.now() - timedelta(days=40)).timetuple())
    for path in world["reports"].iterdir():
        os.utime(path, (last_month, last_month))
    stray = world["reports"] / "report_SNBR_081_20260201.pdf"
    stray.write_bytes((world["reports"] / "report_SNBR_300_20261021.pdf").read_bytes())
    os.utime(stray, (last_month, last_month))

    sri = _sri_app(world)
    worklist = sri.load()
    status = {i.report.path.name: i.status for i in worklist.items}
    assert status == {
        "report_SNBR_080_20261020.pdf": "unsent",
        "report_SNBR_300_20261021.pdf": "unsent",
        "report_SNBR_081_20260201.pdf": "closed",
    }, "only the report the lab did not hand over is seeded closed"
    assert sri.seeded_on_first_run == 1


def test_sends_recorded_before_the_list_was_configured_are_copied_onto_it(world):
    lab = _lab_app(world)
    lab.setup_handoff_list()
    world["data"]["records"] += NEW_RECORDS
    lab.prepare_new_visit_reports()

    sri = _sri_app(world)
    sri.settings[ds.KEY_SRI_LIST_DIR] = ""        # not configured yet
    worklist = sri.load()
    batch = sri.prepare_batch(worklist.proposed())
    sri.mark_sent(batch.entries)
    assert not (world["list"] / SRI_LIST_NAME).exists()

    sri.settings[ds.KEY_SRI_LIST_DIR] = str(world["list"])
    sri.load()
    assert sri.handoff_backfilled == 2
    sent = [e for e in _lines(world["list"] / SRI_LIST_NAME) if e["event"] == "sent"]
    ledger_sends = [e for e in sri.ledger.events()[0] if e["event"] == "sent"]
    assert sorted(e["at"] for e in sent) == sorted(e["at"] for e in ledger_sends), (
        "the copy keeps the original declaration's time"
    )
    assert any("copied onto it" in line for line in sri.issues_lines())
    sri.load()
    assert sri.handoff_backfilled == 0, "copied once, not on every load"
    assert lab.prepare_new_visit_reports()["waiting"] == []


def test_a_report_the_lab_listed_but_onedrive_has_not_delivered_is_flagged(world):
    lab = _lab_app(world)
    lab.setup_handoff_list()
    world["data"]["records"] += NEW_RECORDS
    lab.prepare_new_visit_reports()
    (world["reports"] / "report_SNBR_300_20261021.pdf").unlink()

    sri = _sri_app(world)
    sri.load()
    issues = "\n".join(sri.issues_lines())
    assert "The lab exported SNBR-300 21/10/2026" in issues and "still be syncing" in issues
    row = next(r for r in sri.handoff_rows() if r.visit == "SNBR-300 21/10/2026")
    assert not row.in_folder


def test_identified_reports_may_not_land_in_a_folder_shared_with_the_lab(world):
    sri = _sri_app(world)
    values = dict(sri.settings)
    transfer = world["list"].parent
    for inside in (transfer / "identified", world["reports"] / "stamped", world["list"]):
        values[ds.KEY_IDENTIFIED_DIR] = str(inside)
        problems = sri.validate(values)
        assert any("shared with the lab" in p for p in problems), inside
    values[ds.KEY_IDENTIFIED_DIR] = str(world["identified"])
    assert not any("shared with the lab" in p for p in sri.validate(values))
