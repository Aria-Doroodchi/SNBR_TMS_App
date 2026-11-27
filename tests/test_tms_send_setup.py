"""tms_send settings, Check setup and delivery status (no display, no OneDrive, no Windows needed).

Windows-only parts (OneDrive process list, free disk space, the OneDrive environment variables) are
injected or set through the environment, so everything runs on macOS and Linux too.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import user_settings as us
from tms_send import (CONTACT_NAME, MAX_ATTEMPTS, MIN_FREE_BYTES, OUTBOX_FOLDER_NAME,
                      RECEIPTS_FOLDER_NAME, WAITING_WARN_DAYS, checks, settings, status)
from tms_send.model import CHECK_FAIL, CHECK_OK, CHECK_WARN, TmsSettings

NOW = dt.datetime(2026, 11, 27, 12, 0, 0)
TODAY = NOW.date()


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    """No real OneDrive, a private state folder."""
    for var in ("OneDriveConsumer", "OneDrive", "OneDriveCommercial"):
        monkeypatch.delenv(var, raising=False)
    home = tmp_path / "tms_home"
    home.mkdir()
    monkeypatch.setenv("SNBR_TMS_SEND_HOME", str(home))
    return home


@pytest.fixture
def od(tmp_path, monkeypatch):
    """A fake OneDrive root with outbox, receipts and a separate archive folder."""
    root = tmp_path / "OneDrive"
    root.mkdir()
    monkeypatch.setenv("OneDriveConsumer", str(root))
    outbox = root / OUTBOX_FOLDER_NAME
    receipts = root / RECEIPTS_FOLDER_NAME
    archive = tmp_path / "archive"
    for d in (outbox, receipts, archive):
        d.mkdir()
    return root, archive, outbox, receipts


def _configured(archive, outbox, receipts, start=TODAY, **kw) -> TmsSettings:
    return TmsSettings(archive_dir=archive, outbox_dir=outbox, receipts_dir=receipts,
                       start_date=start, saved=True, **kw)


def _bundle(outbox: Path, name: str, age_days: float, now: dt.datetime = NOW) -> Path:
    d = outbox / name
    d.mkdir()
    manifest = d / "manifest.json"
    manifest.write_text("{}", encoding="utf-8")
    stamp = (now - dt.timedelta(days=age_days)).timestamp()
    os.utime(manifest, (stamp, stamp))
    return d


def _receipt(receipts: Path, name: str, age_days: float, now: dt.datetime = NOW) -> Path:
    p = receipts / f"{name}.json"
    p.write_text("{}", encoding="utf-8")
    stamp = (now - dt.timedelta(days=age_days)).timestamp()
    os.utime(p, (stamp, stamp))
    return p


def _levels(items):
    return {i.item: i.level for i in items}


# ============================================================================= user_settings keys


def test_user_settings_has_tms_keys_in_load_defaults():
    loaded = us.load_defaults()
    for key in (us.KEY_TMS_SEND_ENABLED, us.KEY_TMS_ARCHIVE_DIR, us.KEY_TMS_OUTBOX_DIR,
                us.KEY_TMS_RECEIPTS_DIR, us.KEY_TMS_START_DATE, us.KEY_TMS_STUDIES,
                us.KEY_TMS_FOLDERS_SAVED):
        assert key in loaded
    assert us.KEY_TMS_SEND_ENABLED == "tms_send_enabled"
    assert us.KEY_TMS_STUDIES == "tms_studies"


def test_save_flag_keeps_false_and_save_defaults_unchanged():
    us.save_flag("some_flag", False)
    assert json.loads(us._SETTINGS_FILE.read_text())["some_flag"] is False
    us.save_defaults(mem_dir="x")
    us.save_defaults(mem_dir="")          # falsy still clears, as before
    assert "mem_dir" not in json.loads(us._SETTINGS_FILE.read_text())


# ============================================================================= settings: defaults/load


def test_defaults_without_onedrive():
    d = settings.defaults()
    assert d.enabled is True
    assert d.outbox_dir is None and d.receipts_dir is None
    assert d.archive_dir == settings.default_archive_dir()
    assert d.archive_dir.name == "SNBR_CSV_Archive"
    assert d.start_date is None and d.saved is False and not d.configured
    assert d.studies == ["SNBR", "CNP"]


def test_defaults_with_onedrive_consumer_wins_over_generic(tmp_path, monkeypatch):
    monkeypatch.setenv("OneDrive", str(tmp_path / "generic"))
    assert settings.onedrive_root() == tmp_path / "generic"
    monkeypatch.setenv("OneDriveConsumer", str(tmp_path / "consumer"))
    assert settings.onedrive_root() == tmp_path / "consumer"
    d = settings.defaults()
    assert d.outbox_dir == tmp_path / "consumer" / OUTBOX_FOLDER_NAME
    assert d.receipts_dir == tmp_path / "consumer" / RECEIPTS_FOLDER_NAME


def test_load_with_nothing_saved_is_defaults():
    s = settings.load()
    assert s == settings.defaults()
    assert s.configured is False


def test_enabled_false_persists_and_true_round_trips():
    assert settings.load().enabled is True
    settings.save_enabled(False)
    assert settings.load().enabled is False
    settings.save_enabled(True)
    assert settings.load().enabled is True


def test_save_enabled_does_not_touch_other_keys():
    us.save_defaults(mem_dir="M")
    settings.save_enabled(False)
    assert us.load_defaults()[us.KEY_MEM_DIR] == "M"


def test_malformed_values_fall_back():
    us._write({
        us.KEY_TMS_SEND_ENABLED: "banana",
        us.KEY_TMS_ARCHIVE_DIR: 42,
        us.KEY_TMS_OUTBOX_DIR: ["x"],
        us.KEY_TMS_RECEIPTS_DIR: "   ",
        us.KEY_TMS_START_DATE: "not a date",
        us.KEY_TMS_STUDIES: {"a": 1},
        us.KEY_TMS_FOLDERS_SAVED: "maybe",
    })
    s = settings.load()
    d = settings.defaults()
    assert s.enabled is True
    assert s.archive_dir == d.archive_dir
    assert s.outbox_dir == d.outbox_dir and s.receipts_dir == d.receipts_dir
    assert s.start_date is None
    assert s.studies == ["SNBR", "CNP"]
    assert s.saved is False and not s.configured


def test_studies_load_normalised_and_empty_falls_back():
    us._write({us.KEY_TMS_STUDIES: [" snbr ", "", "cnp", "SNBR", 7]})
    assert settings.load().studies == ["SNBR", "CNP"]
    us._write({us.KEY_TMS_STUDIES: ["x1"]})
    assert settings.load().studies == ["X1"]
    us._write({us.KEY_TMS_STUDIES: []})
    assert settings.load().studies == ["SNBR", "CNP"]


def test_load_never_raises_on_unreadable_settings_file():
    us._SETTINGS_FILE.write_text("{ not json", encoding="utf-8")
    assert settings.load() == settings.defaults()


def test_saved_flag_without_all_paths_is_not_saved():
    us._write({us.KEY_TMS_FOLDERS_SAVED: True, us.KEY_TMS_ARCHIVE_DIR: "/a",
               us.KEY_TMS_START_DATE: "2026-11-27"})
    s = settings.load()
    assert s.saved is False and not s.configured


# ============================================================================= validate_folders


def test_validate_good_folders(od):
    root, archive, outbox, receipts = od
    items = settings.validate_folders(archive, outbox, receipts)
    assert [i.item for i in items] == ["Archive folder", "Outbox", "Receipts"]
    assert all(i.level == CHECK_OK for i in items)


def test_validate_accepts_strings(od):
    root, archive, outbox, receipts = od
    items = settings.validate_folders(str(archive), str(outbox), str(receipts))
    assert all(i.level == CHECK_OK for i in items)


def test_validate_archive_missing_and_empty_archive_is_not_a_failure(od, tmp_path):
    root, archive, outbox, receipts = od
    items = settings.validate_folders(tmp_path / "nope", outbox, receipts)
    assert items[0].level == CHECK_FAIL
    assert settings.validate_folders(archive, outbox, receipts)[0].level == CHECK_OK  # no CSV needed


def test_validate_outbox_and_receipts_missing(od, tmp_path):
    root, archive, outbox, receipts = od
    items = settings.validate_folders(archive, tmp_path / "x", tmp_path / "y")
    assert _levels(items) == {"Archive folder": CHECK_OK, "Outbox": CHECK_FAIL, "Receipts": CHECK_FAIL}


def test_validate_unset_folders_fail():
    items = settings.validate_folders(None, "", None)
    assert [i.level for i in items] == [CHECK_FAIL] * 3


def test_validate_not_writable(od, monkeypatch):
    root, archive, outbox, receipts = od
    monkeypatch.setattr(settings, "is_writable", lambda folder: Path(folder) != archive)
    assert settings.validate_folders(archive, outbox, receipts)[0].level == CHECK_FAIL
    monkeypatch.setattr(settings, "is_writable", lambda folder: Path(folder) != outbox)
    assert _levels(settings.validate_folders(archive, outbox, receipts))["Outbox"] == CHECK_FAIL


def test_is_writable_real(tmp_path):
    assert settings.is_writable(tmp_path) is True
    assert list(tmp_path.glob(".snbr_write_test_*")) == []    # probe removed
    assert settings.is_writable(tmp_path / "missing") is False


def test_validate_outbox_outside_onedrive_is_only_a_warning(od, tmp_path):
    root, archive, outbox, receipts = od
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    items = settings.validate_folders(archive, elsewhere, receipts)
    assert _levels(items)["Outbox"] == CHECK_WARN
    assert not any(i.level == CHECK_FAIL for i in items)


def test_validate_outbox_without_any_onedrive_warns(tmp_path):
    for n in ("a", "o", "r"):
        (tmp_path / n).mkdir()
    items = settings.validate_folders(tmp_path / "a", tmp_path / "o", tmp_path / "r")
    assert _levels(items)["Outbox"] == CHECK_WARN


def test_outbox_equal_receipts_refused(od):
    root, archive, outbox, receipts = od
    items = settings.validate_folders(archive, outbox, outbox)
    bad = [i for i in items if i.level == CHECK_FAIL]
    assert len(bad) == 1 and bad[0].item == "Folders"
    assert "Outbox" in bad[0].message and "Receipts" in bad[0].message


def test_archive_equal_outbox_refused(od):
    root, archive, outbox, receipts = od
    items = settings.validate_folders(outbox, outbox, receipts)
    assert any(i.item == "Folders" and i.level == CHECK_FAIL for i in items)


def test_same_folder_detected_through_dotdot_and_trailing_separator(od):
    root, archive, outbox, receipts = od
    sneaky = str(outbox) + os.sep + ".." + os.sep + outbox.name
    items = settings.validate_folders(archive, outbox, sneaky)
    assert any(i.item == "Folders" and i.level == CHECK_FAIL for i in items)


def test_inside_onedrive_does_not_match_a_sibling_with_same_prefix(od, tmp_path):
    root, *_ = od
    sibling = tmp_path / "OneDrive_old" / "x"
    sibling.mkdir(parents=True)
    assert settings.inside_onedrive(root / "a" / "b") is True
    assert settings.inside_onedrive(root) is True
    assert settings.inside_onedrive(sibling) is False


# ============================================================================= save_folders / start date


def test_first_save_sets_start_date_to_today_and_configures(od):
    root, archive, outbox, receipts = od
    items = settings.save_folders(archive, outbox, receipts, today=TODAY)
    assert not any(i.level == CHECK_FAIL for i in items)
    s = settings.load()
    assert s.start_date == TODAY            # on/after: today's visits are included
    assert s.saved and s.configured
    assert (s.archive_dir, s.outbox_dir, s.receipts_dir) == (archive, outbox, receipts)


def test_first_save_default_today_is_the_real_today(od):
    root, archive, outbox, receipts = od
    settings.save_folders(archive, outbox, receipts)
    assert settings.load().start_date == dt.date.today()


def test_later_save_keeps_start_date(od, tmp_path):
    root, archive, outbox, receipts = od
    settings.save_folders(archive, outbox, receipts, today=TODAY)
    other = tmp_path / "archive2"
    other.mkdir()
    settings.save_folders(other, outbox, receipts, today=TODAY + dt.timedelta(days=30))
    s = settings.load()
    assert s.archive_dir == other
    assert s.start_date == TODAY


def test_explicit_start_date_overrides_on_first_and_later_saves(od):
    root, archive, outbox, receipts = od
    early = dt.date(2026, 1, 1)
    settings.save_folders(archive, outbox, receipts, start_date=early, today=TODAY)
    assert settings.load().start_date == early
    settings.save_folders(archive, outbox, receipts, today=TODAY + dt.timedelta(days=9))
    assert settings.load().start_date == early              # still kept
    settings.save_folders(archive, outbox, receipts, start_date=TODAY, today=TODAY)
    assert settings.load().start_date == TODAY


def test_failed_save_writes_nothing_and_no_start_date(od, tmp_path):
    root, archive, outbox, receipts = od
    items = settings.save_folders(archive, tmp_path / "missing", receipts, today=TODAY)
    assert any(i.level == CHECK_FAIL for i in items)
    s = settings.load()
    assert s.start_date is None and not s.saved and not s.configured
    assert not us._SETTINGS_FILE.exists() or us.KEY_TMS_START_DATE not in json.loads(
        us._SETTINGS_FILE.read_text())


def test_failed_later_save_keeps_everything(od, tmp_path):
    root, archive, outbox, receipts = od
    settings.save_folders(archive, outbox, receipts, today=TODAY)
    settings.save_folders(archive, outbox, outbox, today=TODAY + dt.timedelta(days=2))
    s = settings.load()
    assert s.receipts_dir == receipts and s.start_date == TODAY


def test_save_folders_refuses_equal_folders_even_with_create_missing(od, tmp_path):
    root, archive, outbox, receipts = od
    new = tmp_path / "new_folder"
    items = settings.save_folders(archive, new, new, create_missing=True, today=TODAY)
    assert any(i.item == "Folders" and i.level == CHECK_FAIL for i in items)
    assert not new.exists()                                  # nothing created for a refused combination
    assert not settings.load().saved


def test_missing_folders_created_only_when_confirmed(od, tmp_path):
    root, archive, outbox, receipts = od
    new_archive = tmp_path / "deep" / "archive"
    new_outbox = root / "newbox"
    new_receipts = root / "newreceipts"
    items = settings.save_folders(new_archive, new_outbox, new_receipts, today=TODAY)
    assert any(i.level == CHECK_FAIL for i in items)
    assert not new_archive.exists() and not new_outbox.exists() and not settings.load().saved

    items = settings.save_folders(new_archive, new_outbox, new_receipts, create_missing=True, today=TODAY)
    assert not any(i.level == CHECK_FAIL for i in items)
    assert new_archive.is_dir() and new_outbox.is_dir() and new_receipts.is_dir()
    s = settings.load()
    assert s.configured and s.start_date == TODAY and s.outbox_dir == new_outbox


def test_outbox_outside_onedrive_still_saves(od, tmp_path):
    root, archive, outbox, receipts = od
    elsewhere = tmp_path / "plain_outbox"
    elsewhere.mkdir()
    items = settings.save_folders(archive, elsewhere, receipts, today=TODAY)
    assert _levels(items)["Outbox"] == CHECK_WARN
    assert settings.load().outbox_dir == elsewhere


def test_start_date_never_dropped_by_enabled_toggle_or_resave(od):
    root, archive, outbox, receipts = od
    settings.save_folders(archive, outbox, receipts, today=TODAY)
    settings.save_enabled(False)
    settings.save_folders(archive, outbox, receipts, today=TODAY + dt.timedelta(days=5))
    s = settings.load()
    assert s.start_date == TODAY and s.enabled is False


def test_unconfigured_settings_cannot_send():
    s = TmsSettings(archive_dir=Path("/a"), outbox_dir=Path("/o"), receipts_dir=Path("/r"),
                    saved=True, start_date=None)
    assert s.configured is False


# ============================================================================= checks


def test_checks_order_and_all_ok(od):
    root, archive, outbox, receipts = od
    (archive / "df_20261127000000.csv").write_text("a,b\n1,2\n")
    items = checks.run_checks(_configured(archive, outbox, receipts), NOW,
                              onedrive_running_fn=lambda: True,
                              disk_free_fn=lambda p: 50 * 1024 ** 3,
                              pick_archive_fn=lambda f: type("C", (), {"path": next(f.glob("*.csv"))})())
    assert [i.item for i in items] == ["Archive folder", "Outbox", "Receipts", "OneDrive", "Delivery",
                                       "Disk space"]
    assert all(i.level == CHECK_OK and i.what_to_do == "" for i in items), items


def test_archive_missing_not_writable_no_csv(od, tmp_path, monkeypatch):
    root, archive, outbox, receipts = od
    s = _configured(tmp_path / "gone", outbox, receipts)
    item = checks.run_checks(s, NOW)[0]
    assert item.level == CHECK_FAIL and item.what_to_do == checks.WHAT_ARCHIVE
    assert CONTACT_NAME in item.what_to_do

    monkeypatch.setattr(settings, "is_writable", lambda folder: False)
    item = checks.check_archive_folder(archive)
    assert item.level == CHECK_FAIL and CONTACT_NAME in item.what_to_do
    monkeypatch.undo()

    none_found = type("C", (), {"path": None})()
    item = checks.check_archive_folder(archive, pick_archive_fn=lambda f: none_found)
    assert item.level == CHECK_WARN and checks.WHAT_ARCHIVE == item.what_to_do


def test_archive_csv_fallback_when_sender_not_available(od):
    root, archive, outbox, receipts = od
    def boom(folder):
        raise NotImplementedError
    assert checks.check_archive_folder(archive, pick_archive_fn=boom).level == CHECK_WARN
    (archive / "x.csv").write_text("a\n1\n")
    assert checks.check_archive_folder(archive, pick_archive_fn=boom).level == CHECK_OK
    def other(folder):
        raise ValueError("unreadable csv")
    assert checks.check_archive_folder(archive, pick_archive_fn=other).level == CHECK_OK


def test_outbox_fail_and_warn(od, tmp_path):
    root, archive, outbox, receipts = od
    item = checks.check_outbox_folder(root / "missing")
    assert item.level == CHECK_FAIL and item.what_to_do == "Check OneDrive is signed in"
    item = checks.check_outbox_folder(None)
    assert item.level == CHECK_FAIL and CONTACT_NAME in item.what_to_do
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    item = checks.check_outbox_folder(elsewhere)
    assert item.level == CHECK_WARN and item.what_to_do == "Folder moved: Settings → TMS Results"
    assert checks.check_outbox_folder(outbox).level == CHECK_OK


def test_outbox_not_writable(od, monkeypatch):
    root, archive, outbox, receipts = od
    monkeypatch.setattr(settings, "is_writable", lambda folder: False)
    item = checks.check_outbox_folder(outbox)
    assert item.level == CHECK_FAIL and item.what_to_do == checks.WHAT_ONEDRIVE_SIGNED_IN


def test_receipts_missing(od):
    root, archive, outbox, receipts = od
    item = checks.check_receipts_folder(root / "gone")
    assert item.level == CHECK_FAIL and item.what_to_do == "Check OneDrive is signed in"
    assert checks.check_receipts_folder(None).level == CHECK_FAIL
    assert checks.check_receipts_folder(receipts).level == CHECK_OK


def test_same_folder_item_in_run_checks(od):
    root, archive, outbox, receipts = od
    items = checks.run_checks(_configured(archive, outbox, outbox), NOW,
                              onedrive_running_fn=lambda: True, disk_free_fn=lambda p: 2 ** 40)
    assert [i.item for i in items][:4] == ["Archive folder", "Outbox", "Receipts", "Folders"]
    assert items[3].level == CHECK_FAIL


def test_onedrive_item():
    assert checks.check_onedrive(True).level == CHECK_OK
    warn = checks.check_onedrive(False)
    assert warn.level == CHECK_WARN
    assert warn.what_to_do == "Start OneDrive from the Start menu and sign in"
    unknown = checks.check_onedrive(None)
    assert unknown.level == CHECK_OK and unknown.what_to_do == ""


def test_onedrive_running_injected_platform_and_runner():
    assert checks.onedrive_running(platform="darwin") is None
    assert checks.onedrive_running(platform="linux") is None
    yes = lambda: "OneDrive.exe                  1234 Console    1     90,000 K"
    no = lambda: "INFO: No tasks are running which match the specified criteria."
    assert checks.onedrive_running(platform="win32", runner=yes) is True
    assert checks.onedrive_running(platform="win32", runner=no) is False

    def broken():
        raise OSError("tasklist missing")
    assert checks.onedrive_running(platform="win32", runner=broken) is None


def test_run_checks_uses_injected_onedrive(od):
    root, archive, outbox, receipts = od
    items = checks.run_checks(_configured(archive, outbox, receipts), NOW,
                              onedrive_running_fn=lambda: False, disk_free_fn=lambda p: 2 ** 40)
    assert _levels(items)["OneDrive"] == CHECK_WARN


def test_delivery_item(od):
    root, archive, outbox, receipts = od
    s = _configured(archive, outbox, receipts)

    def delivery():
        return [i for i in checks.run_checks(s, NOW, onedrive_running_fn=lambda: True,
                                             disk_free_fn=lambda p: 2 ** 40)
                if i.item == "Delivery"][0]

    assert delivery().level == CHECK_OK
    _bundle(outbox, "SNBR-195_20261127", 0.5)
    assert delivery().level == CHECK_OK                       # waiting, but not for long
    _bundle(outbox, "CNP-012_20261124", WAITING_WARN_DAYS + 1)
    item = delivery()
    assert item.level == CHECK_WARN
    assert item.what_to_do == f"The bridge computer may be off or Z: not mapped. Tell {CONTACT_NAME}."
    assert "2 visits" in item.message and "24 Nov" in item.message


def test_delivery_exactly_at_limit_is_not_a_warning(od):
    root, archive, outbox, receipts = od
    _bundle(outbox, "SNBR-195_20261125", WAITING_WARN_DAYS)
    items = checks.run_checks(_configured(archive, outbox, receipts), NOW,
                              onedrive_running_fn=lambda: True, disk_free_fn=lambda p: 2 ** 40)
    assert _levels(items)["Delivery"] == CHECK_OK


def test_disk_space(od, tmp_path):
    root, archive, outbox, receipts = od
    low = checks.check_disk(outbox, lambda p: MIN_FREE_BYTES - 1)
    assert low.level == CHECK_WARN and low.what_to_do == "Free up space"
    assert "MB" in low.message or "GB" in low.message
    assert checks.check_disk(outbox, lambda p: MIN_FREE_BYTES).level == CHECK_OK
    assert checks.check_disk(None).level == CHECK_OK
    assert checks.check_disk(outbox, lambda p: (_ for _ in ()).throw(OSError())).level == CHECK_OK
    # a missing outbox is measured on its nearest existing parent
    seen = []
    checks.check_disk(root / "not" / "there", lambda p: seen.append(p) or 2 ** 40)
    assert seen == [root]


def test_disk_real_free_space_runs(tmp_path):
    assert checks.check_disk(tmp_path / "later").level in (CHECK_OK, CHECK_WARN)


def test_run_checks_never_raises_for_unset_settings():
    items = checks.run_checks(settings.defaults(), NOW, onedrive_running_fn=lambda: None,
                              disk_free_fn=lambda p: 2 ** 40)
    assert [i.item for i in items][:3] == ["Archive folder", "Outbox", "Receipts"]


def test_every_what_to_do_that_needs_a_person_names_the_contact():
    assert CONTACT_NAME in checks.WHAT_ARCHIVE
    assert CONTACT_NAME in checks.WHAT_DELIVERY
    assert CONTACT_NAME in checks.WHAT_SET_OUTBOX and CONTACT_NAME in checks.WHAT_SET_RECEIPTS


# ============================================================================= status


def test_status_empty_when_folders_missing(tmp_path):
    s = _configured(tmp_path / "a", tmp_path / "nope", tmp_path / "nada")
    st = status.delivery_status(s, NOW)
    assert st.waiting == [] and st.delivered_7d == 0 and st.last_send_at is None
    assert st.last_send_visits == [] and st.failed == [] and st.oldest_waiting_days == 0.0
    assert status.attention_line(s, NOW) is None


def test_status_unset_folders_do_not_raise():
    st = status.delivery_status(TmsSettings(), NOW)
    assert st.waiting == [] and st.delivered_7d == 0


def test_waiting_rules(od):
    root, archive, outbox, receipts = od
    _bundle(outbox, "SNBR-195_20261127", 1.5)
    _bundle(outbox, "SNBR-195_20261127_v2", 0.25)
    _bundle(outbox, "CNP-012_20261120", 5)
    _receipt(receipts, "CNP-012_20261120", 1)                 # delivered -> not waiting
    (outbox / ".SNBR-300_20261127.partial").mkdir()           # build in progress
    (outbox / "random_folder").mkdir()
    (outbox / "SNBR-301_20261127").mkdir()                    # no manifest yet
    (outbox / "notes.txt").write_text("x")
    (outbox / "SNBR-302_20261127").write_text("a file, not a folder")
    st = status.delivery_status(_configured(archive, outbox, receipts), NOW)
    names = {w.bundle: w.age_days for w in st.waiting}
    assert set(names) == {"SNBR-195_20261127", "SNBR-195_20261127_v2"}
    assert names["SNBR-195_20261127"] == pytest.approx(1.5, abs=0.01)
    assert names["SNBR-195_20261127_v2"] == pytest.approx(0.25, abs=0.01)
    assert st.oldest_waiting_days == pytest.approx(1.5, abs=0.01)


def test_receipt_for_other_version_does_not_clear_a_bundle(od):
    root, archive, outbox, receipts = od
    _bundle(outbox, "SNBR-195_20261127_v2", 1)
    _receipt(receipts, "SNBR-195_20261127", 0)
    st = status.delivery_status(_configured(archive, outbox, receipts), NOW)
    assert [w.bundle for w in st.waiting] == ["SNBR-195_20261127_v2"]


def test_delivered_7d_counts_recent_receipts_only(od):
    root, archive, outbox, receipts = od
    _receipt(receipts, "SNBR-001_20261120", 0.1)
    _receipt(receipts, "SNBR-002_20261120", 6.9)
    _receipt(receipts, "SNBR-003_20261101", 7.5)
    _receipt(receipts, "SNBR-004_20261101", 40)
    (receipts / "readme.txt").write_text("x")
    st = status.delivery_status(_configured(archive, outbox, receipts), NOW)
    assert st.delivered_7d == 2


def test_last_send_and_failed_from_state(od, _env):
    root, archive, outbox, receipts = od
    (_env / "state.json").write_text(json.dumps({
        "schema": 1,
        "visits": {
            "SNBR-195_20261127": {"hash": "h", "fail_count": MAX_ATTEMPTS},
            "CNP-012_20261120": {"hash": "h", "fail_count": MAX_ATTEMPTS - 1},
            "SNBR-007_20261101": {"hash": "h"},
            "odd": {"fail_count": MAX_ATTEMPTS + 2},
            "SNBR-009_20261101": "not a dict",
        },
        "archive": {"file": "df.csv", "participants": 30},
        "last_send": {"at": "2026-11-27T09:30:15", "visits": ["SNBR-194 (27 Nov 2026)",
                                                                "CNP-011 (26 Nov 2026)"],
                      "archive": "df_20261127093000.csv"},
    }))
    st = status.delivery_status(_configured(archive, outbox, receipts), NOW)
    assert st.last_send_at == dt.datetime(2026, 11, 27, 9, 30, 15)
    assert st.last_send_visits == ["SNBR-194 (27 Nov 2026)", "CNP-011 (26 Nov 2026)"]
    assert st.failed == ["SNBR-195 (27 Nov 2026)", "odd"]


def test_state_damaged_or_missing_is_ignored(od, _env):
    root, archive, outbox, receipts = od
    s = _configured(archive, outbox, receipts)
    assert status.delivery_status(s, NOW).last_send_at is None
    (_env / "state.json").write_text("{ nope")
    assert status.delivery_status(s, NOW).last_send_at is None
    (_env / "state.json").write_text(json.dumps({"last_send": {"at": "yesterday", "visits": "x"},
                                                  "visits": []}))
    st = status.delivery_status(s, NOW)
    assert st.last_send_at is None and st.last_send_visits == [] and st.failed == []
    (_env / "state.json").write_text("[1, 2]")
    assert status.delivery_status(s, NOW).failed == []


def test_label_for_base():
    assert status.label_for_base("SNBR-195_20261127") == "SNBR-195 (27 Nov 2026)"
    assert status.label_for_base("CNP-12_20261101_v3") == "CNP-012 (1 Nov 2026)"
    assert status.label_for_base("garbage") == "garbage"
    assert status.label_for_base("SNBR-195_20261399") == "SNBR-195_20261399"


def test_attention_not_set_up():
    line = status.attention_line(TmsSettings(), NOW)
    assert line == "TMS results: not set up, see Settings → TMS Results"
    unsaved = TmsSettings(archive_dir=Path("/a"), outbox_dir=Path("/o"), receipts_dir=Path("/r"),
                          start_date=TODAY, saved=False)
    assert status.attention_line(unsaved, NOW) == line


def test_attention_waiting_more_than_two_days(od):
    root, archive, outbox, receipts = od
    s = _configured(archive, outbox, receipts)
    assert status.attention_line(s, NOW) is None
    _bundle(outbox, "SNBR-195_20261127", 1)
    assert status.attention_line(s, NOW) is None
    _bundle(outbox, "SNBR-196_20261125", 2.0)                 # exactly the limit: still fine
    assert status.attention_line(s, NOW) is None
    _bundle(outbox, "CNP-012_20261125", 2.5)
    assert status.attention_line(s, NOW) == (
        "TMS results: 3 visits waiting for delivery since 25 Nov, see Settings → TMS Results")


def test_attention_singular_and_clears_with_receipt(od):
    root, archive, outbox, receipts = od
    s = _configured(archive, outbox, receipts)
    _bundle(outbox, "SNBR-195_20261124", 3)
    assert status.attention_line(s, NOW) == (
        "TMS results: 1 visit waiting for delivery since 24 Nov, see Settings → TMS Results")
    _receipt(receipts, "SNBR-195_20261124", 0)
    assert status.attention_line(s, NOW) is None


def test_status_is_read_only(od):
    root, archive, outbox, receipts = od
    _bundle(outbox, "SNBR-195_20261127", 3)
    before = sorted(p.name for p in root.rglob("*"))
    status.delivery_status(_configured(archive, outbox, receipts), NOW)
    status.attention_line(_configured(archive, outbox, receipts), NOW)
    assert sorted(p.name for p in root.rglob("*")) == before


def test_status_uses_real_clock_by_default(od):
    root, archive, outbox, receipts = od
    d = outbox / "SNBR-195_20261127"
    d.mkdir()
    (d / "manifest.json").write_text("{}")
    st = status.delivery_status(_configured(archive, outbox, receipts))
    assert len(st.waiting) == 1 and st.waiting[0].age_days < 0.01


# ============================================================================= review fixes (S4, S5, S9)


def test_clear_all_defaults_keeps_the_tms_results_settings(od):
    """S5/V5: Settings -> Clear All must not lose the TMS folders or the start date."""
    root, archive, outbox, receipts = od
    settings.save_folders(archive, outbox, receipts, today=dt.date(2026, 11, 1))
    settings.save_enabled(False)
    us.save_defaults(**{us.KEY_MEM_DIR: "/data/mem", us.KEY_EXPORT_CSV: "/x.csv"})
    us.clear_all_defaults()
    raw = us.load_defaults()
    assert (raw[us.KEY_MEM_DIR], raw[us.KEY_EXPORT_CSV]) == ("", "")
    s = settings.load()
    assert s.configured and s.start_date == dt.date(2026, 11, 1) and s.enabled is False


def test_an_unparseable_settings_file_is_kept_before_a_write_replaces_it():
    """S5: a damaged saved_defaults.json reads as empty, and the next write first copies it aside."""
    path = us._SETTINGS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    damaged = '{"tms_start_date": "2026-11-01", "tms_archive_dir": "C:/arch'
    path.write_text(damaged, encoding="utf-8")
    assert us.load_defaults()[us.KEY_TMS_START_DATE] == ""
    us.save_defaults(**{us.KEY_MEM_DIR: "/data/mem"})
    copies = list(path.parent.glob(path.name + ".corrupt-*"))
    assert len(copies) == 1 and copies[0].read_text(encoding="utf-8") == damaged
    assert us.load_defaults()[us.KEY_MEM_DIR] == "/data/mem"
    us.save_defaults(**{us.KEY_MEM_DIR: "/data/mem2"})              # a good file is not copied again
    assert len(list(path.parent.glob(path.name + ".corrupt-*"))) == 1


def test_save_folders_reuses_the_start_date_the_sender_remembers(od, _env):
    """S5: the settings lost their start date but state.json has one: it is reused, not today."""
    root, archive, outbox, receipts = od
    (_env / "state.json").write_text(json.dumps({"schema": 1, "visits": {}, "start_date": "2026-11-03"}))
    settings.save_folders(archive, outbox, receipts, today=TODAY)
    assert settings.load().start_date == dt.date(2026, 11, 3)


def test_save_folders_falls_back_to_the_first_bundle_sent(od, _env):
    root, archive, outbox, receipts = od
    (_env / "state.json").write_text(json.dumps({"schema": 1, "visits": {
        "SNBR-195_20261120": {"hash": "h", "version": 1, "exported_at": "2026-11-21T09:00:00"},
        "SNBR-196_20261121": {"hash": "h", "version": 2, "exported_at": "2026-11-25T09:00:00"},
        "SNBR-197_20261122": {"hash": "", "version": 0, "fail_count": 1}}}))
    settings.save_folders(archive, outbox, receipts, today=TODAY)
    assert settings.load().start_date == dt.date(2026, 11, 21)
    settings.save_folders(archive, outbox, receipts, start_date=dt.date(2026, 10, 1))
    assert settings.load().start_date == dt.date(2026, 10, 1), "an explicit date still wins"


def test_attention_names_failed_expired_and_waiting_visits(od, _env):
    """S4 / S9: visits that gave up and visits never delivered reach the Welcome page."""
    root, archive, outbox, receipts = od
    s = _configured(archive, outbox, receipts)
    (_env / "state.json").write_text(json.dumps({"schema": 1, "visits": {
        "SNBR-195_20261120": {"hash": "h", "fail_count": MAX_ATTEMPTS},
        "SNBR-196_20261121": {"hash": "h", "version": 1, "bundle": "SNBR-196_20261121",
                              "expired_undelivered": "2026-12-22"},
        "SNBR-197_20261122": {"hash": "h", "version": 1, "bundle": "SNBR-197_20261122",
                              "expired_undelivered": "2026-12-23"}}}))
    st = status.delivery_status(s, NOW)
    assert st.failed == ["SNBR-195 (20 Nov 2026)"]
    assert st.expired == ["SNBR-196 (21 Nov 2026)", "SNBR-197 (22 Nov 2026)"]
    _bundle(outbox, "SNBR-001_20261120", WAITING_WARN_DAYS + 1)
    assert status.attention_line(s, NOW).split("\n") == [
        "TMS results: 1 visit could not be sent, see Settings → TMS Results",
        "TMS results: 2 visits were never delivered, see Settings → TMS Results",
        "TMS results: 1 visit waiting for delivery since 24 Nov, see Settings → TMS Results",
    ]


def test_status_reads_the_previous_state_copy_when_the_state_is_damaged(od, _env):
    root, archive, outbox, receipts = od
    (_env / "state.json.bak").write_text(json.dumps({"last_send": {"at": "2026-11-27T09:30:15", "visits": []}}))
    (_env / "state.json").write_text("{ damaged")
    assert status.delivery_status(_configured(archive, outbox, receipts), NOW).last_send_at == \
        dt.datetime(2026, 11, 27, 9, 30, 15)
