"""The GUI side of "send TMS results to the clinic": Export row, Settings tab, Welcome line, Finish page and
the File page's newest-archive rule.

Hidden windows only: every panel is built on the session's withdrawn ``tk_root`` (see conftest), nothing is
shown, focused or screenshotted. Worker threads are replaced by synchronous stand-ins where the test is
about what the panel *does* with a result; the two tests that cover the real thread hand-off run the root's
mainloop (withdrawn) until the callback lands. The backend (``tms_send``) is tested in
test_tms_send_export.py / test_tms_send_setup.py; here it is either real on empty temp folders or
replaced by small fakes.
"""

from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

ctk = pytest.importorskip("customtkinter")

from _mainloop import run_mainloop_until  # noqa: E402

from gui import tms_support  # noqa: E402
from gui.controller import AppController  # noqa: E402
from tms_send import OUTBOX_FOLDER_NAME, RECEIPTS_FOLDER_NAME, sender  # noqa: E402
from tms_send import settings as tms_settings  # noqa: E402
from tms_send import status as tms_status  # noqa: E402
from tms_send.model import (CheckItem, FailedVisit, SendPlan, SendResult, SentVisit,  # noqa: E402
                            Visit, LEVEL_ERROR, LEVEL_INFO, LEVEL_OK, CHECK_FAIL, CHECK_OK, CHECK_WARN)

VISIT = Visit("SNBR", 195, dt.date(2026, 11, 27))


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    """A private state/log folder and no real OneDrive."""
    for var in ("OneDriveConsumer", "OneDrive", "OneDriveCommercial"):
        monkeypatch.delenv(var, raising=False)
    home = tmp_path / "tms_home"
    home.mkdir()
    monkeypatch.setenv("SNBR_TMS_SEND_HOME", str(home))
    return home


@pytest.fixture
def folders(tmp_path):
    made = {}
    for name in ("archive", "outbox", "receipts"):
        made[name] = tmp_path / name
        made[name].mkdir()
    return made


@pytest.fixture
def configured(folders):
    """The three TMS folders saved, so ``settings.load().configured`` is True."""
    items = tms_settings.save_folders(folders["archive"], folders["outbox"], folders["receipts"])
    assert not any(i.level == CHECK_FAIL for i in items)
    assert tms_settings.load().configured
    return folders


@pytest.fixture
def controller():
    return AppController()


def _labels(widget):
    out = []
    for child in widget.winfo_children():
        if isinstance(child, ctk.CTkLabel):
            out.append(child.cget("text"))
        out += _labels(child)
    return out


def _ok_result(*visits):
    visits = visits or (VISIT,)
    return SendResult(
        level=LEVEL_OK, headline=sender.sent_headline(len(visits)),
        sent=[SentVisit(visit=v, bundle=v.base, version=1) for v in visits],
    )


class _SyncThread:
    """``threading.Thread`` that runs its target at ``start()`` on the caller's thread."""

    def __init__(self, target=None, args=(), kwargs=None, daemon=None, **_ignored):
        self._target, self._args, self._kwargs = target, args, kwargs or {}

    def start(self):
        self._target(*self._args, **self._kwargs)


@pytest.fixture
def sync_threads(monkeypatch):
    """Run every worker thread of the panels synchronously and deliver ``_post`` at once."""
    import gui.export_panel as export_panel
    import gui.tms_results_tab as tab

    monkeypatch.setattr(export_panel.threading, "Thread", _SyncThread)  # same module object everywhere
    monkeypatch.setattr(export_panel.ExportPanel, "_post", lambda self, cb, *a: cb(*a))
    monkeypatch.setattr(tab.TmsResultsTab, "_post", lambda self, cb, *a: cb(*a))


# ──────────────────────────────────────────────────────────────────────────────
# Export page
# ──────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def export_panel(tk_root, controller):
    from gui.export_panel import ExportPanel

    panel = ExportPanel(tk_root, controller, on_next=lambda: None, on_back=lambda: None)
    yield panel
    panel.destroy()


def test_the_send_row_is_ticked_by_default(export_panel, configured):
    export_panel.refresh()

    assert export_panel._tms_check.get() is True
    assert export_panel._save_tms_default.get() is False
    labels = _labels(export_panel)
    assert "Send TMS results to the clinic" in [
        w.cget("text") for w in export_panel._tms_frame.winfo_children()
        if isinstance(w, ctk.CTkCheckBox)
    ]
    folders_text = export_panel._tms_folders_label.cget("text")
    assert str(configured["archive"]) in folders_text
    assert str(configured["outbox"]) in folders_text
    assert "Settings → TMS Results" in folders_text
    assert any("Settings" in text for text in labels)


def test_a_row_that_is_not_set_up_is_a_neutral_note_not_a_tick(export_panel):
    export_panel.refresh()

    from gui.export_panel import TMS_NOT_SET_UP_NOTE

    assert TMS_NOT_SET_UP_NOTE == "TMS results are not set up on this computer (Settings → TMS Results)."
    assert export_panel._tms_check.get() is False, "no attempt: the row is not ticked even though enabled"
    assert export_panel._tms_cb.cget("state") == "disabled"
    assert export_panel._tms_save_cb.cget("state") == "disabled"
    assert export_panel._tms_folders_label.cget("text") == TMS_NOT_SET_UP_NOTE
    assert export_panel._tms_plan_var.get() == "", "nothing to work out without folders"


def test_a_configured_row_is_enabled_again(export_panel, configured):
    export_panel.refresh()

    assert export_panel._tms_cb.cget("state") == "normal"
    assert export_panel._tms_save_cb.cget("state") == "normal"


def test_unticking_and_saving_as_default_is_remembered(export_panel, controller, configured, tk_root):
    from gui.export_panel import ExportPanel

    export_panel.refresh()
    export_panel._tms_check.set(False)
    export_panel._save_tms_default.set(True)
    export_panel._handle_next()

    assert tms_settings.load().enabled is False

    again = ExportPanel(tk_root, controller, on_next=lambda: None, on_back=lambda: None)
    try:
        again.refresh()
        assert again._tms_check.get() is False
    finally:
        again.destroy()


def test_unticking_without_saving_leaves_the_default_alone(export_panel, configured):
    export_panel.refresh()
    export_panel._tms_check.set(False)
    export_panel._handle_next()

    assert tms_settings.load().enabled is True


def test_the_will_send_line_is_worked_out_off_the_tk_thread(export_panel, controller, configured,
                                                            tk_root, monkeypatch):
    import threading

    seen = {}

    def fake_plan(settings):
        seen["thread"] = threading.current_thread()
        plan = SendPlan()
        from tms_send.model import PlannedVisit, REASON_NEW
        plan.visits = [PlannedVisit(visit=VISIT, reason=REASON_NEW, data_hash="x")]
        return plan

    monkeypatch.setattr(controller, "tms_plan_for_export", fake_plan)

    export_panel.refresh()
    from gui.export_panel import TMS_PLAN_CHECKING

    assert export_panel._tms_plan_var.get() == TMS_PLAN_CHECKING
    assert run_mainloop_until(tk_root, lambda: export_panel._tms_plan_var.get() != TMS_PLAN_CHECKING)
    assert export_panel._tms_plan_var.get() == "Will send: SNBR-195 (27 Nov 2026)"
    assert seen["thread"] is not threading.main_thread()


def test_a_plan_with_a_problem_shows_the_problem_and_the_fix(export_panel, controller, configured,
                                                              monkeypatch, sync_threads):
    plan = SendPlan(problem=sender.MSG_PARTIAL.format(count=3, participants="participants"),
                    what_to_do=sender.TODO_PARTIAL)
    monkeypatch.setattr(controller, "tms_plan_for_export", lambda settings: plan)

    export_panel.refresh()

    text = export_panel._tms_plan_var.get()
    assert "only 3 participants" in text and sender.TODO_PARTIAL in text


def test_an_older_plan_never_overwrites_a_newer_one(export_panel, configured, sync_threads, monkeypatch):
    monkeypatch.setattr(export_panel._controller, "tms_plan_for_export", lambda s: SendPlan())
    export_panel.refresh()
    export_panel._tms_plan_var.set("newest")
    export_panel._show_plan(export_panel._plan_generation - 1, "stale")

    assert export_panel._tms_plan_var.get() == "newest"


# --- Export All with the send ------------------------------------------------

@pytest.fixture
def export_env(export_panel, controller, configured, tmp_path, monkeypatch, sync_threads):
    """CSV + PDF exports go to tmp_path; the send is whatever the test installs on the controller."""
    df = pd.DataFrame({"Study": ["SNBR"], "ID": [195]})
    monkeypatch.setattr(controller, "get_export_dataframe", lambda: df)
    monkeypatch.setattr(controller, "get_report_figures", lambda: [object()])
    targets = {"csv": tmp_path / "out" / "df_test.csv", "pdf": tmp_path / "out" / "report_test.pdf"}
    monkeypatch.setattr(controller, "resolve_export_target", lambda kind, folder, name: str(targets[kind]))

    def fake_render(figures, path):
        Path(path).write_bytes(b"%PDF-1.4 test")

    import reports.pdf_renderer as pdf_renderer
    monkeypatch.setattr(pdf_renderer, "render_figures_to_pdf", fake_render)
    export_panel.refresh()
    export_panel.targets = targets
    return export_panel


def _run_export(panel, csv=True, pdf=True, send=True):
    settings = panel._controller.tms_settings() if send else None
    panel._set_busy(True)
    panel._export_worker("", "", "", "", csv, pdf, settings)


def test_a_send_that_raises_does_not_mark_the_csv_or_pdf_failed(export_env, controller, monkeypatch):
    def boom(settings, progress=None):
        raise RuntimeError("the outbox exploded")

    monkeypatch.setattr(controller, "tms_export_all_send", boom)

    _run_export(export_env)

    assert export_env.targets["csv"].is_file() and export_env.targets["pdf"].is_file()
    status = export_env._status_var.get()
    assert status.startswith("Export complete"), status
    assert "failed" not in status.lower()
    assert str(export_env.targets["csv"]) in status and str(export_env.targets["pdf"]) in status
    box = export_env._send_box
    assert box.level == LEVEL_ERROR
    assert sender.MSG_UNEXPECTED in box.texts
    assert sender.TODO_SUPPORT in box.texts
    assert box.details_visible
    assert controller.get_last_send_result().level == LEVEL_ERROR
    assert export_env._exporting is False, "the page is released again"
    assert export_env._export_btn.cget("state") == "normal"


def test_a_failed_csv_is_still_reported_as_such_and_the_send_still_runs(export_env, controller,
                                                                         monkeypatch):
    monkeypatch.setattr(controller, "resolve_export_target",
                        lambda kind, folder, name: (_ for _ in ()).throw(OSError("disk full")))
    monkeypatch.setattr(controller, "tms_export_all_send", lambda settings, progress=None: _ok_result())

    _run_export(export_env, pdf=False)

    assert export_env._status_var.get().startswith("Export failed")
    assert export_env._send_box.level == LEVEL_OK, "the clinic still gets the visit"


def test_a_good_send_shows_a_green_box_with_the_visits(export_env, controller, monkeypatch):
    progress_seen = []

    def fake_send(settings, progress=None):
        progress("Building slides for SNBR-195 (1 of 1)…", 0, 1)
        progress_seen.append(export_env._status_var.get())
        return _ok_result(VISIT, Visit("CNP", 12, dt.date(2026, 11, 27)))

    monkeypatch.setattr(controller, "tms_export_all_send", fake_send)

    _run_export(export_env)

    assert progress_seen == ["Building slides for SNBR-195 (1 of 1)…"]
    box = export_env._send_box
    assert box.level == LEVEL_OK
    assert box.texts[0] == "Sent 2 visits. They reach the fellow app in about 15 minutes."
    assert "Visits: SNBR-195 (27 Nov 2026), CNP-012 (27 Nov 2026)" in box.texts
    assert not box.details_visible
    assert controller.get_last_send_result().level == LEVEL_OK


def test_nothing_new_is_amber(export_env, controller, monkeypatch):
    monkeypatch.setattr(controller, "tms_export_all_send", lambda settings, progress=None: SendResult(
        level=LEVEL_INFO, headline=sender.MSG_NOTHING_NEW))

    _run_export(export_env)

    assert export_env._send_box.level == LEVEL_INFO
    assert export_env._send_box.texts == [sender.MSG_NOTHING_NEW]


def test_an_unticked_row_sends_nothing_and_leaves_no_box(export_env, controller, monkeypatch):
    called = []
    monkeypatch.setattr(controller, "tms_export_all_send",
                        lambda settings, progress=None: called.append(1))
    controller.set_last_send_result(_ok_result())

    export_env._tms_check.set(False)
    export_env._csv_check.set(True)
    export_env._handle_export()  # real click path, synchronous threads

    assert called == []
    assert export_env._send_box.level == ""
    assert controller.get_last_send_result() is None, "an old send is not repeated on the Finish page"
    assert export_env.targets["csv"].is_file()


def test_not_set_up_never_attempts_a_send_and_shows_no_red(export_panel, controller, tmp_path,
                                                            monkeypatch, sync_threads):
    monkeypatch.setattr(controller, "get_export_dataframe",
                        lambda: pd.DataFrame({"Study": ["SNBR"], "ID": [1]}))
    monkeypatch.setattr(sender, "save_archive",
                        lambda *a, **k: pytest.fail("must not save an archive when not set up"))
    monkeypatch.setattr(controller, "tms_export_all_send",
                        lambda *a, **k: pytest.fail("must not even try to send when not set up"))
    export_panel.refresh()

    # Only the (disabled, unticked) send row: nothing is selected, and that is all it says.
    export_panel._handle_export()
    assert export_panel._status_var.get() == "Nothing selected for export."
    assert export_panel._send_box.level == ""

    # Even a worker that is handed the settings does not send.
    _run_export(export_panel, csv=False, pdf=False)
    assert export_panel._send_box.level == ""
    assert controller.get_last_send_result() is None


def test_export_all_with_a_csv_but_not_set_up_exports_and_stays_quiet_about_tms(
        export_env, controller, monkeypatch, tmp_path):
    tms_settings.save_enabled(True)
    monkeypatch.setattr(controller, "tms_export_all_send",
                        lambda *a, **k: pytest.fail("not set up: no send"))
    # export_env's ``configured`` made the setup; undo it for this test.
    from tms_send.model import TmsSettings
    monkeypatch.setattr(controller, "tms_settings", lambda: TmsSettings(enabled=True))
    export_env.refresh()
    export_env._csv_check.set(True)
    export_env._pdf_check.set(False)

    export_env._handle_export()

    assert export_env.targets["csv"].is_file()
    assert export_env._send_box.level == ""
    assert export_env._status_var.get().startswith("Export complete")


def test_a_send_with_no_data_frame_says_so(export_panel, controller, configured, monkeypatch,
                                           sync_threads):
    monkeypatch.setattr(controller, "get_export_dataframe", lambda: None)
    export_panel.refresh()

    _run_export(export_panel, csv=False, pdf=False)

    from gui.export_panel import TMS_NO_DATA

    assert export_panel._send_box.texts[0] == TMS_NO_DATA


def test_the_tms_row_alone_is_enough_to_click_export(export_env, controller, monkeypatch):
    monkeypatch.setattr(controller, "tms_export_all_send", lambda settings, progress=None: _ok_result())
    export_env._csv_check.set(False)
    export_env._pdf_check.set(False)
    assert export_env._tms_check.get()

    export_env._handle_export()

    assert export_env._send_box.level == LEVEL_OK
    assert not export_env.targets["csv"].exists()
    assert export_env._status_var.get() == _ok_result().headline   # send only: its own headline


def test_with_nothing_ticked_at_all_export_is_refused(export_panel, configured):
    export_panel.refresh()
    export_panel._tms_check.set(False)

    export_panel._handle_export()

    assert export_panel._status_var.get() == "Nothing selected for export."


def test_details_opens_the_log_folder(export_panel, controller, monkeypatch):
    opened = []
    monkeypatch.setattr(tms_support, "open_folder", lambda folder: opened.append(Path(folder)))
    export_panel._send_box.show(SendResult(level=LEVEL_ERROR, headline="Bad.", what_to_do="Fix it."))

    export_panel._send_box._details_btn.invoke()

    assert opened == [sender.log_path().parent]


def test_the_box_names_a_failed_visit_and_what_to_do(export_panel):
    result = SendResult(
        level=LEVEL_ERROR, headline=sender.MSG_VISIT_FAILED.format(label=VISIT.label),
        what_to_do=sender.TODO_VISIT_FAILED,
        failed=[FailedVisit(visit=VISIT, message="x")], later=2,
    )
    export_panel._send_box.show(result)

    texts = export_panel._send_box.texts
    assert texts[0] == "SNBR-195 (27 Nov 2026) could not be sent."
    assert "What to do" in texts and sender.TODO_VISIT_FAILED in texts
    assert "2 more visits will go on the next send." in texts


# ──────────────────────────────────────────────────────────────────────────────
# Settings > TMS Results
# ──────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def tab(tk_root, controller, sync_threads):
    from gui.tms_results_tab import TmsResultsTab

    host = ctk.CTkFrame(tk_root)
    widget = TmsResultsTab(host, controller)
    widget.refresh()
    yield widget
    host.destroy()


def _answers(tab, monkeypatch, *replies):
    """Replace the modal question: record it and answer with the next of *replies* (True = first button)."""
    asked = []
    replies = list(replies)

    def ask(title, text, yes_label, no_label, on_yes, warn=False):
        asked.append((title, text))
        if replies.pop(0):
            on_yes()

    monkeypatch.setattr(tab, "_ask", ask)
    return asked


def test_settings_has_a_tms_results_tab(tk_root, controller):
    from gui.settings_panel import SettingsPanel

    host = ctk.CTkFrame(tk_root)
    panel = SettingsPanel(host, controller, on_back=lambda: None)
    try:
        assert "TMS Results" in panel._tabs._name_list
        panel.select_tab(SettingsPanel.TAB_TMS_RESULTS)
        assert panel._tabs.get() == "TMS Results"
    finally:
        host.destroy()


def test_the_tab_shows_status_folders_start_date_and_the_bridge_names(tab, configured):
    tab.refresh()

    labels = _labels(tab)
    joined = "\n".join(labels)
    assert str(configured["archive"]) in joined
    assert str(configured["outbox"]) in joined
    assert str(configured["receipts"]) in joined
    assert "SNBR, CNP" in joined
    assert tms_support.short_date(dt.date.today()) in joined
    assert tms_support.STATUS_NEVER_SENT in joined
    assert tms_support.STATUS_NONE_WAITING in joined
    assert OUTBOX_FOLDER_NAME in tab._bridge_box.get("1.0", "end")
    assert RECEIPTS_FOLDER_NAME in tab._bridge_box.get("1.0", "end")
    assert tab._setup_note.cget("text") == ""


def test_an_unset_tab_says_to_set_it_up(tab):
    from gui.tms_results_tab import SETUP_NOT_DONE

    assert tab._setup_note.cget("text") == SETUP_NOT_DONE


def test_the_status_block_reports_a_waiting_visit(tab, configured, monkeypatch):
    bundle = configured["outbox"] / "SNBR-195_20261120"
    bundle.mkdir()
    manifest = bundle / "manifest.json"
    manifest.write_text("{}")
    import os
    import time

    old = time.time() - 3 * 86400
    os.utime(manifest, (old, old))

    tab.refresh()

    assert "Waiting for delivery: 1 visit, the oldest for 3 days" in tab._status_label.cget("text")


def test_change_folders_warns_first_and_only_then_opens_the_entries(tab, configured, monkeypatch):
    from gui.tms_results_tab import WARN_TEXT

    asked = _answers(tab, monkeypatch, False)
    tab._on_change_folders()
    assert asked[0][1] == WARN_TEXT
    assert "isn't changed too" in WARN_TEXT
    assert not tab._edit_frame.winfo_manager(), "declining the warning changes nothing"

    _answers(tab, monkeypatch, True)
    tab._on_change_folders()
    assert tab._edit_frame.winfo_manager()
    assert not tab._view_frame.winfo_manager()
    assert tab._folder_vars["outbox"].get() == str(configured["outbox"])


def _edit(tab, monkeypatch, archive, outbox, receipts, start=""):
    _answers(tab, monkeypatch, True)
    tab._on_change_folders()
    tab._folder_vars["archive"].set(str(archive))
    tab._folder_vars["outbox"].set(str(outbox))
    tab._folder_vars["receipts"].set(str(receipts))
    tab._start_var.set(start)


def test_a_bad_folder_is_refused_and_nothing_is_saved(tab, configured, tmp_path, monkeypatch):
    before = tms_settings.load()
    not_a_folder = tmp_path / "a_file.txt"
    not_a_folder.write_text("x")
    _edit(tab, monkeypatch, configured["archive"], not_a_folder, configured["receipts"])
    asked = _answers(tab, monkeypatch)  # no question may be asked: the path exists, it is just not a folder

    tab._on_save()

    assert asked == []
    shown = "\n".join(tab.checks_text())
    assert tms_support.CHECK_SYMBOLS[CHECK_FAIL] in shown
    assert "Outbox" in shown
    assert "Nothing was saved" in tab._message.cget("text")
    assert tab._editing is True, "stays in the editor to fix it"
    after = tms_settings.load()
    assert after.outbox_dir == before.outbox_dir
    assert after.start_date == before.start_date


def test_two_folders_that_are_the_same_are_refused(tab, configured, monkeypatch):
    _edit(tab, monkeypatch, configured["archive"], configured["archive"], configured["receipts"])

    tab._on_save()

    assert "same folder" in "\n".join(tab.checks_text())
    assert tms_settings.load().outbox_dir == configured["outbox"]


def test_a_missing_folder_asks_to_create_it_and_declining_saves_nothing(tab, monkeypatch, folders):
    missing = folders["outbox"].parent / "not_yet"
    _edit(tab, monkeypatch, folders["archive"], missing, folders["receipts"])
    asked = _answers(tab, monkeypatch, False)

    tab._on_save()

    assert len(asked) == 1 and str(missing) in asked[0][1] and "Create it?" in asked[0][1]
    assert not missing.exists()
    assert tms_settings.load().saved is False


def test_a_missing_folder_is_created_and_saved_after_yes(tab, monkeypatch, folders):
    missing = folders["outbox"].parent / "not_yet"
    _edit(tab, monkeypatch, folders["archive"], missing, folders["receipts"])
    _answers(tab, monkeypatch, True)

    tab._on_save()

    assert missing.is_dir()
    saved = tms_settings.load()
    assert saved.configured and saved.outbox_dir == missing
    assert saved.start_date == dt.date.today(), "set when the folders are first saved"
    assert tab._message.cget("text") == "Saved."
    assert tab._view_frame.winfo_manager() and not tab._edit_frame.winfo_manager()
    assert str(missing) in _labels(tab._view_frame)


def test_good_folders_save_without_a_question_and_keep_the_start_date(tab, configured, monkeypatch,
                                                                      folders, tmp_path):
    first = tms_settings.load().start_date
    other = tmp_path / "outbox2"
    other.mkdir()
    _edit(tab, monkeypatch, folders["archive"], other, folders["receipts"])
    asked = _answers(tab, monkeypatch)

    tab._on_save()

    assert asked == []
    saved = tms_settings.load()
    assert saved.outbox_dir == other
    assert saved.start_date == first


def test_the_start_date_can_be_changed_only_in_change_mode_and_must_be_a_date(tab, configured,
                                                                              monkeypatch, folders):
    _edit(tab, monkeypatch, folders["archive"], folders["outbox"], folders["receipts"], start="soon")
    tab._on_save()
    assert "not a date" in tab._message.cget("text")
    assert tms_settings.load().start_date == dt.date.today()

    later = dt.date.today() + dt.timedelta(days=3)
    tab._start_var.set(later.isoformat())
    asked = _answers(tab, monkeypatch)
    tab._on_save()

    assert asked == [], "a later start date needs no question"
    assert tms_settings.load().start_date == later
    assert tab._message.cget("text") == "Saved."


def test_the_start_date_must_be_typed_year_first(tab, configured, monkeypatch, folders):
    for text in ("12/01/2026", "20260105", "5 Jan 2026", "2026-1-5"):
        _edit(tab, monkeypatch, folders["archive"], folders["outbox"], folders["receipts"], start=text)
        asked = _answers(tab, monkeypatch)
        tab._on_save()
        assert tab._message.cget("text") == tab_module().MSG_BAD_START, text
        assert asked == []
        assert tms_settings.load().start_date == dt.date.today()


def tab_module():
    import gui.tms_results_tab as module
    return module


def test_moving_the_start_date_earlier_asks_first_and_declining_saves_nothing(tab, configured, monkeypatch,
                                                                              folders):
    _edit(tab, monkeypatch, folders["archive"], folders["outbox"], folders["receipts"], start="2026-01-05")
    asked = _answers(tab, monkeypatch, False)

    tab._on_save()

    assert asked == [("Earlier start date",
                      "Visits from 5 Jan 2026 on that were not sent before will be sent. Continue?")]
    assert tms_settings.load().start_date == dt.date.today()


def test_moving_the_start_date_earlier_is_saved_after_yes(tab, configured, monkeypatch, folders):
    _edit(tab, monkeypatch, folders["archive"], folders["outbox"], folders["receipts"], start="2026-01-05")
    _answers(tab, monkeypatch, True)

    tab._on_save()

    assert tms_settings.load().start_date == dt.date(2026, 1, 5)
    assert tab._message.cget("text") == "Saved."


def test_cancel_leaves_everything_as_it_was(tab, configured, monkeypatch):
    _edit(tab, monkeypatch, configured["archive"], configured["outbox"] / "other", configured["receipts"])

    tab._on_cancel_edit()

    assert tab._view_frame.winfo_manager() and not tab._edit_frame.winfo_manager()
    assert tms_settings.load().outbox_dir == configured["outbox"]


def test_check_setup_lists_ok_warn_and_fail_with_what_to_do(tab, controller, configured, monkeypatch):
    items = [
        CheckItem("Archive folder", CHECK_OK, "Archive folder found: x"),
        CheckItem("OneDrive", CHECK_WARN, "OneDrive does not seem to be running.",
                  "Start OneDrive from the Start menu and sign in"),
        CheckItem("Outbox", CHECK_FAIL, "The outbox folder was not found: y", "Check OneDrive is signed in"),
    ]
    monkeypatch.setattr(controller, "tms_run_checks", lambda settings: items)

    tab._on_check_setup()

    shown = tab.checks_text()
    assert tms_support.CHECK_SYMBOLS == {"ok": "✓", "warn": "⚠", "fail": "✗"}
    assert shown[0] == "✓" and shown[1] == "Archive folder: Archive folder found: x"
    assert "⚠" in shown and "✗" in shown
    assert "OneDrive: OneDrive does not seem to be running." in shown
    assert "What to do: Start OneDrive from the Start menu and sign in" in shown
    assert "What to do: Check OneDrive is signed in" in shown
    assert tab._busy is False


def test_check_setup_runs_off_the_tk_thread(tk_root, controller, configured, monkeypatch):
    import threading
    from gui.tms_results_tab import TmsResultsTab

    seen = {}

    def slow_checks(settings):
        seen["thread"] = threading.current_thread()
        return [CheckItem("Outbox", CHECK_OK, "fine")]

    monkeypatch.setattr(controller, "tms_run_checks", slow_checks)
    host = ctk.CTkFrame(tk_root)
    widget = TmsResultsTab(host, controller)
    try:
        widget._settings = controller.tms_settings()
        widget._on_check_setup()
        assert widget._busy is True, "buttons are disabled while it runs"
        assert run_mainloop_until(tk_root, lambda: not widget._busy)
        assert seen["thread"] is not threading.main_thread()
        assert "Outbox: fine" in widget.checks_text()
    finally:
        host.destroy()


def test_send_now_shows_the_result_box(tab, controller, configured, monkeypatch):
    monkeypatch.setattr(controller, "tms_send_now", lambda settings, progress=None: _ok_result())

    tab._on_send_now()

    assert tab._result_box.level == LEVEL_OK
    assert tab._busy is False


def test_send_now_that_raises_is_a_red_box_not_a_crash(tab, controller, configured, monkeypatch):
    def boom(settings, progress=None):
        raise RuntimeError("x")

    monkeypatch.setattr(controller, "tms_send_now", boom)

    tab._on_send_now()

    assert tab._result_box.level == LEVEL_ERROR
    assert tab._result_box.texts[0] == sender.MSG_UNEXPECTED
    assert tab._busy is False


def test_resend_passes_the_id_and_date_and_validates_them_first(tab, controller, configured, monkeypatch):
    calls = []

    def fake_resend(settings, participant, day, progress=None):
        calls.append((participant, day))
        return _ok_result()

    monkeypatch.setattr(controller, "tms_resend_visit", fake_resend)

    tab._on_resend()
    assert tab._message.cget("text") == "Type the study ID and the visit date."

    tab._resend_id.set("SNBR-195")
    tab._resend_date.set("tomorrow-ish")
    tab._on_resend()
    assert "not a date" in tab._message.cget("text") and calls == []

    tab._resend_date.set("2026-11-27")
    tab._on_resend()
    assert calls == [("SNBR-195", dt.date(2026, 11, 27))]
    assert tab._result_box.level == LEVEL_OK


def test_resend_reaches_the_real_backend_and_reports_a_bad_id(tab, configured):
    tab._resend_id.set("not an id")
    tab._resend_date.set("2026-11-27")

    tab._on_resend()

    assert tab._result_box.level == LEVEL_ERROR
    assert tab._result_box.texts[0] == sender.MSG_RESEND_BAD_ID


def test_open_log_folder_opens_the_logs_folder(tab, monkeypatch):
    opened = []
    monkeypatch.setattr(tms_support, "open_folder", lambda folder: opened.append(Path(folder)))

    tab._on_open_log()

    assert opened == [sender.log_path().parent]


def test_copy_support_report_puts_versions_paths_checks_and_log_on_the_clipboard(
        tab, controller, configured, monkeypatch, tk_root):
    import tms_send

    log_file = sender.log_path()
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_file.write_text("\n".join(f"line {i} SNBR-195 20261127" for i in range(30)) + "\n")
    monkeypatch.setattr(controller, "tms_run_checks", lambda settings: [
        CheckItem("Outbox", CHECK_FAIL, "The outbox folder was not found: q", "Check OneDrive is signed in")])

    tab._on_copy_report()

    assert tab._message.cget("text") == (
        "Support report copied. Paste it into an email to Ali Doroodchi.")
    text = tab.clipboard_get()
    assert f"tms_send version: {tms_send.__version__}" in text
    assert "App build:" in text
    assert str(configured["outbox"]) in text and str(configured["archive"]) in text
    assert "✗ Outbox: The outbox folder was not found: q" in text
    assert "What to do: Check OneDrive is signed in" in text
    log_part = text.split("Log (last lines")[1]
    assert "line 29 SNBR-195" in log_part and "line 10 SNBR-195" in log_part
    assert "line 9 SNBR-195" not in log_part, "only the last 20 lines"


def test_the_support_report_helper_handles_missing_checks_and_log(configured):
    text = tms_support.build_support_report(
        app_build="", tms_send_version="1.0.0", settings=tms_settings.load(), status_text=["a"],
        checks=None, log_file=None, log_lines=[])

    assert tms_support.SUPPORT_NO_CHECKS in text and tms_support.SUPPORT_NO_LOG in text
    assert "App build: unknown" in text


def test_status_lines_cover_last_send_waiting_delivered_and_failures():
    from tms_send.model import DeliveryStatus, WaitingBundle

    lines = tms_support.status_lines(DeliveryStatus(
        last_send_at=dt.datetime(2026, 11, 27, 14, 5), last_send_visits=["SNBR-195 (27 Nov 2026)"],
        waiting=[WaitingBundle("SNBR-195_20261127", 0.5), WaitingBundle("CNP-012_20261127", 3.2)],
        delivered_7d=4, failed=["CNP-001 (1 Nov 2026)"]))

    assert lines == [
        "Last send: 27 Nov 2026 at 14:05, SNBR-195 (27 Nov 2026)",
        "Waiting for delivery: 2 visits, the oldest for 3 days",
        "Delivered in the last 7 days: 4",
        "Could not be sent after several tries: CNP-001 (1 Nov 2026)",
    ]


# ──────────────────────────────────────────────────────────────────────────────
# Welcome page
# ──────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def welcome(tk_root, controller):
    from gui.welcome_panel import WelcomePanel

    panel = WelcomePanel(tk_root, controller, on_done=lambda: None, on_custom=lambda: None,
                         on_redirect=lambda name: None)
    yield panel
    panel.destroy()


def test_the_welcome_line_appears_only_with_attention_text(welcome):
    welcome._show_attention(welcome._attention_generation, None)
    assert not welcome._tms_label.winfo_manager()

    welcome._show_attention(welcome._attention_generation, "TMS results: not set up, see Settings → TMS Results")
    assert welcome._tms_label.winfo_manager()
    assert welcome._tms_label.cget("text") == "TMS results: not set up, see Settings → TMS Results"

    welcome._show_attention(welcome._attention_generation, None)
    assert not welcome._tms_label.winfo_manager()
    assert welcome._tms_label.cget("text") == ""


def _refresh_and_wait(welcome, tk_root, monkeypatch):
    calls = []
    original = welcome._show_attention

    def recording(generation, line, neutral=False):
        calls.append(line)
        original(generation, line, neutral)

    monkeypatch.setattr(welcome, "_show_attention", recording)
    welcome.refresh()
    assert run_mainloop_until(tk_root, lambda: len(calls) >= 2), "the worker's answer arrived"
    return calls


def test_not_set_up_shows_the_line_on_refresh(welcome, tk_root, monkeypatch):
    calls = _refresh_and_wait(welcome, tk_root, monkeypatch)

    assert calls[0] is None, "an old line is cleared while the check runs"
    assert calls[1] == tms_status.ATTENTION_NOT_SET_UP
    assert welcome._tms_label.cget("text") == tms_status.ATTENTION_NOT_SET_UP
    assert welcome._tms_label.winfo_manager()
    from gui.welcome_panel import TMS_ATTENTION_AMBER
    assert welcome._tms_label.cget("text_color") != TMS_ATTENTION_AMBER, "not set up is a note, not a warning"


def test_a_healthy_setup_shows_no_line(welcome, tk_root, configured, monkeypatch):
    calls = _refresh_and_wait(welcome, tk_root, monkeypatch)

    assert calls == [None, None]
    assert not welcome._tms_label.winfo_manager()


def test_a_bundle_waiting_for_days_shows_the_waiting_line(welcome, tk_root, configured, monkeypatch):
    import os
    import time

    bundle = configured["outbox"] / "SNBR-195_20261120"
    bundle.mkdir()
    manifest = bundle / "manifest.json"
    manifest.write_text("{}")
    old = time.time() - 5 * 86400
    os.utime(manifest, (old, old))

    calls = _refresh_and_wait(welcome, tk_root, monkeypatch)

    assert calls[1].startswith("TMS results: 1 visit waiting for delivery since ")
    assert welcome._tms_label.winfo_manager()


def test_an_error_in_the_check_never_shows_a_line(welcome, tk_root, controller, monkeypatch):
    def boom(settings):
        raise OSError("OneDrive is asleep")

    monkeypatch.setattr(controller, "tms_attention_line", boom)

    calls = _refresh_and_wait(welcome, tk_root, monkeypatch)

    assert calls == [None, None]


def test_clicking_the_line_opens_the_tms_results_tab(tk_root, controller):
    from gui.welcome_panel import WelcomePanel

    opened = []
    panel = WelcomePanel(tk_root, controller, on_done=lambda: None, on_custom=lambda: None,
                         on_redirect=lambda name: None, on_tms_results=lambda: opened.append(1))
    try:
        panel._open_tms_results()  # what a click on the line runs
        assert opened == [1]
        assert str(panel._tms_label.cget("cursor")) == "hand2"
    finally:
        panel.destroy()


# ──────────────────────────────────────────────────────────────────────────────
# Finish page
# ──────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def finish(tk_root, controller):
    from gui.finish_panel import FinishPanel

    panel = FinishPanel(tk_root, controller, on_restart=lambda: None, on_back=lambda: None)
    yield panel
    panel.destroy()


def test_the_finish_page_repeats_the_last_send_result(finish, controller):
    finish.refresh()
    assert finish._send_box.level == "" and not finish._send_box.winfo_manager()

    controller.set_last_send_result(_ok_result())
    finish.refresh()

    assert finish._send_box.level == LEVEL_OK
    assert finish._send_box.winfo_manager()
    assert "Visits: SNBR-195 (27 Nov 2026)" in finish._send_box.texts

    controller.set_last_send_result(None)
    finish.refresh()
    assert not finish._send_box.winfo_manager()


def test_the_finish_page_shows_a_red_result_with_details(finish, controller):
    controller.set_last_send_result(SendResult(level=LEVEL_ERROR, headline="Bad.", what_to_do="Fix."))

    finish.refresh()

    assert finish._send_box.level == LEVEL_ERROR and finish._send_box.details_visible


# ──────────────────────────────────────────────────────────────────────────────
# File page: newest full archive
# ──────────────────────────────────────────────────────────────────────────────

def _csv(folder: Path, name: str) -> Path:
    path = folder / name
    path.write_text("Study,ID,Date\n")
    return path


def test_a_saved_csv_inside_the_archive_folder_is_replaced_by_the_newest_full_one(
        controller, configured, monkeypatch):
    old = _csv(configured["archive"], "df_20261101000000.csv")
    new = _csv(configured["archive"], "df_20261127000000.csv")
    monkeypatch.setattr(sender, "pick_archive", lambda folder: sender.ArchiveChoice(path=new))

    assert controller.tms_newest_archive(str(old)) == str(new)


def test_a_csv_picked_elsewhere_is_left_alone(controller, configured, tmp_path, monkeypatch):
    elsewhere = _csv(tmp_path, "my_own.csv")
    monkeypatch.setattr(sender, "pick_archive",
                        lambda folder: pytest.fail("must not even look: the file is not in the archive"))

    assert controller.tms_newest_archive(str(elsewhere)) is None
    assert controller.tms_newest_archive("") is None


def test_no_full_csv_or_an_error_keeps_the_saved_name(controller, configured, monkeypatch):
    old = _csv(configured["archive"], "df_20261101000000.csv")
    monkeypatch.setattr(sender, "pick_archive", lambda folder: sender.ArchiveChoice(reason="none"))
    assert controller.tms_newest_archive(str(old)) is None

    def boom(folder):
        raise RuntimeError("unreadable")

    monkeypatch.setattr(sender, "pick_archive", boom)
    assert controller.tms_newest_archive(str(old)) is None


def test_a_saved_name_is_still_used_when_the_archive_folder_is_not_in_the_settings(
        controller, tmp_path, monkeypatch):
    saved = _csv(tmp_path, "df_old.csv")
    monkeypatch.setattr(sender, "pick_archive", lambda folder: sender.ArchiveChoice(path=saved))

    assert controller.tms_newest_archive(str(saved)) is None, "default archive folder is elsewhere"


@pytest.fixture
def file_panel(tk_root, controller):
    from gui.file_panel import FilePanel

    panel = FilePanel(tk_root, controller, on_next=lambda: None)
    yield panel
    panel.destroy()


def test_the_file_page_fills_in_the_newest_archive_off_the_tk_thread(
        file_panel, controller, configured, tk_root, monkeypatch):
    import threading

    old = _csv(configured["archive"], "df_20261101000000.csv")
    new = _csv(configured["archive"], "df_20261127000000.csv")
    seen = {}

    def newest(csv_path):
        seen["thread"] = threading.current_thread()
        return str(new)

    monkeypatch.setattr(controller, "tms_newest_archive", newest)
    controller.set_paths(mem_path=[], csv_path=str(old))
    from gui.file_panel import FilePanel

    fresh = FilePanel(tk_root, controller, on_next=lambda: None)    # the first load of the page
    try:
        assert fresh._csv_var.get() == str(old), "the saved name first; no waiting for the CSVs"
        assert run_mainloop_until(tk_root, lambda: fresh._csv_var.get() == str(new))
        assert seen["thread"] is not threading.main_thread()
    finally:
        fresh.destroy()


def test_the_file_page_looks_only_on_its_first_load(tk_root, controller, configured, monkeypatch):
    old = _csv(configured["archive"], "df_20261101000000.csv")
    asked = []
    monkeypatch.setattr(controller, "tms_newest_archive", lambda path: asked.append(path))
    controller.set_paths(mem_path=[], csv_path=str(old))
    from gui.file_panel import FilePanel

    panel = FilePanel(tk_root, controller, on_next=lambda: None)
    try:
        run_mainloop_until(tk_root, lambda: len(asked) >= 1)
        panel.refresh()
        panel.refresh()
        tk_root.update()
        assert len(asked) == 1, "going back to the page must not look again"
    finally:
        panel.destroy()


def test_the_file_page_leaves_a_path_the_tech_chose_before_the_answer_arrives(file_panel):
    file_panel._set_csv("saved.csv")
    file_panel._csv_touched = False
    file_panel._csv_var.set("chosen_with_browse.csv")   # not the page's own write

    assert file_panel._csv_touched is True
    file_panel._csv_var.set("saved.csv")                # even if it is typed back to the saved name
    file_panel._apply_archive_prefill(file_panel._prefill_generation, "saved.csv", "newest.csv")

    assert file_panel._csv_var.get() == "saved.csv"


def test_the_file_page_does_not_overwrite_what_the_tech_typed_meanwhile(file_panel):
    file_panel._csv_var.set("typed_by_the_tech.csv")

    file_panel._apply_archive_prefill(file_panel._prefill_generation, "saved.csv", "newest.csv")

    assert file_panel._csv_var.get() == "typed_by_the_tech.csv"


def test_a_stale_prefill_answer_is_ignored(file_panel):
    file_panel._csv_var.set("saved.csv")

    file_panel._apply_archive_prefill(file_panel._prefill_generation - 1, "saved.csv", "newest.csv")

    assert file_panel._csv_var.get() == "saved.csv"


# ──────────────────────────────────────────────────────────────────────────────
# Quick Start: the send after the exports, and the newest-archive data source
# ──────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def quick_export(controller, tmp_path, monkeypatch):
    """Phase 6 of Quick Start with CSV + PDF going to tmp_path and no real data."""
    df = pd.DataFrame({"Study": ["SNBR"], "ID": [195]})
    monkeypatch.setattr(controller, "get_export_dataframe", lambda: df)
    monkeypatch.setattr(controller, "get_report_figures", lambda: [object()])
    monkeypatch.setattr(controller, "get_skipped_steps", lambda: set())
    paths = {"csv": tmp_path / "qs" / "df_qs.csv", "pdf": tmp_path / "qs" / "report_qs.pdf"}
    monkeypatch.setattr(controller, "resolve_export_path", lambda kind, folder: str(paths[kind]))

    import reports.pdf_renderer as pdf_renderer
    monkeypatch.setattr(pdf_renderer, "render_figures_to_pdf",
                        lambda figures, path: Path(path).write_bytes(b"%PDF-1.4 test"))
    controller.paths = paths
    return controller


def test_quick_start_sends_after_the_exports_and_remembers_the_result(quick_export, configured,
                                                                       monkeypatch):
    messages = []

    def fake_send(settings, progress=None):
        progress("Building slides for SNBR-195 (1 of 1)…", 0, 1)
        return _ok_result()

    monkeypatch.setattr(quick_export, "tms_export_all_send", fake_send)

    summary = quick_export.run_default_phases(6, 7, status_callback=messages.append)

    assert quick_export.paths["csv"].is_file() and quick_export.paths["pdf"].is_file()
    assert summary["tms_send"].level == LEVEL_OK
    assert summary["tms_send_note"] == ""
    assert quick_export.get_last_send_result() is summary["tms_send"], "the Finish page repeats it"
    assert "Building slides for SNBR-195 (1 of 1)…" in messages


def test_a_quick_start_send_that_raises_leaves_the_exports_untouched(quick_export, configured,
                                                                      monkeypatch):
    def boom(settings, progress=None):
        raise RuntimeError("x")

    monkeypatch.setattr(quick_export, "tms_export_all_send", boom)

    summary = quick_export.run_default_phases(6, 7)

    assert summary["csv_export"] == str(quick_export.paths["csv"])
    assert summary["pdf_export"] == str(quick_export.paths["pdf"])
    assert summary["tms_send"].level == LEVEL_ERROR
    assert summary["tms_send"].headline == sender.MSG_UNEXPECTED
    assert quick_export.get_last_send_result().level == LEVEL_ERROR


def test_the_quick_start_send_still_runs_when_the_csv_failed(quick_export, configured, monkeypatch):
    monkeypatch.setattr(quick_export, "resolve_export_path",
                        lambda kind, folder: (_ for _ in ()).throw(OSError("disk full")))
    monkeypatch.setattr(quick_export, "tms_export_all_send", lambda s, progress=None: _ok_result())

    with pytest.raises(OSError, match="disk full"):
        quick_export.run_default_phases(6, 7)

    assert quick_export.get_last_send_result().level == LEVEL_OK, "the clinic still gets the visit"


def test_quick_start_not_set_up_makes_no_attempt_and_adds_no_tms_section(quick_export, monkeypatch):
    monkeypatch.setattr(sender, "save_archive",
                        lambda *a, **k: pytest.fail("must not write an archive when not set up"))
    monkeypatch.setattr(quick_export, "tms_export_all_send",
                        lambda *a, **k: pytest.fail("must not try to send when not set up"))

    summary = quick_export.run_default_phases(6, 7)

    assert summary["tms_send"] is None
    assert summary["tms_send_note"] == ""
    assert tms_support.summary_lines(summary["tms_send"], summary["tms_send_note"]) is None
    assert quick_export.get_last_send_result() is None
    assert quick_export.paths["csv"].is_file(), "the exports are not affected"


def test_quick_start_respects_the_remembered_untick(quick_export, configured, monkeypatch):
    tms_settings.save_enabled(False)
    monkeypatch.setattr(quick_export, "tms_export_all_send",
                        lambda s, progress=None: pytest.fail("the send was turned off"))

    summary = quick_export.run_default_phases(6, 7)

    assert summary["tms_send"] is None
    assert summary["tms_send_note"] == "Not sent (turned off on the Export page)."
    assert quick_export.get_last_send_result() is None


def test_quick_start_with_no_data_frame_says_so(quick_export, configured, monkeypatch):
    monkeypatch.setattr(quick_export, "get_export_dataframe", lambda: None)
    monkeypatch.setattr(quick_export, "resolve_export_path", lambda kind, folder: "")

    summary = quick_export.run_default_phases(6, 7)

    assert summary["tms_send"].headline == tms_support.MSG_NO_DATA


def test_the_summary_popup_section_is_coloured_by_level_and_carries_what_to_do(tk_root):
    from gui.welcome_panel import WelcomePanel

    frame = ctk.CTkFrame(tk_root)
    try:
        red = SendResult(level=LEVEL_ERROR, headline="Bad.", what_to_do="Fix it.")
        row = WelcomePanel._add_tms_summary(frame, 0, {"tms_send": red})
        assert row == 3
        assert _labels(frame) == ["TMS results", "Bad.", "What to do: Fix it."]

        for child in frame.winfo_children():
            child.destroy()
        green = _ok_result()
        WelcomePanel._add_tms_summary(frame, 0, {"tms_send": green})
        assert _labels(frame) == [
            "TMS results", "Sent 1 visit. It reaches the fellow app in about 15 minutes.",
            "Visits: SNBR-195 (27 Nov 2026)"]

        for child in frame.winfo_children():
            child.destroy()
        WelcomePanel._add_tms_summary(frame, 0, {"tms_send": None, "tms_send_note": tms_support.NOTE_SEND_OFF})
        assert _labels(frame) == ["TMS results", "Not sent (turned off on the Export page)."]

        for child in frame.winfo_children():
            child.destroy()
        assert WelcomePanel._add_tms_summary(frame, 5, {}) == 5 and _labels(frame) == []
    finally:
        frame.destroy()


@pytest.fixture
def quick_load(controller, configured, tmp_path):
    """Saved defaults for phase 1: a MEM folder and an archive CSV inside the TMS archive folder."""
    from core.user_settings import KEY_CSV_FILE, KEY_MEM_DIR, save_defaults

    mem = tmp_path / "mem"
    mem.mkdir()
    old = _csv(configured["archive"], "df_20261101000000.csv")
    new = _csv(configured["archive"], "df_20261127000000.csv")
    save_defaults(**{KEY_MEM_DIR: str(mem), KEY_CSV_FILE: str(old)})
    return old, new


def test_quick_start_loads_the_newest_full_archive_instead_of_the_saved_name(controller, quick_load,
                                                                              monkeypatch):
    old, new = quick_load
    monkeypatch.setattr(sender, "pick_archive", lambda folder: sender.ArchiveChoice(path=new))

    summary = controller.run_default_phases(1, 2)

    assert controller.get_paths()["csv_path"] == str(new)
    assert summary["csv_file"] == str(new)


def test_quick_start_keeps_a_csv_from_elsewhere(controller, configured, tmp_path, monkeypatch):
    from core.user_settings import KEY_CSV_FILE, KEY_MEM_DIR, save_defaults

    mem = tmp_path / "mem"
    mem.mkdir()
    elsewhere = _csv(tmp_path, "my_own.csv")
    save_defaults(**{KEY_MEM_DIR: str(mem), KEY_CSV_FILE: str(elsewhere)})
    monkeypatch.setattr(sender, "pick_archive",
                        lambda folder: pytest.fail("the saved file is not in the archive folder"))

    summary = controller.run_default_phases(1, 2)

    assert controller.get_paths()["csv_path"] == str(elsewhere)
    assert summary["csv_file"] == str(elsewhere)


def test_quick_start_falls_back_to_the_saved_file_when_looking_fails(controller, quick_load, monkeypatch):
    old, _new = quick_load

    def boom(folder):
        raise RuntimeError("unreadable")

    monkeypatch.setattr(sender, "pick_archive", boom)

    summary = controller.run_default_phases(1, 2)

    assert controller.get_paths()["csv_path"] == str(old)
    assert summary["csv_file"] == str(old)


def test_quick_start_with_no_full_archive_keeps_the_saved_file(controller, quick_load, monkeypatch):
    old, _new = quick_load
    monkeypatch.setattr(sender, "pick_archive", lambda folder: sender.ArchiveChoice(reason="none"))

    controller.run_default_phases(1, 2)

    assert controller.get_paths()["csv_path"] == str(old)


def test_the_welcome_quick_start_worker_runs_the_load_off_the_tk_thread(tk_root, controller, quick_load,
                                                                         monkeypatch):
    import threading
    from gui.welcome_panel import WelcomePanel

    _old, new = quick_load
    seen = {}

    def pick(folder):
        seen["thread"] = threading.current_thread()
        return sender.ArchiveChoice(path=new)

    monkeypatch.setattr(sender, "pick_archive", pick)
    panel = WelcomePanel(tk_root, controller, on_done=lambda: None, on_custom=lambda: None,
                         on_redirect=lambda name: None)
    try:
        monkeypatch.setattr(controller, "run_default_phases",
                            lambda **kw: controller.__class__.run_default_phases(
                                controller, from_index=1, to_index=2))
        done = []
        monkeypatch.setattr(panel, "_on_quick_start_done", lambda summary: done.append(summary))
        monkeypatch.setattr(panel, "_on_error", lambda msg: done.append(msg))
        threading.Thread(target=panel._quick_start_worker, daemon=True).start()
        assert run_mainloop_until(tk_root, lambda: bool(done))
        assert seen["thread"] is not threading.main_thread()
        assert done[0]["csv_file"] == str(new)
    finally:
        panel.destroy()


# ──────────────────────────────────────────────────────────────────────────────
# Review fixes (V1, V2, V15, S17, the unbounded send frame, accept archive, expired deliveries)
# ──────────────────────────────────────────────────────────────────────────────

def test_next_is_disabled_and_ignored_while_export_all_runs(export_env):
    called = []
    export_env._on_next = lambda: called.append(1)

    export_env._set_busy(True)
    assert export_env._next_btn.cget("state") == "disabled"
    export_env._handle_next()
    assert called == [], "Next must not leave the page under a running export"

    export_env._set_busy(False)
    assert export_env._next_btn.cget("state") == "normal"
    export_env._handle_next()
    assert called == [1]


def test_a_failed_send_alone_is_not_reported_as_export_complete(export_env, controller, monkeypatch):
    from gui.theme import ERROR_COLOR

    red = SendResult(level=LEVEL_ERROR, headline="Nothing was sent.", what_to_do="Fix it.")
    monkeypatch.setattr(controller, "tms_export_all_send", lambda s, progress=None: red)

    _run_export(export_env, csv=False, pdf=False)

    assert export_env._status_var.get() == "Nothing was sent."
    assert export_env._status_label.cget("text_color") == ERROR_COLOR
    assert export_env._next_btn.cget("state") == "normal"


def test_a_good_send_alone_says_what_it_did_in_green(export_env, controller, monkeypatch):
    from gui.theme import SUCCESS_COLOR

    ok = _ok_result()
    monkeypatch.setattr(controller, "tms_export_all_send", lambda s, progress=None: ok)

    _run_export(export_env, csv=False, pdf=False)

    assert export_env._status_var.get() == ok.headline
    assert export_env._status_label.cget("text_color") == SUCCESS_COLOR


def test_csv_ok_but_send_failed_still_flags_the_send_in_red(export_env, controller, monkeypatch):
    from gui.theme import ERROR_COLOR

    red = SendResult(level=LEVEL_ERROR, headline="Nothing was sent.", what_to_do="Fix it.")
    monkeypatch.setattr(controller, "tms_export_all_send", lambda s, progress=None: red)

    _run_export(export_env, csv=True, pdf=False)

    text = export_env._status_var.get()
    assert text.startswith("Export complete:") and "The TMS results were not sent." in text
    assert export_env._status_label.cget("text_color") == ERROR_COLOR


def test_remember_this_choice_for_the_send_row_is_saved_even_when_the_csv_failed(
        export_env, controller, monkeypatch):
    monkeypatch.setattr(controller, "resolve_export_target",
                        lambda kind, folder, name: (_ for _ in ()).throw(OSError("disk full")))
    export_env._tms_check.set(False)
    export_env._save_tms_default.set(True)

    _run_export(export_env, csv=True, pdf=False, send=False)

    assert export_env._status_var.get().startswith("Export failed")
    assert tms_settings.load().enabled is False


def test_the_export_pages_send_gets_the_frame_without_outlier_bounds(export_panel, controller, configured,
                                                                     monkeypatch, sync_threads):
    from test_outlier_bounds import _make_df

    controller.set_dataframe(_make_df())
    controller.clear_excluded_tests()
    controller.set_outlier_bound("t_sici", None, 2.0)       # participant 3 (avg 5.0) is an outlier
    got = {}

    def fake_send(df, settings, progress=None):
        got["df"] = df
        return _ok_result()

    monkeypatch.setattr(sender, "export_all_send", fake_send)
    export_panel.refresh()

    result = export_panel._run_tms_send(controller.tms_settings())

    assert result.level == LEVEL_OK
    sent = got["df"]
    assert sent.loc[sent["ID"] == 3, "T_SICI_avg"].tolist() == [5.0], "the visit keeps its own value"
    exported = controller.get_export_dataframe()
    assert exported.loc[exported["ID"] == 3, "T_SICI_avg"].isna().all(), "the CSV export still blanks it"


def test_cancel_is_disabled_while_a_save_is_being_checked(tab, configured, monkeypatch, folders):
    _edit(tab, monkeypatch, folders["archive"], folders["outbox"], folders["receipts"])

    tab._set_busy(True, "Checking…")
    assert tab._cancel_btn.cget("state") == "disabled"
    tab._on_cancel_edit()
    assert tab._editing is True, "a busy tab ignores Cancel"

    tab._set_busy(False)
    assert tab._cancel_btn.cget("state") == "normal"


def test_a_save_answer_that_arrives_after_edit_mode_was_left_saves_nothing(tab, configured, monkeypatch,
                                                                         folders, tmp_path):
    other = tmp_path / "elsewhere"
    other.mkdir()
    _edit(tab, monkeypatch, folders["archive"], other, folders["receipts"])
    generation = tab._edit_generation
    saves = []
    monkeypatch.setattr(tab._controller, "tms_save_folders", lambda *a, **k: saves.append(a) or [])

    tab._set_busy(True, "Checking…")
    tab._leave_edit_mode()                      # what refresh() on a page show (or Cancel) does
    tab._after_validate(generation, str(folders["archive"]), str(other), str(folders["receipts"]), None,
                        [CheckItem("Outbox", CHECK_OK, "fine")])

    assert saves == []
    assert tms_settings.load().outbox_dir == configured["outbox"]
    assert tab._busy is False

    tab._save(generation, str(folders["archive"]), str(other), str(folders["receipts"]), None, False)
    assert saves == [], "the create-folder 'Yes' of an old edit session saves nothing either"


def test_refresh_while_a_save_is_checking_drops_that_save(tab, configured, monkeypatch, folders, tmp_path):
    other = tmp_path / "elsewhere"
    other.mkdir()
    _edit(tab, monkeypatch, folders["archive"], other, folders["receipts"])
    held = []
    monkeypatch.setattr(tab._controller, "tms_validate_folders", lambda *a: [])
    # Hold back only the validation's answer; everything else (the status block) is delivered at once.
    monkeypatch.setattr(tab, "_post",
                        lambda cb, *a: held.append((cb, a)) if cb == tab._after_validate else cb(*a))

    tab._on_save()
    assert tab._busy is True
    tab.refresh()                                                            # the page is shown again
    callback, args = held[-1]
    callback(*args)                                                          # the answer lands now

    assert tms_settings.load().outbox_dir == configured["outbox"]


def test_accept_newest_data_warns_first_then_runs_and_shows_the_result(tab, controller, configured,
                                                                      monkeypatch):
    asked = _answers(tab, monkeypatch, True)
    seen = {}

    def accept(settings, progress=None):
        seen["settings"] = settings
        return SendResult(level=LEVEL_OK, headline="The newest data is now the full archive.")

    monkeypatch.setattr(controller, "tms_accept_newest_archive", accept)

    tab._on_accept_archive()

    assert asked[0][0] == "Accept newest data"
    assert "Only do this if the data is complete. Ask Ali Doroodchi if unsure." in asked[0][1]
    assert seen["settings"].configured
    assert tab._result_box.texts[0] == "The newest data is now the full archive."
    assert tab._accept_btn.cget("text") == "Accept newest data as the full archive…"


def test_accept_newest_data_declined_does_nothing(tab, controller, configured, monkeypatch):
    _answers(tab, monkeypatch, False)
    monkeypatch.setattr(controller, "tms_accept_newest_archive",
                        lambda *a, **k: pytest.fail("declined"))

    tab._on_accept_archive()

    assert tab._result_box.level == ""


def test_accept_newest_data_that_raises_is_a_red_box(tab, controller, configured, monkeypatch):
    _answers(tab, monkeypatch, True)

    def boom(settings, progress=None):
        raise RuntimeError("x")

    monkeypatch.setattr(controller, "tms_accept_newest_archive", boom)

    tab._on_accept_archive()

    assert tab._result_box.level == LEVEL_ERROR


def test_the_status_block_names_visits_that_were_never_delivered(tab, configured, monkeypatch):
    from tms_send.model import DeliveryStatus

    status = DeliveryStatus()
    status.expired = ["SNBR-195 (20 Oct 2026)"]
    monkeypatch.setattr(tab._controller, "tms_delivery_status", lambda settings: status)

    tab._start_status()

    assert ("Never delivered (removed after 30 days): SNBR-195 (20 Oct 2026). Use Resend a visit…"
            in tab._status_label.cget("text"))


def test_the_quick_start_summary_shows_later_visits_and_slide_problems(tk_root):
    from gui.welcome_panel import WelcomePanel

    frame = ctk.CTkFrame(tk_root)
    try:
        result = _ok_result()
        result.later = 3
        result.sent[0].slide_errors = ["Slide 4"]
        WelcomePanel._add_tms_summary(frame, 0, {"tms_send": result})
        assert _labels(frame) == [
            "TMS results", result.headline, "Visits: SNBR-195 (27 Nov 2026)",
            "3 more visits will go on the next send.",
            "Some slides could not be drawn for: SNBR-195 (27 Nov 2026). The details are in the log."]
    finally:
        frame.destroy()
