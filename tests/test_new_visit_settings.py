"""The analysis app's GUI for new-visit reports: Settings tab and Welcome button.

Behavioural, on the session Tk root: the panels are built, driven through
their own handlers, and read back from the widget tree and the saved
settings. Skips when Tk cannot open a display.
"""

from __future__ import annotations

import pytest

ctk = pytest.importorskip("customtkinter")

from gui.controller import AppController
from gui.visualization_panel import GRAPH_REGISTRY
from handoff.visit_list import LabList, VisitKey


def _labels(widget):
    out = []
    for child in widget.winfo_children():
        if isinstance(child, ctk.CTkLabel):
            out.append(child.cget("text"))
        out += _labels(child)
    return out


@pytest.fixture
def settings_panel(tk_root):
    from gui.settings_panel import SettingsPanel

    host = ctk.CTkFrame(tk_root)
    panel = SettingsPanel(host, AppController(), on_back=lambda: None)
    panel.refresh()
    yield panel
    host.destroy()


def _fill_folders(tab, folder):
    for key in ("list_export_dir", "list_import_dir", "reports_dir"):
        tab._path_vars[key].set(str(folder))


def test_settings_has_a_new_visit_tab_beside_the_quick_start_one(settings_panel):
    from gui.settings_panel import SettingsPanel

    assert settings_panel._tabs._name_list == [
        SettingsPanel.TAB_QUICK_START, SettingsPanel.TAB_NEW_VISITS, SettingsPanel.TAB_TMS_RESULTS,
        SettingsPanel.TAB_FOLDERS,
    ]
    settings_panel.select_tab(SettingsPanel.TAB_NEW_VISITS, "Choose the folders.")
    assert settings_panel._tabs.get() == SettingsPanel.TAB_NEW_VISITS
    assert settings_panel._new_visits._message.cget("text") == "Choose the folders."
    tab = settings_panel._new_visits
    assert set(tab._graph_vars) == {"one_visit", "multi_visit"}
    assert all(len(v) == len(GRAPH_REGISTRY) for v in tab._graph_vars.values()), (
        "every graph the app can draw is offered in both menus"
    )


def test_the_one_visit_menu_starts_without_the_longitudinal_graphs(settings_panel):
    tab = settings_panel._new_visits
    one = {k for k, v in tab._graph_vars["one_visit"].items() if v.get()}
    multi = {k for k, v in tab._graph_vars["multi_visit"].items() if v.get()}
    assert multi == {e.key for e in GRAPH_REGISTRY}, "unset: every graph"
    assert "trajectory__t_sici" not in one and "over_time__csp" not in one
    assert "rmt_over_time" not in one and "visit_profiles__t_sici" not in one
    assert "profile__t_sici" in one and "visit_table" in one


def test_save_stores_the_folders_and_each_menu_apart(settings_panel, tmp_path):
    tab = settings_panel._new_visits
    _fill_folders(tab, tmp_path)
    tab._tick_menu("one_visit", False)
    tab._graph_vars["one_visit"]["visit_table"].set(True)
    tab._tick_menu("multi_visit", False)
    tab._graph_vars["multi_visit"]["over_time__t_sici"].set(True)
    tab._graph_vars["multi_visit"]["visit_table"].set(True)

    tab._on_save()

    assert tab._message.cget("text") == "Saved."
    saved = AppController().get_handoff_settings()
    assert saved["reports_dir"] == str(tmp_path)
    assert saved["one_visit"] == ["visit_table"]
    assert saved["multi_visit"] == ["visit_table", "over_time__t_sici"], "registry order"
    assert saved["graphs_saved"] == {"one_visit": True, "multi_visit": True}


def test_an_empty_menu_or_a_missing_folder_is_refused_not_saved(settings_panel, tmp_path):
    tab = settings_panel._new_visits
    _fill_folders(tab, tmp_path)
    tab._path_vars["reports_dir"].set(str(tmp_path / "typo"))
    tab._tick_menu("one_visit", False)

    tab._on_save()

    text = tab._message.cget("text")
    assert "does not exist" in text and "one visit" in text
    assert AppController().get_handoff_settings()["list_export_dir"] == ""


def test_the_list_section_says_whether_the_list_is_set_up(settings_panel, tmp_path):
    tab = settings_panel._new_visits
    _fill_folders(tab, tmp_path)
    tab._on_save()
    assert tab._setup_btn.cget("state") == "normal"
    assert any("Not set up yet" in t for t in _labels(tab._list_frame))

    LabList(tmp_path).set_up([VisitKey.make("SNBR", 80, "18/08/2026")])
    LabList(tmp_path).record_export(
        VisitKey.make("SNBR", 81, "20/10/2026"), "report_SNBR_081_20261020.pdf", "fp",
    )
    tab.refresh()

    texts = _labels(tab._list_frame)
    assert tab._setup_btn.cget("state") == "disabled"
    assert tab._setup_btn.cget("text") == "List set up"
    assert any("1 visit(s) counted as already sent" in t for t in texts)
    assert "SNBR-081 20/10/2026" in texts and "waiting at SRI" in texts


# -- the Welcome page --------------------------------------------------------------

def test_the_welcome_button_sends_an_unconfigured_user_to_the_settings_tab(tk_root):
    from gui.welcome_panel import WelcomePanel

    asked = []
    host = ctk.CTkFrame(tk_root)
    try:
        panel = WelcomePanel(
            host, AppController(), on_done=lambda: None, on_custom=lambda: None,
            on_redirect=lambda name: None, on_new_visit_settings=asked.append,
        )
        assert panel._new_visits_btn.cget("text") == "Prepare Reports for New Visits"
        panel._handle_new_visits()
        assert len(asked) == 1 and "Choose the folder" in asked[0]
        assert not panel._running, "nothing started"
    finally:
        host.destroy()


def test_the_summary_accounts_for_every_visit():
    from gui.welcome_panel import new_visit_summary_sections

    sections = dict(new_visit_summary_sections({
        "exported": [{
            "visit": "SNBR-300 21/10/2026", "file": "report_SNBR_300_20261021.pdf",
            "menu": "one visit", "figures": 3, "regenerated": True,
            "missing": ["CSP Profile"], "fell_back": False,
        }],
        "failed": [{"visit": "SNBR-301 21/10/2026", "error": "ValueError: boom"}],
        "waiting": ["SNBR-080 20/10/2026"],
        "newly_skipped": [("SNBR-302 21/10/2026", "control")],
        "still_skipped": 4, "done": 17, "visits_in_data": 25, "bad_lines": 0,
        "csv_file": "", "reports_dir": "R", "list_file": "L",
    }))
    exported = sections["Exported (1)"]
    assert "rebuilt" in exported[0] and "No data for: CSP Profile" in exported[1]
    assert sections["Failed (1) - will be tried again next time"] == ["SNBR-301 21/10/2026: ValueError: boom"]
    assert sections["Waiting at SRI, unchanged (1)"] == ["SNBR-080 20/10/2026"]
    assert sections["No report (patients only)"] == ["SNBR-302 21/10/2026: control"]
    assert "Controls / no subject type, as before: 4" in sections["Visits"]
    assert sections["Files"][0] == "Data: full parse of the MEM folders"
