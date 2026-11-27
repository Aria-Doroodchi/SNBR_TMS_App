"""Exclusions in TMS result bundles (safety finding S12, decided by the user):

* the app's cohort-wide outlier bounds blank the OTHER participants' out-of-range values before the
  cohort slide is drawn; the visit's own participant keeps its values (as the app's own plots do with
  ``exempt_id``), and the visit's data hash does not depend on the bounds;
* a measure the user excluded by hand for the participant (already blank in the archive frame Export
  All sends) is shown as "Excluded from analysis." instead of "No data recorded for this visit.".

Synthetic data, temporary folders, matplotlib on Agg; no ``gui`` import, no Tk.
"""

import datetime as dt
import json
import logging
import re
import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot  # noqa: E402

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
import pytest  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_tms_send_export as base  # noqa: E402

from core import user_settings as us  # noqa: E402
from tms_send import exclusions as excl  # noqa: E402
from tms_send import exporter as ex  # noqa: E402
from tms_send import sender as snd  # noqa: E402

V2H = base.V2H
ROOT = Path(__file__).resolve().parent.parent
D195 = dt.date(2026, 11, 20)


@pytest.fixture(autouse=True)
def _isolate_home(tmp_path, monkeypatch):
    monkeypatch.setenv(snd.HOME_ENV, str(tmp_path / "tms_send_home"))
    yield
    matplotlib.pyplot.close("all")
    lg = logging.getLogger(snd.LOGGER_NAME)
    for h in [h for h in lg.handlers if getattr(h, "_tms_send", False)]:
        lg.removeHandler(h)
        h.close()


@pytest.fixture
def df(tmp_path):
    return V2H.load_existing_csv(base.write_archive(tmp_path / "archive.csv", base.synthetic_rows()))


def _counts(caption):
    """'... Controls (n=13): ... | ALS (n=13): ...' -> (13, 13)."""
    c = re.search(r"Controls \(n=(\d+)\)", caption)
    a = re.search(r"ALS \(n=(\d+)\)", caption)
    return (int(c.group(1)) if c else None, int(a.group(1)) if a else None)


def _slides(df, **kw):
    slides = ex.build_slides(df, "SNBR-195", "2026-11-20", v2=V2H, **kw)
    for s in slides:
        ex._close(s.figure)
    return slides


# ----------------------------------------------------------------------------- the rules

def test_measures_and_columns_are_the_apps_own():
    """The rules restate gui/controller.py's (tms_send never imports gui): same measure list, built on
    the same processing.visualizer constants. Read from the controller's source, not imported."""
    from processing.visualizer import CSP_PROFILE_COLUMNS, RMT_COLUMNS, WAVEFORM_MEASURE_CONFIGS

    source = (ROOT / "gui" / "controller.py").read_text(encoding="utf-8")
    assert 'EXCLUDABLE_TEST_KEYS: list[str] = list(WAVEFORM_MEASURE_CONFIGS.keys()) + ["csp", "rmt"]' in source
    assert excl.measure_keys() == list(WAVEFORM_MEASURE_CONFIGS) + ["csp", "rmt"]
    cfg = WAVEFORM_MEASURE_CONFIGS["t_sici"]
    assert excl.measure_columns("t_sici") == [f"T_SICI_{i}" for i in cfg["isis"]] + ["T_SICI_avg"]
    assert excl.measure_columns("csp") == list(CSP_PROFILE_COLUMNS)
    assert excl.measure_columns("rmt") == list(RMT_COLUMNS)
    for name in ("_outlier_row_mask", "_measure_aggregate_series", "exempt_id"):
        assert name in source


def test_coercion_matches_the_apps():
    assert excl.coerce_bounds({"t_sici": {"lower": "100", "upper": None}, "nope": {"lower": 1},
                               "rmt": {"lower": "x", "upper": float("inf")}, "csp": "bad"}) == \
        {"t_sici": {"lower": 100.0, "upper": None}}
    assert excl.coerce_excluded({"195": ["t_sici", "bogus"], "x": ["rmt"], "7": []}) == {195: {"t_sici"}}


def test_load_saved_reads_the_settings_and_the_legacy_list():
    us.save_defaults(**{us.KEY_OUTLIER_BOUNDS: {"t_sici": {"lower": 110, "upper": None}},
                        us.KEY_EXCLUDED_MEASUREMENTS: {"195": ["t_sici"]}})
    bounds, excluded = excl.load_saved()
    assert bounds == {"t_sici": {"lower": 110.0, "upper": None}}
    assert excl.excluded_for(excluded, 195) == {"t_sici"}
    us.save_defaults(**{us.KEY_EXCLUDED_MEASUREMENTS: "", us.KEY_EXCLUDED_PARTICIPANTS: [12]})
    assert excl.excluded_for(excl.load_saved()[1], 12) == set(excl.measure_keys())


def test_apply_outlier_bounds_blanks_others_only_and_never_changes_its_input(df):
    before = df.copy()
    own = (pd.to_numeric(df["ID"]) == 195) & (df["Study"] == "SNBR")
    out = excl.apply_outlier_bounds(df, {"t_sici": {"lower": 110, "upper": None}}, exempt=own)
    pd.testing.assert_frame_equal(df, before)
    avg = pd.to_numeric(df["T_SICI_avg"], errors="coerce")
    hit = (avg < 110) & ~own
    assert hit.any() and (avg[own] < 110).any(), "guard: the bounds really cut others and the participant"
    assert out.loc[hit, "T_SICI_avg"].isna().all()
    assert out.loc[hit, "T_SICI_1.0ms"].isna().all()
    pd.testing.assert_frame_equal(out[own], df[own])
    assert excl.apply_outlier_bounds(df, {}) is df


# ----------------------------------------------------------------------------- slides

def test_bounds_shrink_the_cohort_but_keep_the_visits_own_values(df):
    plain = _slides(df)
    bounded = _slides(df, outlier_bounds={"t_sici": {"lower": 110, "upper": None}})
    assert bounded[2].has_data, "the participant's own T-SICI profile is kept (avg 109 < 110)"
    assert bounded[3].has_data
    patient = re.compile(r"Patient: ([\d.]+)")
    assert patient.search(bounded[3].caption).group(1) == patient.search(plain[3].caption).group(1), \
        "the participant's own point is unchanged"
    plain_controls, plain_als = _counts(plain[3].caption)
    controls, als = _counts(bounded[3].caption)
    assert controls == plain_controls, "controls are all above 110"
    assert als < plain_als, "ALS rows under 110 left the cohort"


def test_bounds_do_not_change_the_visit_hash(tmp_path, df):
    outbox, receipts, archive = tmp_path / "out", tmp_path / "rec", tmp_path / "arc"
    for d in (outbox, receipts, archive):
        d.mkdir()
    settings = snd.TmsSettings(archive_dir=archive, outbox_dir=outbox, receipts_dir=receipts,
                               start_date=D195, studies=["SNBR"], saved=True)
    csv = base.write_archive(tmp_path / "a.csv", base.synthetic_rows())
    us.save_defaults(**{us.KEY_OUTLIER_BOUNDS: {"t_sici": {"lower": 110, "upper": None}}})
    first = snd.send(snd.plan_send(csv, settings), settings)
    assert len(first.sent) == 3
    state = json.loads((snd.home_dir() / snd.STATE_NAME).read_text())
    assert state["visits"]["SNBR-195_20261120"]["hash"] == ex.visit_data_hash(df, "SNBR", 195, D195)
    us.save_defaults(**{us.KEY_OUTLIER_BOUNDS: {"t_sici": {"lower": None, "upper": 112}}})
    assert snd.plan_send(csv, settings).visits == [], "a bounds change alone re-sends nothing"


def _blank_own_tsici(df):
    out = df.copy()
    own = (pd.to_numeric(out["ID"]) == 195) & (out["Study"] == "SNBR")
    out.loc[own, excl.measure_columns("t_sici")] = np.nan          # as the archive frame Export All sends
    return out


def test_an_excluded_measure_says_excluded_not_no_data(df):
    blank = _blank_own_tsici(df)
    excluded = _slides(blank, excluded_measures={"t_sici"})
    for s in excluded[2:]:
        assert (s.has_data, s.caption) == (False, "Excluded from analysis."), s.key
        assert ex.EXCLUDED_MESSAGE in s.texts
    plain = _slides(blank)
    assert [s.caption for s in plain[2:]] == [ex.NO_DATA_MESSAGE] * 2
    assert excluded[0].has_data, "CMAP is not an excludable measure"


def test_the_sender_passes_the_saved_exclusions(tmp_path, df):
    outbox, receipts, archive = tmp_path / "out", tmp_path / "rec", tmp_path / "arc"
    for d in (outbox, receipts, archive):
        d.mkdir()
    settings = snd.TmsSettings(archive_dir=archive, outbox_dir=outbox, receipts_dir=receipts,
                               start_date=D195, studies=["SNBR"], saved=True)
    us.save_defaults(**{us.KEY_EXCLUDED_MEASUREMENTS: {"195": ["t_sici"]}})
    blank = _blank_own_tsici(df)
    csv = tmp_path / "blank.csv"
    blank.to_csv(csv, index=False)
    result = snd.send(snd.plan_send(csv, settings), settings)
    assert "SNBR-195_20261120" in [s.bundle for s in result.sent]
    m = json.loads((outbox / "SNBR-195_20261120" / "manifest.json").read_text())
    assert [s["caption"] for s in m["slides"][2:]] == ["Excluded from analysis."] * 2
    m196 = json.loads((outbox / "SNBR-196_20261121" / "manifest.json").read_text())
    assert m196["slides"][2]["has_data"], "another participant's T-SICI is untouched"
