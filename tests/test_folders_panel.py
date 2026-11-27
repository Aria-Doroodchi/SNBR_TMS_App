"""Settings > Folders: every saved folder in one place, on the same keys the workflow pages use.

Hidden windows only: every panel is built on the session's withdrawn ``tk_root`` (see conftest), nothing is
shown or focused, and no dialog is opened (Browse is stubbed). The tab's worker threads are replaced by
direct calls, except in the one test that proves the checks really run off the Tk thread. The settings
file is the throwaway one conftest points ``core.user_settings`` at.
"""

from __future__ import annotations

import os
import sys
import threading
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

ctk = pytest.importorskip("customtkinter")

from _mainloop import run_mainloop_until  # noqa: E402

from core import folder_settings as fs  # noqa: E402
from core import user_settings as us  # noqa: E402
from gui.controller import AppController  # noqa: E402


# ── fixtures and helpers ─────────────────────────────────────────────────────────────────────────


@pytest.fixture
def controller():
    return AppController()


@pytest.fixture
def host(tk_root):
    frame = ctk.CTkFrame(tk_root)
    yield frame
    frame.destroy()


def _direct(tab):
    """Run the tab's worker and its hand-back on the calling thread."""
    tab._spawn = lambda fn, *args: fn(*args)
    tab._post = lambda callback, *args: callback(*args)
    return tab


@pytest.fixture
def tab(host, controller):
    from gui.folders_panel import FoldersTab

    folders = _direct(FoldersTab(host, controller))
    folders.refresh()
    return folders


def _labels(widget):
    out = []
    for child in widget.winfo_children():
        if isinstance(child, ctk.CTkLabel):
            out.append(child.cget("text"))
        out += _labels(child)
    return out


def _folder(tmp_path, name):
    path = tmp_path / name
    path.mkdir()
    return str(path)


def _status(view, row=0):
    return view.rows[row].status.cget("text")


def _type(view, *values, row=0):
    for var, value in zip(view.rows[row].vars, values):
        var.set(value)


def _read_only_folder(tmp_path, name="locked"):
    """A folder nothing can be created in, or a skip when this account can write anywhere."""
    path = tmp_path / name
    path.mkdir()
    path.chmod(0o555)
    if fs.can_write(path):
        path.chmod(0o755)
        pytest.skip("this account can write into a read-only folder")
    return path


@pytest.fixture(autouse=True)
def _no_background_prefill(monkeypatch):
    """The Import page looks for the newest TMS archive on a thread that calls ``after``; with no mainloop
    running here that would stall whichever test touches Tk next. Not under test."""
    from gui.file_panel import FilePanel

    monkeypatch.setattr(FilePanel, "_start_archive_prefill", lambda self, saved_csv: None)


@pytest.fixture(autouse=True)
def _unlock(tmp_path):
    yield
    for path in tmp_path.rglob("*"):
        try:
            path.chmod(0o755)
        except OSError:
            pass


# ── the table covers every saved path ────────────────────────────────────────────────────────────


def test_every_saved_path_has_a_folders_field():
    path_keys = {
        us.KEY_MEM_DIR, us.KEY_CSP_DIR, us.KEY_CMAP_DIR, us.KEY_XLSX_DIR, us.KEY_CSV_FILE,
        us.KEY_EXPORT_CSV, us.KEY_EXPORT_PDF,
        us.KEY_REDCAP_DATA_DIR, us.KEY_REDCAP_DICT_DIR, us.KEY_REDCAP_TEMPLATE_DIR,
        us.KEY_REDCAP_EXPORT_DIR, us.KEY_REDCAP_XLSX_DIR,
        us.KEY_HANDOFF_LIST_EXPORT_DIR, us.KEY_HANDOFF_LIST_IMPORT_DIR, us.KEY_HANDOFF_REPORTS_DIR,
        us.KEY_SYNC_PAIRS,
    }
    assert {f.key for f in fs.FIELDS} == path_keys
    assert len({f.slug for f in fs.FIELDS}) == len(fs.FIELDS)
    # the "scan subfolders" flags that exist are the four import folders'
    assert {f.recursive_key for f in fs.FIELDS if f.recursive_key} == {
        us.KEY_MEM_RECURSIVE, us.KEY_CSP_RECURSIVE, us.KEY_CMAP_RECURSIVE, us.KEY_XLSX_RECURSIVE,
    }


def test_settings_has_a_folders_tab_after_tms_results(tk_root, controller):
    from gui.settings_panel import SettingsPanel

    host = ctk.CTkFrame(tk_root)
    panel = SettingsPanel(host, controller, on_back=lambda: None)
    try:
        assert panel._tabs._name_list == [
            SettingsPanel.TAB_QUICK_START, SettingsPanel.TAB_NEW_VISITS,
            SettingsPanel.TAB_TMS_RESULTS, SettingsPanel.TAB_FOLDERS,
        ]
        panel.select_tab(SettingsPanel.TAB_FOLDERS)
        assert panel._tabs.get() == "Folders"
    finally:
        host.destroy()


def test_the_tab_groups_the_folders_by_workflow_step(tab):
    texts = _labels(tab)
    steps = [t for t in texts if t in fs.STEPS]
    assert steps == list(fs.STEPS), "every step heading, in workflow order"
    assert set(tab._views) == {f.slug for f in fs.FIELDS}
    for f in fs.FIELDS:
        assert f.label in texts


# ── showing what is saved ────────────────────────────────────────────────────────────────────────


def test_it_shows_what_the_pages_saved_including_lists_and_flags(tab, tmp_path):
    a, b = _folder(tmp_path, "mem_a"), _folder(tmp_path, "mem_b")
    pair = {"source": _folder(tmp_path, "src"), "destination": _folder(tmp_path, "dst")}
    us.save_defaults(**{
        us.KEY_MEM_DIR: [a, b], us.KEY_MEM_RECURSIVE: True,
        us.KEY_EXPORT_CSV: str(tmp_path), us.KEY_SYNC_PAIRS: [pair],
        us.KEY_CSV_FILE: str(tmp_path / "df.csv"),
    })

    tab.refresh()

    mem = tab._views["mem"]
    assert [r.vars[0].get() for r in mem.rows] == [a, b]
    assert mem.recursive_var.get() is True
    assert tab._views["csp"].recursive_var.get() is False
    assert tab._views["export_csv"].value() == str(tmp_path)
    assert tab._views["sync"].value() == [pair]
    assert tab._views["csv"].value() == str(tmp_path / "df.csv")


def test_a_legacy_single_string_mem_folder_shows_as_one_row(tab, tmp_path):
    only = _folder(tmp_path, "old")
    us.save_defaults(**{us.KEY_MEM_DIR: only})

    tab.refresh()

    assert tab._views["mem"].value() == [only]
    assert len(tab._views["mem"].rows) == 1


def test_the_notes_say_what_else_a_change_affects(tab):
    texts = _labels(tab)
    assert "The TMS results archive folder is set separately in TMS Results." in texts
    assert any("dispatch app" in t for t in texts)


# ── status lines ─────────────────────────────────────────────────────────────────────────────────


def test_a_field_with_nothing_saved_says_not_set(tab):
    assert _status(tab._views["mem"]) == fs.STATUS_NOT_SET
    assert _status(tab._views["export_pdf"]) == fs.STATUS_NOT_SET
    assert _status(tab._views["sync"]) == fs.STATUS_NOT_SET


def test_found_and_not_found_for_a_folder_and_for_the_archive_csv(tab, tmp_path):
    here = _folder(tmp_path, "mem")
    csv = tmp_path / "df.csv"
    csv.write_text("a\n")
    us.save_defaults(**{
        us.KEY_MEM_DIR: [here, str(tmp_path / "gone")], us.KEY_CSV_FILE: str(csv),
        us.KEY_REDCAP_DATA_DIR: str(tmp_path / "also_gone"),
    })

    tab.refresh()

    mem = tab._views["mem"]
    assert [_status(mem, 0), _status(mem, 1)] == [fs.STATUS_FOUND, fs.STATUS_NOT_FOUND]
    assert _status(tab._views["csv"]) == fs.STATUS_FOUND
    assert _status(tab._views["redcap_data"]) == fs.STATUS_NOT_FOUND
    csv.unlink()
    tab.check(tab._views["csv"])
    assert _status(tab._views["csv"]) == fs.STATUS_NOT_FOUND


def test_a_folder_the_app_writes_into_says_cant_write_here_when_it_cannot(tab, tmp_path):
    locked = _read_only_folder(tmp_path)
    open_folder = _folder(tmp_path, "open")
    us.save_defaults(**{
        us.KEY_EXPORT_PDF: str(locked), us.KEY_EXPORT_CSV: open_folder,
        us.KEY_REDCAP_DATA_DIR: str(locked),   # a folder the app only reads
    })

    tab.refresh()

    assert _status(tab._views["export_pdf"]) == fs.STATUS_CANT_WRITE
    assert _status(tab._views["export_csv"]) == fs.STATUS_FOUND
    assert _status(tab._views["redcap_data"]) == fs.STATUS_FOUND, "reading needs no write access"


def test_the_write_probe_creates_and_removes_a_file_and_leaves_nothing_behind(tmp_path, monkeypatch):
    seen = []
    real = fs.tempfile.mkstemp

    def spy(*args, **kwargs):
        fd, name = real(*args, **kwargs)
        seen.append(name)
        return fd, name

    monkeypatch.setattr(fs.tempfile, "mkstemp", spy)
    monkeypatch.setattr(fs.os, "access", lambda *a, **k: pytest.fail("os.access is not a write test"))

    assert fs.check_dir(str(tmp_path), writes=True).text == fs.STATUS_FOUND

    assert len(seen) == 1 and Path(seen[0]).name.startswith(fs.PROBE_PREFIX)
    assert list(tmp_path.iterdir()) == []


def test_a_legacy_export_default_that_names_a_file_is_checked_by_its_folder(tab, tmp_path):
    us.save_defaults(**{us.KEY_EXPORT_CSV: str(tmp_path / "old_name.csv")})

    tab.refresh()

    assert _status(tab._views["export_csv"]) == fs.STATUS_FOUND


def test_a_backup_pair_shows_both_ends(tab, tmp_path):
    src = _folder(tmp_path, "src")
    us.save_defaults(**{us.KEY_SYNC_PAIRS: [
        {"source": src, "destination": str(tmp_path / "new_backup")},
        {"source": str(tmp_path / "nope"), "destination": str(tmp_path)},
    ]})

    tab.refresh()

    sync = tab._views["sync"]
    assert _status(sync, 0) == f"Source: Found · Destination: {fs.STATUS_WILL_BE_CREATED}"
    assert _status(sync, 1) == "Source: Not found · Destination: Found"


def test_an_edit_not_saved_yet_is_marked_so(tab, tmp_path):
    view = tab._views["export_csv"]
    _type(view, str(tmp_path))

    tab.check(view)

    assert _status(view) == f"{fs.STATUS_FOUND} · not saved yet"


def test_browse_fills_the_box_and_checks_it(tab, tmp_path, monkeypatch):
    from gui import folders_panel

    chosen = _folder(tmp_path, "picked")
    monkeypatch.setattr(folders_panel.filedialog, "askdirectory", lambda **kw: chosen)
    view = tab._views["export_pdf"]

    tab.browse(view, view.rows[0].vars[0])

    assert view.value() == chosen
    assert _status(view) == f"{fs.STATUS_FOUND} · not saved yet"
    assert us.load_defaults()[us.KEY_EXPORT_PDF] == "", "browsing alone saves nothing"


def test_the_checks_run_off_the_tk_thread(host, controller, tk_root, tmp_path, monkeypatch):
    """The real worker: the check runs on another thread and its answer lands through ``after``."""
    from gui.folders_panel import FoldersTab

    us.save_defaults(**{us.KEY_EXPORT_CSV: str(tmp_path)})
    threads = []
    real = controller.folder_check

    def check(slug, item):
        threads.append(threading.current_thread())
        return real(slug, item)

    monkeypatch.setattr(controller, "folder_check", check)
    folders = FoldersTab(host, controller)

    folders.refresh()

    view = folders._views["export_csv"]
    assert run_mainloop_until(tk_root, lambda: _status(view) == fs.STATUS_FOUND)
    assert threads and all(t is not threading.main_thread() for t in threads)


def test_a_stale_check_cannot_overwrite_a_newer_one(tab, tmp_path):
    view = tab._views["export_csv"]
    _type(view, str(tmp_path))
    tab.check(view)
    older = view.generation - 1

    tab._apply_status(view, older, [(0, fs.FolderStatus(fs.LEVEL_FAIL, "stale answer"))])

    assert _status(view) != "stale answer"


# ── a change here is seen by the page ────────────────────────────────────────────────────────────


def _save(tab, slug, *rows, recursive=False):
    view = tab._views[slug]
    saved, saved_recursive = tab._controller.folder_values()[slug]
    view.set_values([] if view.field.kind in ("dirs", "pairs") else "", False)
    # Empty boxes, but the baseline is what is really saved (as on screen), so "unchanged" means unchanged.
    view.saved_value, view.saved_recursive = saved, saved_recursive
    for index, values in enumerate(rows):
        if index >= len(view.rows):
            view.add_row()
        _type(view, *(values if isinstance(values, tuple) else (values,)), row=index)
    view.recursive_var.set(recursive)
    tab.on_save(view)
    return view


def test_an_import_folder_saved_here_shows_on_the_import_page(tab, controller, host, tmp_path):
    from gui.file_panel import FilePanel

    page = FilePanel(host, controller, on_next=lambda: None)
    a, b = _folder(tmp_path, "mem_a"), _folder(tmp_path, "mem_b")
    csv = tmp_path / "df.csv"
    csv.write_text("a\n")

    _save(tab, "mem", a, b, recursive=True)
    _save(tab, "csv", str(csv))
    page.refresh()

    assert page._collect_dir_paths("mem") == [a, b]
    assert page._recursive_vars["mem"].get() is True
    assert page._csv_var.get() == str(csv)
    assert us.load_defaults()[us.KEY_MEM_DIR] == [a, b]


def test_an_import_folder_saved_on_the_page_shows_here(tab, controller, host, tmp_path):
    from gui.file_panel import FilePanel

    page = FilePanel(host, controller, on_next=lambda: None)
    page.refresh()
    mem = _folder(tmp_path, "from_the_page")
    page._set_dir_paths("mem", [mem])
    page._recursive_vars["mem"].set(True)
    page._save_mem.set(True)

    page._handle_next()
    tab.refresh()

    view = tab._views["mem"]
    assert view.value() == [mem] and view.recursive_var.get() is True
    assert _status(view) == fs.STATUS_FOUND


def test_export_folders_saved_here_show_on_the_export_page_and_back(
        tab, controller, host, tmp_path, monkeypatch):
    from gui.export_panel import ExportPanel

    # not under test: the page's "Will send: ..." line loads the archive CSVs on a worker thread
    monkeypatch.setattr(ExportPanel, "_start_plan_check", lambda self: None)
    page = ExportPanel(host, controller, on_next=lambda: None, on_back=lambda: None)
    csv_dir, pdf_dir = _folder(tmp_path, "csv"), _folder(tmp_path, "pdf")

    _save(tab, "export_csv", csv_dir)
    _save(tab, "export_pdf", pdf_dir)
    page.refresh()

    assert page._csv_dir.get() == csv_dir and page._pdf_dir.get() == pdf_dir
    assert controller.default_export_folder("csv") == csv_dir

    # ...and the page's own save is what the tab reads next time
    other = _folder(tmp_path, "csv2")
    us.save_defaults(**{us.KEY_EXPORT_CSV: other})
    tab.refresh()
    assert tab._views["export_csv"].value() == other


def test_redcap_folders_saved_here_replace_what_the_redcap_page_holds(tab, controller, host, tmp_path):
    from gui.redcap_panel import RedcapPanel

    page = RedcapPanel(host, controller, on_next=lambda: None, on_back=lambda: None)
    first, second = _folder(tmp_path, "r1"), _folder(tmp_path, "r2")
    _save(tab, "redcap_data", first)
    page.refresh()
    assert page._data_var.get() == first

    _save(tab, "redcap_data", second)
    page.refresh()
    assert page._data_var.get() == second, "a change made on the Folders tab wins over the old box"

    # and what the tech typed but never saved survives a plain return to the page
    page._dict_var.set("typed, not saved")
    page.refresh()
    assert page._dict_var.get() == "typed, not saved"


def test_redcap_folders_saved_on_the_page_show_here(tab, controller, host, tmp_path):
    from gui.redcap_panel import RedcapPanel

    page = RedcapPanel(host, controller, on_next=lambda: None, on_back=lambda: None)
    page.refresh()
    mine = _folder(tmp_path, "mine")
    controller.save_redcap_defaults(dict_dir=mine)  # what the page's "Save as default" calls

    tab.refresh()

    assert tab._views["redcap_dict"].value() == mine


def test_backup_pairs_saved_here_show_on_the_sync_page_and_back(tab, controller, host, tmp_path):
    from gui.sync_panel import SyncPanel

    page = SyncPanel(host, controller, on_next=lambda: None, on_back=lambda: None)
    src, dst = _folder(tmp_path, "src"), _folder(tmp_path, "dst")
    src2, dst2 = _folder(tmp_path, "src2"), _folder(tmp_path, "dst2")

    _save(tab, "sync", (src, dst), (src2, dst2))
    page.refresh()

    got = [(r["src_var"].get(), r["dst_var"].get()) for r in page._pair_rows]
    assert got == [(src, dst), (src2, dst2)]

    controller.save_sync_defaults([{"source": src2, "destination": dst2}])  # the page's save
    tab.refresh()
    assert tab._views["sync"].value() == [{"source": src2, "destination": dst2}]


def test_hand_off_folders_saved_here_show_on_the_new_visit_tab(host, controller, tmp_path):
    from gui.settings_panel import SettingsPanel

    panel = SettingsPanel(host, controller, on_back=lambda: None)
    _direct(panel._folders)
    panel.refresh()
    export, imports, reports = (_folder(tmp_path, n) for n in ("out", "in", "reports"))

    for slug, path in (("handoff_export", export), ("handoff_import", imports),
                       ("handoff_reports", reports)):
        _save(panel._folders, slug, path)

    shown = {k: v.get() for k, v in panel._new_visits._path_vars.items()}
    assert shown == {"list_export_dir": export, "list_import_dir": imports, "reports_dir": reports}
    assert controller.get_handoff_settings()["list_export_dir"] == export


def test_hand_off_folders_saved_on_the_new_visit_tab_show_here(host, controller, tmp_path):
    from gui.settings_panel import SettingsPanel

    panel = SettingsPanel(host, controller, on_back=lambda: None)
    _direct(panel._folders)
    panel.refresh()
    mine = _folder(tmp_path, "mine")
    for var in panel._new_visits._path_vars.values():
        var.set(mine)

    panel._new_visits._on_save()
    panel.refresh()

    assert panel._folders._views["handoff_reports"].value() == mine


def test_the_quick_start_summary_follows_a_save_here(host, controller, tmp_path):
    from gui.settings_panel import SettingsPanel

    panel = SettingsPanel(host, controller, on_back=lambda: None)
    _direct(panel._folders)
    panel.refresh()
    mem = _folder(tmp_path, "mem_for_summary")

    _save(panel._folders, "mem", mem)

    assert any(mem in t for t in _labels(panel._scroll))


# ── Clear ────────────────────────────────────────────────────────────────────────────────────────


def test_clear_forgets_the_folder_for_the_page_too(tab, controller, host, tmp_path):
    from gui.file_panel import FilePanel

    mem = _folder(tmp_path, "mem")
    _save(tab, "mem", mem, recursive=True)
    page = FilePanel(host, controller, on_next=lambda: None)
    page.refresh()
    assert page._collect_dir_paths("mem") == [mem]

    tab.on_clear(tab._views["mem"])
    page.refresh()

    saved = us.load_defaults()
    assert saved[us.KEY_MEM_DIR] == "" and saved[us.KEY_MEM_RECURSIVE] is False
    assert page._collect_dir_paths("mem") == [] and page._recursive_vars["mem"].get() is False
    view = tab._views["mem"]
    assert view.value() == [] and _status(view) == fs.STATUS_NOT_SET
    assert view.message.cget("text") == "Cleared."


def test_clear_on_a_single_folder_and_on_backup_pairs(tab, controller, tmp_path):
    csv_dir = _folder(tmp_path, "c")
    _save(tab, "export_csv", csv_dir)
    _save(tab, "sync", (_folder(tmp_path, "s"), _folder(tmp_path, "d")))

    tab.on_clear(tab._views["export_csv"])
    tab.on_clear(tab._views["sync"])

    saved = us.load_defaults()
    assert saved[us.KEY_EXPORT_CSV] == "" and saved[us.KEY_SYNC_PAIRS] == []
    assert controller.get_default_export_paths()["csv"] == ""
    assert controller.get_sync_defaults() == []


def test_clearing_one_folder_leaves_the_others(tab, tmp_path):
    keep = _folder(tmp_path, "keep")
    _save(tab, "export_pdf", keep)
    _save(tab, "export_csv", _folder(tmp_path, "gone"))

    tab.on_clear(tab._views["export_csv"])

    assert us.load_defaults()[us.KEY_EXPORT_PDF] == keep


def test_clear_all_defaults_empties_the_folders_tab_too(host, controller, tmp_path):
    from gui.settings_panel import SettingsPanel

    panel = SettingsPanel(host, controller, on_back=lambda: None)
    _direct(panel._folders)
    panel.refresh()
    _save(panel._folders, "mem", _folder(tmp_path, "mem"))

    class Popup:
        destroyed = False

        def destroy(self):
            self.destroyed = True

    popup = Popup()
    panel._do_clear(popup)

    assert popup.destroyed
    assert panel._folders._views["mem"].value() == []
    assert _status(panel._folders._views["mem"]) == fs.STATUS_NOT_SET
    assert us.load_defaults()[us.KEY_MEM_DIR] == ""


def test_clear_all_defaults_keeps_its_confirmation(host, controller, monkeypatch):
    """The red button asks first (the popup is built, nothing is cleared until Clear All is pressed)."""
    from gui.settings_panel import SettingsPanel

    panel = SettingsPanel(host, controller, on_back=lambda: None)
    called = []
    monkeypatch.setattr(controller, "clear_all_defaults", lambda: called.append(True))
    monkeypatch.setattr(ctk.CTkToplevel, "grab_set", lambda self: None)

    panel._confirm_clear_defaults()

    assert called == []
    popups = [w for w in panel.winfo_children() if isinstance(w, ctk.CTkToplevel)]
    try:
        assert popups and "Are you sure" in "\n".join(_labels(popups[0]))
    finally:
        for popup in popups:
            popup.destroy()


# ── Save checks the folder first ─────────────────────────────────────────────────────────────────


def test_save_refuses_a_missing_read_folder_and_saves_nothing(tab, tmp_path):
    good = _folder(tmp_path, "good")
    gone = str(tmp_path / "gone")

    view = _save(tab, "mem", good, gone)

    assert us.load_defaults()[us.KEY_MEM_DIR] == ""
    message = view.message.cget("text")
    assert message.startswith("Nothing was saved.") and gone in message and good not in message
    assert fs.STATUS_NOT_FOUND in message
    assert _status(view, 1) == f"{fs.STATUS_NOT_FOUND} · not saved yet"


def test_save_refuses_an_unwritable_write_folder(tab, tmp_path):
    locked = _read_only_folder(tmp_path)

    view = _save(tab, "export_pdf", str(locked))

    assert us.load_defaults()[us.KEY_EXPORT_PDF] == ""
    assert fs.STATUS_CANT_WRITE in view.message.cget("text")


def test_save_accepts_a_read_only_folder_for_a_field_the_app_only_reads(tab, controller, tmp_path):
    locked = _read_only_folder(tmp_path)

    _save(tab, "redcap_data", str(locked))

    assert us.load_defaults()[us.KEY_REDCAP_DATA_DIR] == str(locked)


def test_save_refuses_a_missing_archive_csv_and_a_folder_in_its_place(tab, tmp_path):
    view = _save(tab, "csv", str(tmp_path / "nothing.csv"))
    assert us.load_defaults()[us.KEY_CSV_FILE] == ""
    assert fs.STATUS_NOT_FOUND in view.message.cget("text")

    _save(tab, "csv", str(tmp_path))  # a folder is not the file
    assert us.load_defaults()[us.KEY_CSV_FILE] == ""


def test_save_refuses_a_half_filled_backup_pair_and_a_missing_source(tab, tmp_path):
    src = _folder(tmp_path, "src")

    view = _save(tab, "sync", (src, ""))
    assert us.load_defaults()[us.KEY_SYNC_PAIRS] == []
    assert "each pair needs both" in view.message.cget("text")

    view = _save(tab, "sync", (str(tmp_path / "nope"), str(tmp_path)))
    assert us.load_defaults()[us.KEY_SYNC_PAIRS] == []
    assert fs.STATUS_NOT_FOUND in view.message.cget("text")


def test_a_backup_destination_that_does_not_exist_yet_is_accepted(tab, tmp_path):
    src = _folder(tmp_path, "src")
    dst = str(tmp_path / "backup_to_be_made")

    view = _save(tab, "sync", (src, dst))

    assert us.load_defaults()[us.KEY_SYNC_PAIRS] == [{"source": src, "destination": dst}]
    assert view.message.cget("text") == "Saved."


def test_a_good_save_says_saved_drops_blank_rows_and_repeats(tab, tmp_path):
    a = _folder(tmp_path, "a")
    view = tab._views["mem"]
    view.set_values([], False)
    _type(view, a)
    view.add_row()           # left blank
    view.add_row([a])        # a repeat

    tab.on_save(view)

    assert us.load_defaults()[us.KEY_MEM_DIR] == [a]
    assert view.message.cget("text") == "Saved."
    assert len(view.rows) == 1 and _status(view) == fs.STATUS_FOUND


def test_saving_an_empty_field_clears_it(tab, tmp_path):
    _save(tab, "export_csv", _folder(tmp_path, "x"))

    view = _save(tab, "export_csv", "")

    assert us.load_defaults()[us.KEY_EXPORT_CSV] == ""
    assert view.message.cget("text") == "Cleared."


def test_save_checks_off_the_tk_thread_and_saves_on_it(host, controller, tk_root, tmp_path, monkeypatch):
    from gui.folders_panel import FoldersTab

    folders = FoldersTab(host, controller)
    folders.refresh()
    threads = []
    real = controller.folder_problems

    def problems(slug, value):
        threads.append(threading.current_thread())
        return real(slug, value)

    monkeypatch.setattr(controller, "folder_problems", problems)
    view = folders._views["export_csv"]
    _type(view, str(tmp_path))

    folders.on_save(view)

    assert view.busy, "the buttons wait while the folder is checked"
    assert run_mainloop_until(tk_root, lambda: view.message.cget("text") == "Saved.")
    assert threads and all(t is not threading.main_thread() for t in threads)
    assert not view.busy
    assert us.load_defaults()[us.KEY_EXPORT_CSV] == str(tmp_path)


def test_saving_a_folder_turns_its_quick_start_step_back_on(tab, controller, tmp_path):
    controller.set_step_skipped(us.STEP_EXPORT_CSV, True)
    controller.set_step_skipped(us.STEP_SYNC, True)

    _save(tab, "export_csv", _folder(tmp_path, "csv"))
    _save(tab, "sync", (_folder(tmp_path, "s"), _folder(tmp_path, "d")))

    assert not controller.is_step_skipped(us.STEP_EXPORT_CSV)
    assert not controller.is_step_skipped(us.STEP_SYNC)


def test_clearing_a_folder_only_touches_its_own_step(tab, controller, tmp_path):
    _save(tab, "export_pdf", _folder(tmp_path, "pdf"))
    controller.set_step_skipped(us.STEP_EMAIL, True)

    tab.on_clear(tab._views["export_pdf"])

    assert controller.is_step_skipped(us.STEP_EMAIL)
    assert controller.is_step_skipped(us.STEP_EXPORT_PDF)
    assert not controller.is_step_skipped(us.STEP_EXPORT_CSV)


def test_remove_row_keeps_one_blank_row_and_the_x_button_removes_the_others(tab, tmp_path):
    view = tab._views["mem"]
    view.set_values([_folder(tmp_path, "a"), _folder(tmp_path, "b")], False)

    view.remove_row(view.rows[0])
    assert len(view.rows) == 1
    view.remove_row(view.rows[0])

    assert len(view.rows) == 1 and view.value() == []


# ── review fixes: stale tabs, Quick Start steps, write errors, archive CSV fallback ───────────────


def test_saving_the_hand_off_folders_on_the_new_visit_tab_refreshes_the_folders_tab(host, controller, tmp_path):
    from gui.settings_panel import SettingsPanel

    panel = SettingsPanel(host, controller, on_back=lambda: None)
    _direct(panel._folders)
    panel.refresh()
    mine = _folder(tmp_path, "mine")
    for var in panel._new_visits._path_vars.values():
        var.set(mine)

    assert panel._new_visits._save()  # no panel.refresh(): the save itself brings the Folders tab along

    for slug in ("handoff_export", "handoff_import", "handoff_reports"):
        view = panel._folders._views[slug]
        assert view.value() == mine and not view.dirty()


def test_a_later_save_on_folders_cannot_put_the_old_hand_off_folder_back(host, controller, tmp_path):
    from gui.settings_panel import SettingsPanel

    panel = SettingsPanel(host, controller, on_back=lambda: None)
    _direct(panel._folders)
    panel.refresh()
    old = _folder(tmp_path, "old")
    _save(panel._folders, "handoff_reports", old)
    new = _folder(tmp_path, "new")
    panel._new_visits._path_vars["reports_dir"].set(new)
    assert panel._new_visits._save()

    panel._folders.on_save(panel._folders._views["handoff_reports"])

    assert us.load_defaults()[us.KEY_HANDOFF_REPORTS_DIR] == new


def test_save_does_not_write_a_folder_the_user_did_not_edit(tab, controller, tmp_path, monkeypatch):
    mine = _folder(tmp_path, "mine")
    _save(tab, "export_csv", mine)
    written = []
    monkeypatch.setattr(controller, "folder_save", lambda *a, **k: written.append(a))
    view = tab._views["export_csv"]

    tab.on_save(view)

    assert written == []
    assert view.message.cget("text") == "Nothing to save: no changes."
    assert not view.busy


def _fill_redcap(tab, tmp_path, skip=()):
    for slug in ("redcap_data", "redcap_dict", "redcap_template", "redcap_export"):
        if slug not in skip:
            _save(tab, slug, _folder(tmp_path, slug))


def test_redcap_step_comes_back_only_when_all_four_folders_are_set(tab, controller, tmp_path):
    controller.set_step_skipped(us.STEP_REDCAP, True)

    _fill_redcap(tab, tmp_path, skip=("redcap_export",))
    assert controller.is_step_skipped(us.STEP_REDCAP), "three of four is not enough"

    _save(tab, "redcap_export", _folder(tmp_path, "redcap_export"))
    assert not controller.is_step_skipped(us.STEP_REDCAP)


def test_clearing_one_required_redcap_folder_turns_the_step_off(tab, controller, tmp_path):
    _fill_redcap(tab, tmp_path)
    assert not controller.is_step_skipped(us.STEP_REDCAP)

    tab.on_clear(tab._views["redcap_dict"])

    assert controller.is_step_skipped(us.STEP_REDCAP)


def test_saving_one_required_redcap_folder_blank_turns_the_step_off(tab, controller, tmp_path):
    _fill_redcap(tab, tmp_path)

    _save(tab, "redcap_template", "")

    assert controller.is_step_skipped(us.STEP_REDCAP)


def test_the_optional_redcap_change_report_folder_does_not_move_the_step(tab, controller, tmp_path):
    _fill_redcap(tab, tmp_path)

    tab.on_clear(tab._views["redcap_xlsx"])
    assert not controller.is_step_skipped(us.STEP_REDCAP)


def test_export_steps_follow_the_export_pages_rule_per_folder(tab, controller, tmp_path):
    controller.set_step_skipped(us.STEP_EXPORT_CSV, True)
    controller.set_step_skipped(us.STEP_EXPORT_PDF, True)

    _save(tab, "export_csv", _folder(tmp_path, "csv"))
    assert not controller.is_step_skipped(us.STEP_EXPORT_CSV)
    assert controller.is_step_skipped(us.STEP_EXPORT_PDF)

    _save(tab, "export_pdf", _folder(tmp_path, "pdf"))
    tab.on_clear(tab._views["export_csv"])
    assert controller.is_step_skipped(us.STEP_EXPORT_CSV)
    assert not controller.is_step_skipped(us.STEP_EXPORT_PDF)

    tab.on_clear(tab._views["export_pdf"])
    assert {us.STEP_EXPORT_CSV, us.STEP_EXPORT_PDF} <= controller.get_skipped_steps()


def test_backup_step_follows_the_sync_pages_rule(tab, controller, tmp_path):
    src, dst = _folder(tmp_path, "s"), _folder(tmp_path, "d")
    controller.set_step_skipped(us.STEP_SYNC, True)

    _save(tab, "sync", (src, dst))
    assert not controller.is_step_skipped(us.STEP_SYNC)

    tab.on_clear(tab._views["sync"])
    assert controller.is_step_skipped(us.STEP_SYNC)


def test_a_settings_write_error_on_save_shows_in_the_error_colour(tab, controller, tmp_path, monkeypatch):
    from gui.theme import ERROR_COLOR

    def broken(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(controller, "folder_save", broken)
    monkeypatch.setattr(controller, "folder_clear", broken)
    view = tab._views["export_csv"]
    _type(view, _folder(tmp_path, "x"))

    tab.on_save(view)
    assert "Could not save: disk full" in view.message.cget("text")
    assert view.message.cget("text_color") == ERROR_COLOR
    assert not view.busy and view.dirty()  # nothing pretended to be saved

    tab.on_clear(view)
    assert "Could not clear: disk full" in view.message.cget("text")
    assert view.message.cget("text_color") == ERROR_COLOR


@pytest.fixture
def archive(controller, tmp_path, monkeypatch):
    folder = tmp_path / "archive"
    folder.mkdir()
    (folder / "SNBR_Data_202601010000.csv").write_text("a")
    newest = folder / "SNBR_Data_202602020000.csv"
    newest.write_text("b")
    monkeypatch.setattr(AppController, "_CSV_ARCHIVE_DIR", folder)
    return folder, newest


def test_folders_says_which_archive_csv_the_app_uses_when_none_is_saved(host, archive):
    from gui.folders_panel import FoldersTab

    folder, newest = archive
    controller = AppController()  # started after the archive existed: the Import page's fallback
    folders = _direct(FoldersTab(host, controller))
    folders.refresh()

    assert _status(folders._views["csv"]) == f"Not set (using newest in {folder}: {newest.name})"
    assert controller._csv_path == str(newest)


def test_clearing_the_archive_csv_goes_back_to_the_start_up_fallback(host, archive, tmp_path):
    from gui.folders_panel import FoldersTab

    folder, newest = archive
    controller = AppController()
    mine = tmp_path / "mine.csv"
    mine.write_text("c")
    folders = _direct(FoldersTab(host, controller))
    folders.refresh()
    _save(folders, "csv", str(mine))
    assert controller._csv_path == str(mine)

    folders.on_clear(folders._views["csv"])

    assert controller._csv_path == str(newest)
    assert _status(folders._views["csv"]).startswith("Not set (using newest in ")
    assert AppController()._csv_path == str(newest)  # what the next start-up does too


def test_with_no_archive_at_all_the_csv_says_plain_not_set(host, controller, tmp_path, monkeypatch):
    from gui.folders_panel import FoldersTab

    monkeypatch.setattr(AppController, "_CSV_ARCHIVE_DIR", tmp_path / "nothing_here")
    folders = _direct(FoldersTab(host, controller))
    folders.refresh()
    folders.on_clear(folders._views["csv"])

    assert _status(folders._views["csv"]) == "Not set"
    assert controller._csv_path == ""
