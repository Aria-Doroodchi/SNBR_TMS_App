"""The baseline-to-peak CMAP line on the report's cover.

The value comes from the ``CMAP(baseline/peak)(mV) = n`` line of the .MEM
(``parser.mem_parser.CMAP_BP_COLUMN``). Synthetic rows only.
"""

from __future__ import annotations

import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from parser.mem_parser import CMAP_BP_COLUMN
from reports.report_builder import (
    CMAP_REPORT_LABEL,
    _cmap_text,
    _raw_visit_rows,
    build_header_only_figure,
)


def _rows(*entries) -> pd.DataFrame:
    return pd.DataFrame([
        {"Study": "SNBR", "ID": 7, "Date": date, "Muscle": muscle, "Recorded_side": side,
         "Stimulated_cortex": "L", "Subject_type": "Patient", "Age": 60, "Sex": "F",
         CMAP_BP_COLUMN: value}
        for date, muscle, side, value in entries
    ])


def test_one_recording_reads_as_its_value():
    assert _cmap_text(_rows(("18/08/2026", "FDI", "R", 8.2))) == "8.2 mV"


def test_several_recordings_are_named_by_target():
    rows = _rows(("18/08/2026", "FDI", "R", 8.2), ("18/08/2026", "FDI", "L", 7.95))
    assert _cmap_text(rows) == "Right FDI 8.2 mV, Left FDI 7.95 mV"


def test_no_value_reads_not_recorded():
    assert _cmap_text(_rows(("18/08/2026", "FDI", "R", None))) == "Not recorded"
    assert _cmap_text(pd.DataFrame({"ID": [7]})) == "Not recorded"
    assert _cmap_text(None) == "Not recorded"


def test_the_scripted_report_reads_the_visit_from_the_raw_frame():
    rows = _rows(("18/08/2026", "FDI", "R", 8.2), ("10/01/2025", "FDI", "R", 9.9))
    assert _cmap_text(_raw_visit_rows(rows, 7, "18/08/2026")) == "8.2 mV"


def test_the_cover_carries_the_cmap_line():
    fig = build_header_only_figure(_rows(("18/08/2026", "FDI", "R", 8.2)), "SNBR-007")
    try:
        texts = [t.get_text() for t in fig.axes[0].texts]
        assert f"{CMAP_REPORT_LABEL}:" in texts
        assert "8.2 mV" in texts
    finally:
        plt.close(fig)
