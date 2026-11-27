"""Handles on the app's own analysis modules, in the shape the exporter expects.

The outreach repo's standalone exporter (``tms_export/_v2.py``) put this app's folder on ``sys.path`` and
imported it from outside. Inside SNBR_TMS_App the modules are simply here, so this is a tiny shim: the
same ``V2`` attributes, built from static imports (so PyInstaller's analysis follows them), and
``load_v2()`` returning one cached instance. No path tricks.

Python 3.10 compatible.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
from pathlib import Path
from typing import Optional

_loaded: "Optional[V2]" = None
_lock = threading.Lock()
_commit: Optional[str] = None

#: A file holding the commit the exe was built from (first non-comment line), bundled by the build.
COMMIT_FILE = "BUILD_COMMIT.txt"
_HEX = re.compile(r"^[0-9a-f]{7,40}$")


class V2Unavailable(ImportError):
    """The analysis backend (or one of its dependencies) cannot be imported."""


class V2:
    """Handles on the app functions the exporter uses (same names as the outreach exporter's)."""

    def __init__(self, path: Optional[Path] = None):
        self.path = path              # always None in-process (kept for the exporter's interface)
        # Static imports (not importlib strings) so PyInstaller's analysis follows them.
        import parser.mem_parser as mp
        import processing.df_builder as dfb
        import processing.figure_style as fs
        import processing.visualizer as viz
        import reports.captions as cap
        import reports.csv_exporter as ce
        import reports.pdf_layout as pl
        import reports.pdf_renderer as pr
        import reports.report_builder as rb

        self.report_builder = rb
        self.supported_report_sections = rb.supported_report_sections
        self.build_report_figures = rb.build_report_figures
        self.build_cmap_table_figure = rb._build_cmap_table_figure
        self.build_munix_table_figure = rb._build_munix_table_figure
        self.extract_cmap_rows = rb._extract_cmap_rows_for_visit
        self.extract_munix_rows = rb._extract_munix_rows_for_visit
        self.build_message_figure = rb._build_message_figure
        self.render_figures_to_pdf = pr.render_figures_to_pdf
        self.ReportItem = pl.ReportItem
        self.plot_measure_profile = viz.plot_measure_profile
        self.normalize_mem_date = viz.normalize_mem_date
        self.format_participant_label = viz.format_participant_label
        self.load_existing_csv = dfb.load_existing_csv
        self.output_column_order = mp.output_column_order
        self.format_value = cap.format_value
        self.enlarge_axes_fonts = fs.enlarge_axes_fonts
        # The MEM's "CMAP(baseline/peak)(mV) = n" as the app prints it on its own cover.
        self.cmap_text = getattr(rb, "_cmap_text", None)
        # How the app picks "the latest CSV" in its archive folder (embedded timestamp, else mtime).
        self.csv_sort_key = getattr(ce, "_timestamp_sort_key", None)
        self.default_csv_stem = getattr(ce, "DEFAULT_OUTPUT_STEM", "SNBR_MEM_parsed")


def load_v2(v2_path: Optional[str] = None) -> V2:
    """The (cached) handles. *v2_path* is ignored (kept for the exporter's call signature).

    Raises V2Unavailable when a module or dependency is missing. The matplotlib backend is left alone
    when pyplot is already imported (the GUI's figures must not be closed by a backend switch); in a
    process that has not imported pyplot yet (tests, a worker started first) Agg is selected so nothing
    can open a window.
    """
    global _loaded
    if _loaded is not None:
        return _loaded
    with _lock:
        if _loaded is not None:
            return _loaded
        try:
            import matplotlib
            if "matplotlib.pyplot" not in sys.modules:
                matplotlib.use("Agg")
        except ImportError as exc:
            raise V2Unavailable(f"matplotlib is not installed: {exc}") from exc
        try:
            _loaded = V2()
        except ImportError as exc:
            raise V2Unavailable(f"Cannot import the analysis modules: {exc}") from exc
        return _loaded


def _commit_from_file() -> str:
    here = Path(__file__).resolve().parent
    candidates = [here / COMMIT_FILE, here.parent / COMMIT_FILE]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates[:0] = [Path(meipass) / "tms_send" / COMMIT_FILE, Path(meipass) / COMMIT_FILE]
    for path in candidates:
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#"):
                    return line
        except OSError:
            continue
    return ""


def _commit_from_git() -> str:
    """Development only: ``git rev-parse --short HEAD`` of this checkout ("" if git is unavailable)."""
    root = Path(__file__).resolve().parent.parent
    if not (root / ".git").exists():
        return ""
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=str(root), capture_output=True,
                             text=True, timeout=3, stdin=subprocess.DEVNULL, **kwargs)
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


def app_commit() -> str:
    """The commit this app was built from: a hex hash, or "" when unknown. Cached."""
    global _commit
    if _commit is None:
        text = _commit_from_file()
        if not text and not getattr(sys, "frozen", False):
            text = _commit_from_git()
        text = text.strip().lower()
        _commit = text if _HEX.match(text) else ""
    return _commit
