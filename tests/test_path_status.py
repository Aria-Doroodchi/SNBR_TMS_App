"""Settings-tab path status lines and the new Save-time folder checks (both apps).

Hidden windows only; the status worker is run synchronously so nothing races.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

ctk = pytest.importorskip("customtkinter")

from dispatch import settings as ds
from clinical import settings as cs
from dispatch_gui import path_status as dps
from clinical_gui import path_status as cps


@pytest.fixture(params=[dps, cps], ids=["dispatch", "clinical"])
def mod(request):
    return request.param


def _no_write(monkeypatch, mod, blocked: Path):
    real = mod.can_write_folder

    def fake(folder):
        return False if Path(folder) == blocked else real(folder)
    monkeypatch.setattr(mod, "can_write_folder", fake)


# -- check_path ------------------------------------------------------------------

def test_empty_is_not_set(mod):
    for kind in (mod.KIND_FILE, mod.KIND_DIR, mod.KIND_WRITE_DIR, mod.KIND_WRITE_FILE):
        assert mod.check_path("  ", kind) == mod.STATUS_NOT_SET


def test_files_found_and_not_found(mod, tmp_path):
    f = tmp_path / "a.xlsx"
    f.write_text("x")
    assert mod.check_path(str(f), mod.KIND_FILE) == "Found"
    assert mod.check_path(str(tmp_path / "nope.xlsx"), mod.KIND_FILE) == "Not found"
    assert mod.check_path(str(tmp_path), mod.KIND_FILE) == "Not found"


def test_read_folder(mod, tmp_path):
    assert mod.check_path(str(tmp_path), mod.KIND_DIR) == "Found"
    assert mod.check_path(str(tmp_path / "gone"), mod.KIND_DIR) == "Not found"


def test_write_folder(mod, tmp_path, monkeypatch):
    assert mod.check_path(str(tmp_path), mod.KIND_WRITE_DIR) == "Found"
    assert mod.check_path(str(tmp_path / "new" / "sub"), mod.KIND_WRITE_DIR) == mod.STATUS_WILL_CREATE
    _no_write(monkeypatch, mod, tmp_path)
    assert mod.check_path(str(tmp_path), mod.KIND_WRITE_DIR) == "Can't write here"
    assert mod.check_path(str(tmp_path / "new"), mod.KIND_WRITE_DIR) == "Can't write here"


def test_write_folder_that_is_a_file_is_not_found(mod, tmp_path):
    f = tmp_path / "f"
    f.write_text("x")
    assert mod.check_path(str(f), mod.KIND_WRITE_DIR) == "Not found"


def test_write_file(mod, tmp_path, monkeypatch):
    ledger = tmp_path / "share" / "ledger.jsonl"
    assert mod.check_path(str(ledger), mod.KIND_WRITE_FILE) == mod.STATUS_WILL_CREATE
    ledger.parent.mkdir()
    assert mod.check_path(str(ledger), mod.KIND_WRITE_FILE) == mod.STATUS_WILL_CREATE
    ledger.write_text("")
    assert mod.check_path(str(ledger), mod.KIND_WRITE_FILE) == "Found"
    _no_write(monkeypatch, mod, ledger.parent)
    assert mod.check_path(str(ledger), mod.KIND_WRITE_FILE) == "Can't write here"


def test_probe_leaves_nothing_behind(mod, tmp_path):
    assert mod.can_write_folder(tmp_path)
    assert list(tmp_path.iterdir()) == []
    assert not mod.can_write_folder(tmp_path / "missing")


# -- folder_write_problem --------------------------------------------------------

def test_write_problem_none_when_ok_or_creatable(mod, tmp_path):
    assert mod.folder_write_problem("", "X") is None
    assert mod.folder_write_problem(str(tmp_path), "X") is None
    assert mod.folder_write_problem(str(tmp_path / "a" / "b"), "X") is None
    assert mod.folder_write_problem(str(tmp_path / "a" / "l.jsonl"), "X", is_file=True) is None


def test_write_problem_unwritable_and_file_in_the_way(mod, tmp_path, monkeypatch):
    f = tmp_path / "f"
    f.write_text("x")
    assert "not a folder" in mod.folder_write_problem(str(f), "Export folder")
    assert "not a folder" in mod.folder_write_problem(str(f / "x.jsonl"), "Ledger file", is_file=True)
    assert "is a folder" in mod.folder_write_problem(str(tmp_path), "Ledger file", is_file=True)
    _no_write(monkeypatch, mod, tmp_path)
    msg = mod.folder_write_problem(str(tmp_path / "new"), "Export folder")
    assert msg.startswith("Can't write to the export folder")


# -- Dispatch controller / window -----------------------------------------------

@pytest.fixture
def dispatch_controller(tmp_path, monkeypatch):
    monkeypatch.setattr(ds, "_SETTINGS_FILE", tmp_path / "settings.json")
    from dispatch_gui.controller import DispatchController
    return DispatchController()


def _dvalues(tmp_path, **over):
    v = {ds.KEY_SIZE_CAP_MB: 20, ds.KEY_IDENTIFIED_DIR: str(tmp_path / "ident"),
         ds.KEY_LEDGER_PATH: str(tmp_path / "share" / "l.jsonl")}
    v.update(over)
    return v


def test_dispatch_save_accepts_creatable_folders(dispatch_controller, tmp_path):
    assert dispatch_controller.validate(_dvalues(tmp_path)) == []


def test_dispatch_save_refuses_unwritable_identified_dir(dispatch_controller, tmp_path, monkeypatch):
    _no_write(monkeypatch, dps, tmp_path)
    problems = dispatch_controller.validate(_dvalues(tmp_path))
    assert any(p.startswith("Can't write to the identified reports folder") for p in problems)
    assert any(p.startswith("Can't write to the ledger file folder") for p in problems)
    assert dispatch_controller.save_settings(_dvalues(tmp_path)) == problems


def test_dispatch_save_refuses_ledger_inside_a_file(dispatch_controller, tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("x")
    problems = dispatch_controller.validate(_dvalues(tmp_path, **{ds.KEY_LEDGER_PATH: str(blocker / "l.jsonl")}))
    assert any("Ledger file" in p and "not a folder" in p for p in problems)


@pytest.fixture
def dispatch_window(tmp_path, monkeypatch):
    monkeypatch.setattr(ds, "_SETTINGS_FILE", tmp_path / "settings.json")
    from dispatch_gui import app as dapp
    monkeypatch.setattr(dps.PathStatusLines, "_run", lambda self, work, done: done(work()))
    try:
        win = dapp.DispatchApp()
    except Exception as exc:  # pragma: no cover
        pytest.skip(f"no display available: {exc}")
    win.withdraw()
    win.update()
    yield win
    win.destroy()


def test_dispatch_window_shows_a_status_per_path_and_follows_the_entry(dispatch_window, tmp_path):
    lines = dispatch_window._path_lines
    assert set(lines.text) == {
        "roster_path", "reports_dir", "identified_dir", "ledger_path",
        "handoff_lab_list_dir", "handoff_sri_list_dir",
    }
    assert set(lines.text.values()) == {"Not set"}
    dispatch_window._setting_vars["reports_dir"].set(str(tmp_path))
    dispatch_window._setting_vars["roster_path"].set(str(tmp_path / "missing.xlsx"))
    dispatch_window._setting_vars["identified_dir"].set(str(tmp_path / "ident"))
    dispatch_window.after(dps.DEBOUNCE_MS + 200, dispatch_window.quit)
    dispatch_window.mainloop()
    assert lines.text["reports_dir"] == "Found"
    assert lines.text["roster_path"] == "Not found"
    assert lines.text["identified_dir"] == dps.STATUS_WILL_CREATE


def test_dispatch_window_save_refusal_reaches_the_message(dispatch_window, tmp_path, monkeypatch):
    _no_write(monkeypatch, dps, tmp_path)
    dispatch_window._setting_vars["identified_dir"].set(str(tmp_path / "ident"))
    dispatch_window._on_save_settings()
    assert "Can't write to the identified reports folder" in dispatch_window._settings_msg.cget("text")


# -- Clinical controller / window -----------------------------------------------

@pytest.fixture
def clinical_controller(tmp_path, monkeypatch):
    monkeypatch.setattr(cs, "_SETTINGS_FILE", tmp_path / "settings.json")
    from clinical_gui.controller import ClinicalController
    return ClinicalController()


def test_clinical_save_accepts_existing_and_creatable_export_dir(clinical_controller, tmp_path):
    assert clinical_controller.validate({cs.KEY_EXPORT_DIR: str(tmp_path)}) == []
    assert clinical_controller.validate({cs.KEY_EXPORT_DIR: str(tmp_path / "new")}) == []


def test_clinical_save_refuses_unwritable_export_dir(clinical_controller, tmp_path, monkeypatch):
    _no_write(monkeypatch, cps, tmp_path)
    problems = clinical_controller.validate({cs.KEY_EXPORT_DIR: str(tmp_path)})
    assert len(problems) == 1 and problems[0].startswith("Can't write to the export folder")
    assert clinical_controller.save_settings({cs.KEY_EXPORT_DIR: str(tmp_path)}) == problems


def test_clinical_existing_not_a_folder_check_kept(clinical_controller, tmp_path):
    f = tmp_path / "f"
    f.write_text("x")
    assert clinical_controller.validate({cs.KEY_EXPORT_DIR: str(f)}) == [f"Export folder is not a folder: {f}"]


@pytest.fixture
def clinical_window(tmp_path, monkeypatch):
    monkeypatch.setattr(cs, "_SETTINGS_FILE", tmp_path / "settings.json")
    from clinical_gui import app as capp
    monkeypatch.setattr(cps.PathStatusLines, "_run", lambda self, work, done: done(work()))
    try:
        win = capp.ClinicalApp(autoload=False)
    except Exception as exc:  # pragma: no cover
        pytest.skip(f"no display available: {exc}")
    win.withdraw()
    win.update()
    yield win
    win.destroy()


def test_clinical_window_status_lines(clinical_window, tmp_path, monkeypatch):
    lines = clinical_window._path_lines
    assert set(lines.text) == {"csv_path", "roster_path", "export_dir"}
    f = tmp_path / "a.csv"
    f.write_text("x")
    clinical_window._setting_vars["csv_path"].set(str(f))
    clinical_window._setting_vars["roster_path"].set(str(tmp_path / "no.xlsx"))
    _no_write(monkeypatch, cps, tmp_path)
    clinical_window._setting_vars["export_dir"].set(str(tmp_path))
    clinical_window.after(cps.DEBOUNCE_MS + 200, clinical_window.quit)
    clinical_window.mainloop()
    assert lines.text["csv_path"] == "Found"
    assert lines.text["roster_path"] == "Not found"
    assert lines.text["export_dir"] == "Can't write here"
