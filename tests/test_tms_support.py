"""Headless checks for the GUI's TMS helpers: ``gui.tms_support`` and the controller's TMS methods.

No Tk here (the panels are covered by test_tms_send_gui.py): date parsing, the status and summary text, the
newest-archive rule (V4), Quick Start's send when TMS is not set up (V3) and which frame the send uses.
"""

from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from gui import tms_support  # noqa: E402
from gui.controller import AppController  # noqa: E402
from tms_send import sender  # noqa: E402
from tms_send import settings as tms_settings  # noqa: E402
from tms_send.model import (CHECK_FAIL, DeliveryStatus, LEVEL_ERROR, LEVEL_OK, SendResult,  # noqa: E402
                            SentVisit, Visit)

VISIT = Visit("SNBR", 195, dt.date(2026, 11, 27))


@pytest.fixture
def configured(tmp_path):
    made = {}
    for name in ("archive", "outbox", "receipts"):
        made[name] = tmp_path / name
        made[name].mkdir()
    items = tms_settings.save_folders(made["archive"], made["outbox"], made["receipts"])
    assert not any(i.level == CHECK_FAIL for i in items)
    return made


def _ok(*, later=0, slide_errors=()):
    return SendResult(level=LEVEL_OK, headline="Sent 1 visit.", later=later,
                      sent=[SentVisit(visit=VISIT, bundle=VISIT.base, version=1,
                                      slide_errors=list(slide_errors))])


# ---- dates -------------------------------------------------------------------------------------

@pytest.mark.parametrize("text, expected", [
    ("2026-01-05", dt.date(2026, 1, 5)),
    (" 2026-11-27 ", dt.date(2026, 11, 27)),
    ("12/01/2026", None), ("20260105", None), ("5 Jan 2026", None), ("2026-1-5", None),
    ("2026-02-30", None), ("", None), ("soon", None),
])
def test_the_start_date_is_iso_only(text, expected):
    assert tms_support.parse_iso_date(text) == expected


def test_visit_dates_still_accept_the_other_formats():
    assert tms_support.parse_date_text("27/11/2026") == dt.date(2026, 11, 27)


# ---- status and summary text -------------------------------------------------------------------

def test_expired_deliveries_get_their_own_status_line():
    status = DeliveryStatus()
    status.expired = ["SNBR-195 (20 Oct 2026)", "CNP-012 (21 Oct 2026)"]

    lines = tms_support.status_lines(status)

    assert lines[-1] == ("Never delivered (removed after 30 days): SNBR-195 (20 Oct 2026), "
                         "CNP-012 (21 Oct 2026). Use Resend a visit…")


def test_a_status_without_the_expired_field_or_with_none_adds_no_line():
    plain = DeliveryStatus()
    assert not any("Never delivered" in line for line in tms_support.status_lines(plain))

    class Old:                                   # a backend from before DeliveryStatus.expired
        last_send_at = None
        last_send_visits = []
        waiting = []
        oldest_waiting_days = 0.0
        delivered_7d = 0
        failed = []

    assert not any("Never delivered" in line for line in tms_support.status_lines(Old()))


def test_the_summary_says_how_many_wait_and_which_slides_failed():
    level, lines = tms_support.summary_lines(_ok(later=1, slide_errors=["Slide 2"]))

    assert level == "ok"
    assert lines == [
        "Sent 1 visit.", "Visits: SNBR-195 (27 Nov 2026)", "1 more visit will go on the next send.",
        "Some slides could not be drawn for: SNBR-195 (27 Nov 2026). The details are in the log."]
    assert tms_support.summary_lines(_ok())[1] == ["Sent 1 visit.", "Visits: SNBR-195 (27 Nov 2026)"]
    assert "3 more visits will go on the next send." in tms_support.summary_lines(_ok(later=3))[1]


def test_the_result_box_and_the_summary_share_their_wording():
    assert tms_support.LATER_TEXT.format(count=2, visits="visits") == "2 more visits will go on the next send."


# ---- V4: the newest-archive prefill -------------------------------------------------------------

def _csv(folder: Path, name: str) -> Path:
    path = folder / name
    path.write_text("Study,ID,Date\n")
    return path


def test_the_newest_archive_is_offered_only_for_a_file_directly_in_the_archive_folder(
        configured, monkeypatch):
    controller = AppController()
    old = _csv(configured["archive"], "df_20261101000000.csv")
    new = _csv(configured["archive"], "df_20261127000000.csv")
    monkeypatch.setattr(sender, "pick_archive", lambda folder: sender.ArchiveChoice(path=new))

    assert controller.tms_newest_archive(str(old)) == str(new)

    sub = configured["archive"] / "old_runs"
    sub.mkdir()
    in_sub = _csv(sub, "df_20260101000000.csv")
    monkeypatch.setattr(sender, "pick_archive",
                        lambda folder: pytest.fail("a subfolder is somebody's own choice: do not look"))
    assert controller.tms_newest_archive(str(in_sub)) is None


def test_no_prefill_when_tms_results_are_not_set_up(tmp_path, monkeypatch):
    controller = AppController()
    somewhere = _csv(tmp_path, "df_20261101000000.csv")
    monkeypatch.setattr(sender, "pick_archive", lambda folder: pytest.fail("not set up: do not look"))

    assert controller.tms_newest_archive(str(somewhere)) is None


# ---- V3: Quick Start without TMS set up ---------------------------------------------------------

def test_quick_start_send_without_setup_does_nothing_and_leaves_no_trace(monkeypatch):
    controller = AppController()
    monkeypatch.setattr(controller, "tms_export_all_send",
                        lambda *a, **k: pytest.fail("not set up: no attempt"))
    controller.set_last_send_result(_ok())
    summary = {}

    controller._quick_start_send(summary, status=lambda text: pytest.fail("no progress text"))

    assert summary == {"tms_send": None, "tms_send_note": ""}
    assert controller.get_last_send_result() is None
    assert tms_support.summary_lines(None, "") is None


def test_quick_start_send_still_honours_the_remembered_untick(configured, monkeypatch):
    tms_settings.save_enabled(False)
    controller = AppController()
    monkeypatch.setattr(controller, "tms_export_all_send", lambda *a, **k: pytest.fail("turned off"))
    summary = {}

    controller._quick_start_send(summary)

    assert summary["tms_send_note"] == tms_support.NOTE_SEND_OFF


# ---- the frame the send uses ---------------------------------------------------------------------

def test_every_send_path_uses_the_archive_frame(configured, monkeypatch):
    from test_outlier_bounds import _make_df

    controller = AppController()
    controller.set_dataframe(_make_df())
    controller.clear_excluded_tests()
    controller.set_outlier_bound("t_sici", None, 2.0)
    seen = {}

    def grab(name):
        def fake(*args, **kwargs):
            frame = args[0] if name != "plan" else args[1]
            seen[name] = frame
            return SendResult(level=LEVEL_OK) if name != "plan" else None
        return fake

    monkeypatch.setattr(sender, "export_all_send", grab("send"))
    monkeypatch.setattr(sender, "plan_for_export_page", grab("plan"))
    settings = controller.tms_settings()

    controller.tms_export_all_send(settings)
    controller.tms_plan_for_export(settings)
    controller._quick_start_send({})

    for name, frame in seen.items():
        assert frame.loc[frame["ID"] == 3, "T_SICI_avg"].tolist() == [5.0], name
    assert set(seen) == {"send", "plan"}


# ---- accept the newest archive --------------------------------------------------------------------

def test_accept_newest_hands_the_newest_df_csv_to_the_backend(configured, monkeypatch):
    controller = AppController()
    _csv(configured["archive"], "df_20261101000000.csv")
    new = _csv(configured["archive"], "df_20261127000000.csv")
    _csv(configured["archive"], "my_notes.csv")
    got = {}

    def accept(path, settings):
        got["path"] = path
        return SendResult(level=LEVEL_OK, headline="Accepted.")

    monkeypatch.setattr(sender, "accept_archive", accept, raising=False)

    result = controller.tms_accept_newest_archive(controller.tms_settings())

    assert got["path"] == new
    assert result.headline == "Accepted."


def test_accept_newest_with_an_empty_archive_folder_is_a_red_result(configured, monkeypatch):
    controller = AppController()
    monkeypatch.setattr(sender, "accept_archive", lambda *a: pytest.fail("nothing to accept"),
                        raising=False)

    result = controller.tms_accept_newest_archive(controller.tms_settings())

    assert result.level == LEVEL_ERROR
    assert result.headline == tms_support.MSG_ACCEPT_NONE


def test_accept_newest_without_the_backend_function_does_not_crash(configured, monkeypatch):
    controller = AppController()
    monkeypatch.delattr(sender, "accept_archive", raising=False)

    result = controller.tms_accept_newest_archive(controller.tms_settings())

    assert result.level == LEVEL_ERROR
    assert result.headline == tms_support.MSG_ACCEPT_UNAVAILABLE
