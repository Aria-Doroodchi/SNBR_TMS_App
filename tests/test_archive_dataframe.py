"""``AppController.get_archive_dataframe``: the frame the TMS send uses.

Same as ``get_export_dataframe`` but with only the *manual* exclusions applied. The cohort outlier bounds are
not: the clinic's slides keep the visit's own values (``tms_send`` applies the bounds to the cohort itself).
Headless: the controller imports no Tk.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import pandas as pd
import pytest

import core.user_settings as user_settings
from gui.controller import AppController
from test_outlier_bounds import _make_df, _rows_for


@pytest.fixture(autouse=True)
def temp_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(user_settings, "_SETTINGS_FILE", tmp_path / "saved_defaults.json")


def _controller() -> AppController:
    c = AppController()
    c.clear_excluded_tests()
    c.clear_outlier_bounds()
    c.set_dataframe(_make_df())
    return c


def test_no_frame_gives_none():
    c = AppController()
    assert c.get_archive_dataframe() is None


def test_outlier_bounds_do_not_blank_the_archive_frame_but_do_blank_the_export_frame():
    c = _controller()
    c.set_outlier_bound("t_sici", None, 2.0)          # id 3 (avg 5.0) is an outlier

    exported = c.get_export_dataframe()
    archive = c.get_archive_dataframe()

    assert _rows_for(exported, 3)["T_SICI_avg"].isna().all(), "the CSV export still blanks it"
    assert _rows_for(archive, 3)["T_SICI_avg"].tolist() == [5.0], "the send keeps the visit's own value"
    pd.testing.assert_frame_equal(archive.drop(columns=["T_SICI_avg"]), exported.drop(columns=["T_SICI_avg"]))


def test_manual_exclusions_still_apply_to_the_archive_frame():
    c = _controller()
    c.set_test_excluded(2, "t_sici", True)            # manual: participant 2's SICI
    c.set_outlier_bound("rmt", None, 100)             # outlier: id 3's RMT (mean 200)

    archive = c.get_archive_dataframe()

    assert _rows_for(archive, 2)["T_SICI_avg"].isna().all()
    assert _rows_for(archive, 3)[["RMT50", "RMT200", "RMT1000"]].notna().all().all()


def test_the_working_frame_is_never_changed():
    c = _controller()
    c.set_test_excluded(2, "t_sici", True)
    before = c.get_dataframe().copy()

    c.get_archive_dataframe()

    pd.testing.assert_frame_equal(c.get_dataframe(), before)
