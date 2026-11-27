"""The app's exclusions, as the TMS result bundles use them.

Two kinds, both saved in ``core/user_settings.py`` (saved_defaults.json):

* ``excluded_measurements`` (KEY_EXCLUDED_MEASUREMENTS): per participant number, the tests a user
  excluded by hand (Exclusion page). The archive frame Export All sends is already blanked for them
  (``AppController.get_archive_dataframe``). The bundle uses this list only to say "Excluded from
  analysis." instead of "No data recorded for this visit." on the visit's own blank slides.
* ``outlier_bounds`` (KEY_OUTLIER_BOUNDS): cohort-wide ``[lower, upper]`` per measure. The archive
  keeps out-of-range values; the bundle blanks them for the OTHER participants only, before the cohort
  slide is drawn, exactly like the app's own plots (``AppController._measure_excluded_df`` with
  ``exempt_id``): the visit's own participant keeps its values.

The rules are the app's own (gui/controller.py ``_coerce_excluded_map``, ``_coerce_outlier_bounds``,
``_test_columns``, ``_measure_aggregate_series``, ``_outlier_row_mask``), which live on the GUI
controller; they are restated here, built on the same ``processing.visualizer`` constants, because
``tms_send`` never imports ``gui``. ``tests/test_tms_send_exclusions.py`` checks that the measure keys
and columns agree with the controller's source.

Pure, never raises on malformed settings. Python 3.10 compatible.
"""

from __future__ import annotations

import math
from typing import Dict, List, Optional, Set, Tuple

import numpy as np
import pandas as pd


def _configs():
    from processing.visualizer import CSP_PROFILE_COLUMNS, RMT_COLUMNS, WAVEFORM_MEASURE_CONFIGS

    return WAVEFORM_MEASURE_CONFIGS, CSP_PROFILE_COLUMNS, RMT_COLUMNS


def measure_keys() -> List[str]:
    """The excludable measures, as the app lists them (``EXCLUDABLE_TEST_KEYS``)."""
    waveform, _csp, _rmt = _configs()
    return list(waveform.keys()) + ["csp", "rmt"]


def measure_columns(measure: str) -> List[str]:
    """The columns that hold one measure's values (the app's ``_test_columns``)."""
    waveform, csp, rmt = _configs()
    if measure in waveform:
        cfg = waveform[measure]
        cols = [f"{cfg['prefix']}_{isi}" for isi in cfg.get("isis", [])]
        if cfg.get("avg_column"):
            cols.append(cfg["avg_column"])
        return cols
    if measure == "csp":
        return list(csp)
    if measure == "rmt":
        return list(rmt)
    return []


def _value_columns(measure: str) -> List[str]:
    waveform, csp, rmt = _configs()
    if measure in waveform:
        cfg = waveform[measure]
        return [f"{cfg['prefix']}_{isi}" for isi in cfg.get("isis", [])]
    if measure == "csp":
        return list(csp)
    if measure == "rmt":
        return list(rmt)
    return []


def measure_average(df: pd.DataFrame, measure: str) -> pd.Series:
    """Per-row average of *measure*, the number outlier bounds test (the app's
    ``_measure_aggregate_series``): the stored ``*_avg`` column when there is one, else the skip-NaN
    mean of the value columns; NaN for a row without data."""
    waveform, _csp, _rmt = _configs()
    if measure in waveform:
        avg = waveform[measure].get("avg_column")
        if avg and avg in df.columns:
            return pd.to_numeric(df[avg], errors="coerce")
    cols = [c for c in _value_columns(measure) if c in df.columns]
    if not cols:
        return pd.Series(np.nan, index=df.index, dtype="float64")
    return df[cols].apply(pd.to_numeric, errors="coerce").mean(axis=1, skipna=True)


def _bound(value) -> Optional[float]:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def coerce_bounds(value) -> Dict[str, Dict[str, Optional[float]]]:
    """A stored ``{measure: {"lower", "upper"}}`` mapping, cleaned like the app's
    ``_coerce_outlier_bounds`` (unknown measures and unusable numbers dropped)."""
    out: Dict[str, Dict[str, Optional[float]]] = {}
    if not isinstance(value, dict):
        return out
    valid = set(measure_keys())
    for measure, bounds in value.items():
        key = str(measure)
        if key not in valid or not isinstance(bounds, dict):
            continue
        lower, upper = _bound(bounds.get("lower")), _bound(bounds.get("upper"))
        if lower is None and upper is None:
            continue
        out[key] = {"lower": lower, "upper": upper}
    return out


def coerce_excluded(value) -> Dict[int, Set[str]]:
    """A stored ``{participant number: [measure, ...]}`` mapping, cleaned like the app's
    ``_coerce_excluded_map``."""
    out: Dict[int, Set[str]] = {}
    if not isinstance(value, dict):
        return out
    valid = set(measure_keys())
    for key, tests in value.items():
        try:
            pid = int(key)
        except (TypeError, ValueError):
            continue
        if isinstance(tests, (list, tuple, set)):
            kept = {str(t) for t in tests if str(t) in valid}
            if kept:
                out[pid] = kept
    return out


def outlier_row_mask(df: pd.DataFrame, measure: str, bounds: Dict[str, Dict[str, Optional[float]]]) -> pd.Series:
    """Rows whose *measure* average is outside its bounds (the app's ``_outlier_row_mask``)."""
    limits = bounds.get(measure) or {}
    lower, upper = limits.get("lower"), limits.get("upper")
    mask = pd.Series(False, index=df.index)
    if lower is None and upper is None:
        return mask
    avg = measure_average(df, measure)
    if lower is not None:
        mask = mask | (avg < lower)
    if upper is not None:
        mask = mask | (avg > upper)
    return mask & avg.notna()


def apply_outlier_bounds(df: pd.DataFrame, bounds, exempt: Optional[pd.Series] = None) -> pd.DataFrame:
    """A copy of *df* with each out-of-bounds measure blanked in its row, except the rows in *exempt*
    (a boolean Series on df's index: the visit's own participant). *df* is never changed; returned as
    is when nothing is out of bounds."""
    bounds = coerce_bounds(bounds)
    if df is None or not bounds:
        return df
    work = None
    for measure in bounds:
        cols = [c for c in measure_columns(measure) if c in df.columns]
        if not cols:
            continue
        rows = outlier_row_mask(df, measure, bounds)
        if exempt is not None:
            rows = rows & ~exempt.reindex(df.index, fill_value=False).astype(bool)
        if not rows.any():
            continue
        if work is None:
            work = df.copy()
        work.loc[rows, cols] = np.nan
    return work if work is not None else df


def load_saved() -> Tuple[Dict[str, Dict[str, Optional[float]]], Dict[int, Set[str]]]:
    """``(outlier_bounds, excluded_measurements)`` from the saved settings; empty when unreadable.
    The legacy whole-participant list (``excluded_participants``) means every measure, as in the app."""
    try:
        from core import user_settings as us

        raw = us.load_defaults()
    except Exception:                                    # noqa: BLE001 (never block a send on this)
        return {}, {}
    bounds = coerce_bounds(raw.get(us.KEY_OUTLIER_BOUNDS, {}))
    excluded = coerce_excluded(raw.get(us.KEY_EXCLUDED_MEASUREMENTS, {}))
    if not excluded:
        legacy = raw.get(us.KEY_EXCLUDED_PARTICIPANTS, [])
        if isinstance(legacy, (list, tuple)):
            every = set(measure_keys())
            for item in legacy:
                try:
                    excluded[int(item)] = set(every)
                except (TypeError, ValueError):
                    continue
    return bounds, excluded


def excluded_for(excluded: Dict[int, Set[str]], number: int) -> Set[str]:
    """The measures excluded by hand for participant *number* (exclusions are kept per number, as the
    app keeps them)."""
    try:
        return set(excluded.get(int(number), set()))
    except (TypeError, ValueError):
        return set()

