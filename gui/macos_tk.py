"""macOS fixes for CustomTkinter running on Tk 9.

The macOS build ships Python 3.14 with Tk 9.1, and CustomTkinter 6 still
assumes Tk 8.6 there. That causes two problems on a Mac, and this module fixes
both by patching CustomTkinter classes once, before any widget is built.

**Runaway scrolling.** On Tk 8.6 a macOS wheel event carried a small delta
(about ±1 per notch), and ``CTkScrollableFrame`` scrolled ``-delta`` units of
8 px. Tk 9 reports wheel deltas in steps of 120, like Windows, so one notch
scrolled 960 px: nearly a whole page, and every list or dropdown jumped from
end to end. Inertial scrolling kept sending events after the fingers lifted,
so pages kept racing on their own. Trackpad gestures arrive as a new
``<TouchpadScroll>`` event that CustomTkinter does not handle at all. Wheel
events now scroll at Tk 9's own native rate (``delta / 4`` px, 30 px a notch),
and trackpad events scroll by their exact pixel deltas, which is what Tk's
built-in text and list widgets do.

**Slow start.** ``CTkScrollbar._draw`` and ``CTkOptionMenu._draw`` end with
``update_idletasks()``, which makes Tk lay out and paint the whole window. On
Tk 9 under macOS each of those flushes costs up to a second while the window is
being built, and the app has around twenty scrolling areas, so it took about
25 s to open. The flush only hurried a repaint Tk does at idle anyway, so it is
dropped.

Windows and Linux, and macOS on Tk 8.6, are left untouched.
"""

from __future__ import annotations

import os
import sys
import tkinter
from pathlib import Path

import customtkinter as ctk

# Tk 9's own macOS wheel binding scrolls delta / 4 px (tk::MouseWheel ... -4.0).
WHEEL_DELTA_PER_PIXEL = 4.0

_applied = False


def needs_patch(platform: str = sys.platform, tk_version: float = tkinter.TkVersion) -> bool:
    """True on macOS with Tk 9 or later, the pairing that breaks CustomTkinter."""
    return platform == "darwin" and tk_version >= 9.0


def wheel_pixels(delta: int) -> float:
    """Pixels to scroll the view for one ``<MouseWheel>`` event under Tk 9.

    Positive *delta* means wheel up, so the view moves back (negative).
    """
    return -delta / WHEEL_DELTA_PER_PIXEL


def take_units(pending: float, increment: float) -> tuple[int, float]:
    """Split *pending* pixels into whole scroll units and the leftover pixels.

    A canvas only scrolls in whole units of its scroll increment, so small
    trackpad deltas (often 1 or 2 px) would otherwise round to nothing. The
    leftover is carried to the next event.
    """
    if increment <= 0:
        increment = 1.0
    units = int(pending / increment)  # truncates toward zero for either sign
    return units, pending - units * increment


def _scroll_canvas(frame, axis: str, pixels: float) -> None:
    """Scroll *frame*'s canvas by *pixels* along *axis* ("x" or "y")."""
    canvas = frame._parent_canvas
    view = canvas.xview if axis == "x" else canvas.yview
    if view() == (0.0, 1.0):  # everything already visible
        return
    try:
        increment = float(canvas.cget(f"{axis}scrollincrement")) or 1.0
    except (tkinter.TclError, ValueError):
        increment = 1.0
    pending = getattr(frame, "_snbr_pending_px", {"x": 0.0, "y": 0.0})
    units, pending[axis] = take_units(pending[axis] + pixels, increment)
    frame._snbr_pending_px = pending
    if units:
        view("scroll", units, "units")


def _mouse_wheel_all(self, event):
    """Replacement for ``CTkScrollableFrame._mouse_wheel_all`` on macOS + Tk 9."""
    if not self._check_if_valid_scroll(event.widget):
        return
    axis = "x" if self._shift_pressed else "y"
    _scroll_canvas(self, axis, wheel_pixels(event.delta))


def _touchpad_scroll_all(self, event):
    """Handle Tk 9's ``<TouchpadScroll>`` for a ``CTkScrollableFrame``."""
    if not self._check_if_valid_scroll(event.widget):
        return
    try:
        dx, dy = (int(v) for v in self.tk.splitlist(
            self.tk.call("::tk::PreciseScrollDeltas", event.delta)))
    except (tkinter.TclError, ValueError):
        return
    if dy:
        _scroll_canvas(self, "y", -dy)
    if dx:
        _scroll_canvas(self, "x", -dx)


def _scrollbar_wheel(self, event=None):
    """Replacement for ``CTkScrollbar._mouse_scroll_event`` on macOS + Tk 9.

    The scrollbar does not know its target's units, so a notch moves the view
    by a tenth of what is visible, through ``moveto``.
    """
    if self._command is None or event is None or not event.delta:
        return
    notches = event.delta / 120.0
    step = (self._end_value - self._start_value) * 0.1 * notches
    start = min(max(self._start_value - step, 0.0), 1.0)
    self._command("moveto", start)


def _without_flush(draw):
    """Wrap a widget ``_draw`` so it skips its trailing ``update_idletasks``."""

    def _draw(self, *args, **kwargs):
        canvas = getattr(self, "_canvas", None)
        if canvas is None:
            return draw(self, *args, **kwargs)
        canvas.update_idletasks = _noop  # instance attribute shadows the method
        try:
            return draw(self, *args, **kwargs)
        finally:
            del canvas.update_idletasks

    _draw.__wrapped__ = draw
    return _draw


def _noop(*_args, **_kwargs):
    return None


# A ttk theme that draws the background colours its styles set.
COLOUR_THEME = "clam"


def use_colour_ttk_theme(widget, platform: str = sys.platform) -> str:
    """On macOS, switch ttk off the native ``aqua`` theme. Returns the theme in use.

    The participant page's calendar (tkcalendar) is made of ttk labels and
    colours its days through ttk styles: green for days with a visit, blue for
    the header and the selected day. ``aqua`` ignores label backgrounds, so on
    a Mac none of those colours showed. ``clam`` draws them. The theme is
    global to the Tk interpreter, but the calendar is the only ttk widget in
    these apps (CustomTkinter only reads a ttk colour), so nothing else
    changes. Windows and Linux keep their theme.
    """
    from tkinter import ttk

    style = ttk.Style(widget)
    if platform == "darwin" and style.theme_use() == "aqua":
        style.theme_use(COLOUR_THEME)
    return style.theme_use()


def persistent_mpl_config_dir(
    app_name: str,
    frozen: bool | None = None,
    platform: str = sys.platform,
    home: Path | None = None,
) -> Path | None:
    """Where a packaged Mac app keeps matplotlib's font cache, or None to leave it.

    PyInstaller's matplotlib hook points ``MPLCONFIGDIR`` at a fresh temporary
    folder on every launch, so matplotlib rebuilt its font cache each time,
    which added 5-8 s to every start. The hook is there for one-file builds,
    whose fonts unpack to a new folder on each run. A macOS ``.app`` is a fixed
    folder, so it keeps the cache in the user's Caches folder instead. If the
    app moves, matplotlib finds the cached font paths missing and rebuilds once.
    Source runs and the Windows builds are left as they are.
    """
    if frozen is None:
        frozen = bool(getattr(sys, "frozen", False))
    if not frozen or platform != "darwin":
        return None
    home = home or Path.home()
    return home / "Library" / "Caches" / app_name / "matplotlib"


def use_persistent_mpl_cache(app_name: str) -> None:
    """Apply :func:`persistent_mpl_config_dir`. Call before importing matplotlib."""
    target = persistent_mpl_config_dir(app_name)
    if target is None:
        return
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError:
        return  # keep the hook's temporary folder: slower, but it works
    os.environ["MPLCONFIGDIR"] = str(target)


def apply(force: bool = False) -> bool:
    """Patch CustomTkinter for macOS + Tk 9. Safe to call more than once.

    Returns True when the patches are in place. Must run before the first
    ``CTkScrollableFrame`` is created, because each one binds its wheel
    handlers in its constructor.
    """
    global _applied
    if _applied:
        return True
    if not (force or needs_patch()):
        return False

    frame_cls = ctk.CTkScrollableFrame
    frame_cls._mouse_wheel_all = _mouse_wheel_all
    frame_cls._touchpad_scroll_all = _touchpad_scroll_all

    original_init = frame_cls.__init__

    def __init__(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        try:
            self.bind_all("<TouchpadScroll>", self._touchpad_scroll_all, add=True)
        except tkinter.TclError:  # Tk without the event
            pass

    __init__.__wrapped__ = original_init
    frame_cls.__init__ = __init__

    ctk.CTkScrollbar._mouse_scroll_event = _scrollbar_wheel
    ctk.CTkScrollbar._draw = _without_flush(ctk.CTkScrollbar._draw)
    ctk.CTkOptionMenu._draw = _without_flush(ctk.CTkOptionMenu._draw)

    _applied = True
    return True
