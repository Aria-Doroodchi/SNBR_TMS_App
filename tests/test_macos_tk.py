"""The macOS + Tk 9 fixes for CustomTkinter (``gui.macos_tk``).

Under Tk 9 a macOS wheel notch carries delta 120, and CustomTkinter scrolled
that many 8 px units, about 960 px, so pages raced end to end. Its scrollbar
and option-menu redraws also flushed the whole window, which made the app take
about 25 s to open. The pure helpers are tested everywhere. The widget tests
need a display and patch CustomTkinter in this process, so they run only where
the patch applies for real (macOS with Tk 9).
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gui import macos_tk


# --------------------------------------------------------------------------
# Pure helpers
# --------------------------------------------------------------------------

def test_only_macos_with_tk9_is_patched():
    assert macos_tk.needs_patch("darwin", 9.1)
    assert macos_tk.needs_patch("darwin", 9.0)
    assert not macos_tk.needs_patch("darwin", 8.6)
    assert not macos_tk.needs_patch("win32", 9.1)
    assert not macos_tk.needs_patch("linux", 9.1)


def test_a_wheel_notch_scrolls_thirty_pixels_not_a_page():
    assert macos_tk.wheel_pixels(-120) == 30   # wheel down: view moves forward
    assert macos_tk.wheel_pixels(120) == -30   # wheel up: view moves back


def test_small_deltas_carry_over_instead_of_vanishing():
    units, left = macos_tk.take_units(3, 8)
    assert (units, left) == (0, 3)
    units, left = macos_tk.take_units(left + 10, 8)
    assert (units, left) == (1, 5)
    units, left = macos_tk.take_units(-13, 8)
    assert (units, left) == (-1, -5)


def test_a_zero_increment_falls_back_to_one_pixel_units():
    assert macos_tk.take_units(5, 0) == (5, 0)


# --------------------------------------------------------------------------
# Real widgets (macOS + Tk 9 only)
# --------------------------------------------------------------------------

pytestmark_tk = pytest.mark.skipif(
    not macos_tk.needs_patch(), reason="the patch only applies on macOS with Tk 9",
)


@pytest.fixture(scope="module")
def root():
    import customtkinter as ctk
    macos_tk.apply()
    try:
        instance = ctk.CTk()
    except Exception as exc:  # pragma: no cover - headless
        pytest.skip(f"no display available: {exc}")
    instance.geometry("400x300")
    yield instance
    instance.destroy()


def _tall_frame(root):
    import customtkinter as ctk
    frame = ctk.CTkScrollableFrame(root, height=200)
    frame.pack(fill="both", expand=True)
    for i in range(80):
        ctk.CTkLabel(frame, text=f"row {i}").pack()
    root.update()
    return frame


@pytestmark_tk
def test_one_wheel_notch_moves_a_few_rows_not_the_whole_page(root):
    frame = _tall_frame(root)
    canvas = frame._parent_canvas
    try:
        frame._mouse_wheel_all(type("E", (), {"widget": canvas, "delta": -120})())
        root.update()
        moved = canvas.canvasy(0)
        assert 16 <= moved <= 40, moved
        assert canvas.yview()[1] < 1.0  # nowhere near the end
    finally:
        frame._parent_frame.destroy()


@pytestmark_tk
def test_trackpad_events_scroll_by_their_pixels(root):
    frame = _tall_frame(root)
    canvas = frame._parent_canvas
    try:
        assert "<TouchpadScroll>" in root.bind_all()
        delta = 65536 - 40  # dx=0, dy=-40 as Tk packs it
        frame._touchpad_scroll_all(type("E", (), {"widget": canvas, "delta": delta})())
        root.update()
        assert canvas.canvasy(0) == 40
    finally:
        frame._parent_frame.destroy()


@pytestmark_tk
def test_redraws_no_longer_flush_the_whole_window(root):
    import customtkinter as ctk
    assert hasattr(ctk.CTkScrollbar._draw, "__wrapped__")
    assert hasattr(ctk.CTkOptionMenu._draw, "__wrapped__")
    menu = ctk.CTkOptionMenu(root, values=["a", "b"])
    calls = []
    menu._canvas.update_idletasks = lambda: calls.append(1)
    try:
        # The wrapper shadows the flush for the duration of the draw only.
        menu._draw()
        assert calls == []
    finally:
        menu.destroy()


# --------------------------------------------------------------------------
# Matplotlib font cache and the three entry points
# --------------------------------------------------------------------------

def test_a_packaged_mac_app_keeps_its_font_cache_between_launches(tmp_path):
    assert macos_tk.persistent_mpl_config_dir("SNBR_TMS_App", True, "darwin", tmp_path) == (
        tmp_path / "Library" / "Caches" / "SNBR_TMS_App" / "matplotlib"
    )


def test_source_runs_and_windows_keep_matplotlibs_default(tmp_path):
    assert macos_tk.persistent_mpl_config_dir("SNBR_TMS_App", False, "darwin", tmp_path) is None
    assert macos_tk.persistent_mpl_config_dir("SNBR_TMS_App", True, "win32", tmp_path) is None


APP_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("entry, app_module", [
    ("main.py", "gui/app.py"),
    ("clinical_main.py", "clinical_gui/app.py"),
    ("dispatch_main.py", "dispatch_gui/app.py"),
])
def test_every_app_applies_the_fixes_before_it_builds(entry, app_module):
    """Each app sets the font cache before matplotlib loads, and patches
    CustomTkinter before its own widgets are imported."""
    main_src = (APP_ROOT / entry).read_text()
    assert main_src.index("use_persistent_mpl_cache(") < main_src.index(".app import")
    app_src = (APP_ROOT / app_module).read_text()
    assert "macos_tk.apply()" in app_src


# --------------------------------------------------------------------------
# ttk theme for the calendar
# --------------------------------------------------------------------------

def test_only_macos_leaves_the_aqua_theme(tk_root):
    from tkinter import ttk

    style = ttk.Style(tk_root)
    before = style.theme_use()
    assert macos_tk.use_colour_ttk_theme(tk_root, platform="win32") == before
    assert macos_tk.use_colour_ttk_theme(tk_root, platform="darwin") != "aqua"
