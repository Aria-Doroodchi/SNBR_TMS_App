"""Settings > Folders: every folder the app remembers, in one place.

The same saved defaults the workflow pages write ("Save as default" on Import Settings, Export, REDCap,
Backup & Sync, and Settings > New-visit reports), grouped by workflow step. Each shows its current value,
**Browse…**, a status line ("Found", "Not found", "Can't write here" for a folder the app writes into,
"Not set"), **Save** and **Clear**, and, for the import folders, the "Include subfolders" toggle.

Same keys as the pages, so a change here shows on the page and the other way round (the controller keeps
its session copy in step, see ``AppController.folder_save``). The pages keep their own Browse and "Save as
default".

The status lines and the check that **Save** runs touch the disk, which can be slow on a network drive, so
they run on a worker thread and come back with ``after`` (through ``_post``, quiet when the window is gone).
Talks to the backend only through the controller.
"""

from __future__ import annotations

import threading
import tkinter
from pathlib import Path
from tkinter import filedialog

import customtkinter as ctk

from core import folder_settings
from gui.ui_queue import UiQueue
from gui.theme import (
    ACCENT_COLOR, ACCENT_HOVER, BUTTON_HEIGHT, CORNER_RADIUS, DISABLED_FG, ENTRY_HEIGHT,
    ERROR_COLOR, FONT_BODY, FONT_BUTTON, FONT_HEADING, FONT_SMALL, SUBTITLE_COLOR, SUCCESS_COLOR,
    PAD_Y,
)

# ── Strings ──────────────────────────────────────────────────────────────────────────────────────

TAB_INTRO = (
    "Every folder this app remembers. They are the same defaults the workflow pages save with "
    "'Save as default', so a change here shows on those pages and the other way round."
)
BTN_BROWSE = "Browse…"
BTN_SAVE = "Save"
BTN_CLEAR = "Clear"
BTN_ADD_FOLDER = "+ Add folder"
BTN_ADD_PAIR = "+ Add pair"
BTN_REMOVE = "X"
LABEL_SUBFOLDERS = "Include subfolders"
SUBFOLDERS_WARNING = "Scanning subfolders may take longer on large folder trees."
ARROW = "→"

MSG_CHECKING = "Checking…"
MSG_SAVED = "Saved."
MSG_CLEARED = "Cleared."
MSG_NOT_SAVED = "Nothing was saved. {problems}"
MSG_NO_CHANGES = "Nothing to save: no changes."
MSG_SAVE_FAILED = "Could not save: {error}"
MSG_CLEAR_FAILED = "Could not clear: {error}"
NOT_SAVED_YET = "not saved yet"
PAIR_SOURCE_HINT = "Source folder"
PAIR_DESTINATION_HINT = "Destination folder"

_LEVEL_COLORS = {
    "ok": SUCCESS_COLOR,
    "warn": "#F39C12",
    "fail": ERROR_COLOR,
    "none": DISABLED_FG,
}
# Folders the app falls back to something for when nothing is saved (the archive CSV: the newest one in the
# default archive folder), so "Not set" alone would be wrong.
_FALLBACK_SLUGS = ("csv",)
_NOTE_COLOR = "#B7791F"
_WRAP = 820


class _Row:
    """One entry line of a field: a folder (one box) or a backup pair (two)."""

    def __init__(self, frame, variables, status_label):
        self.frame = frame
        self.vars = variables
        self.status = status_label
        self.entries: list = []

    def item(self):
        values = [v.get().strip() for v in self.vars]
        return values[0] if len(values) == 1 else tuple(values)

    def is_empty(self) -> bool:
        return not any(v.get().strip() for v in self.vars)


class _FieldView:
    """The widgets of one saved folder (or list of folders, or list of backup pairs)."""

    def __init__(self, tab: "FoldersTab", parent, field, grid_row: int):
        self.tab = tab
        self.field = field
        self.rows: list[_Row] = []
        self.saved_value = [] if field.kind in ("dirs", "pairs") else ""
        self.saved_recursive = False
        self.generation = 0
        self.busy = False
        self.recursive_var = ctk.BooleanVar(value=False)

        frame = ctk.CTkFrame(parent, fg_color="transparent")
        frame.grid(row=grid_row, column=0, sticky="ew", padx=(12, 0), pady=(0, PAD_Y))
        frame.grid_columnconfigure(0, weight=1)
        self.frame = frame

        ctk.CTkLabel(frame, text=field.label, font=FONT_BODY, anchor="w").grid(
            row=0, column=0, sticky="w")
        ctk.CTkLabel(
            frame, text=field.hint, font=FONT_SMALL, text_color=SUBTITLE_COLOR, anchor="w",
            justify="left", wraplength=_WRAP,
        ).grid(row=1, column=0, sticky="w")

        self.rows_host = ctk.CTkFrame(frame, fg_color="transparent")
        self.rows_host.grid(row=2, column=0, sticky="ew", pady=(4, 0))
        self.rows_host.grid_columnconfigure(0, weight=1)

        controls = ctk.CTkFrame(frame, fg_color="transparent")
        controls.grid(row=3, column=0, sticky="ew", pady=(2, 0))
        column = 0
        if field.kind in ("dirs", "pairs"):
            self.add_btn = ctk.CTkButton(
                controls, text=BTN_ADD_PAIR if field.kind == "pairs" else BTN_ADD_FOLDER, width=120,
                height=ENTRY_HEIGHT - 6, font=FONT_SMALL, fg_color="transparent", border_width=1,
                command=self.add_row,
            )
            self.add_btn.grid(row=0, column=column, padx=(0, 12))
            column += 1
        if field.recursive_key:
            self.recursive_check = ctk.CTkCheckBox(
                controls, text=LABEL_SUBFOLDERS, variable=self.recursive_var, font=FONT_SMALL,
                command=self._update_subfolder_warning,
            )
            self.recursive_check.grid(row=0, column=column, padx=(0, 12))
            column += 1
        self.save_btn = ctk.CTkButton(
            controls, text=BTN_SAVE, width=90, height=ENTRY_HEIGHT - 6, font=FONT_BUTTON,
            corner_radius=CORNER_RADIUS, fg_color=ACCENT_COLOR, hover_color=ACCENT_HOVER,
            command=lambda: tab.on_save(self),
        )
        self.save_btn.grid(row=0, column=column, padx=(0, 6))
        self.clear_btn = ctk.CTkButton(
            controls, text=BTN_CLEAR, width=90, height=ENTRY_HEIGHT - 6, font=FONT_SMALL,
            fg_color="transparent", border_width=1, command=lambda: tab.on_clear(self),
        )
        self.clear_btn.grid(row=0, column=column + 1)

        self.warning = ctk.CTkLabel(
            frame, text=SUBFOLDERS_WARNING, font=FONT_SMALL, text_color="#F39C12", anchor="w",
        )
        self.warning.grid(row=4, column=0, sticky="w")
        self.warning.grid_remove()
        self.note = ctk.CTkLabel(
            frame, text=field.note, font=FONT_SMALL, text_color=_NOTE_COLOR, anchor="w",
            justify="left", wraplength=_WRAP,
        )
        self.note.grid(row=5, column=0, sticky="w")
        if not field.note:
            self.note.grid_remove()
        self.message = ctk.CTkLabel(
            frame, text="", font=FONT_SMALL, anchor="w", justify="left", wraplength=_WRAP)
        self.message.grid(row=6, column=0, sticky="w")

    # ── rows ───────────────────────────────────────────────

    def add_row(self, values=None):
        pair = self.field.kind == "pairs"
        values = list(values or ([""] * (2 if pair else 1)))
        index = len(self.rows)
        frame = ctk.CTkFrame(self.rows_host, fg_color="transparent")
        frame.grid(row=index, column=0, sticky="ew", pady=(0, 4))
        variables = [ctk.StringVar(value=v) for v in values]
        entries = []
        if pair:
            frame.grid_columnconfigure((0, 3), weight=1)
            layout = ((0, 1), (3, 4))
            ctk.CTkLabel(frame, text=ARROW, font=FONT_BODY).grid(row=0, column=2, padx=6)
            remove_column = 5
            hints = (PAIR_SOURCE_HINT, PAIR_DESTINATION_HINT)
        else:
            frame.grid_columnconfigure(0, weight=1)
            layout = ((0, 1),)
            remove_column = 2
            hints = ("",)
        row = _Row(frame, variables, None)
        for var, (entry_column, browse_column), hint in zip(variables, layout, hints):
            entry = ctk.CTkEntry(
                frame, textvariable=var, height=ENTRY_HEIGHT, corner_radius=CORNER_RADIUS,
                font=FONT_BODY, placeholder_text=hint or None,
            )
            entry.grid(row=0, column=entry_column, sticky="ew", padx=(0, 6))
            entry.bind("<FocusOut>", lambda _e: self.tab.check(self))
            entry.bind("<Return>", lambda _e: self.tab.check(self))
            entries.append(entry)
            ctk.CTkButton(
                frame, text=BTN_BROWSE, width=96, height=ENTRY_HEIGHT - 6, font=FONT_SMALL,
                fg_color="transparent", border_width=1,
                command=lambda v=var: self.tab.browse(self, v),
            ).grid(row=0, column=browse_column, padx=(0, 6))
        if self.field.kind in ("dirs", "pairs"):
            ctk.CTkButton(
                frame, text=BTN_REMOVE, width=36, height=ENTRY_HEIGHT - 6, font=FONT_BUTTON,
                fg_color=ERROR_COLOR, hover_color="#C0392B",
                command=lambda r=row: self.remove_row(r),
            ).grid(row=0, column=remove_column)
        row.status = ctk.CTkLabel(frame, text="", font=FONT_SMALL, anchor="w", justify="left")
        row.status.grid(row=1, column=0, columnspan=remove_column + 1, sticky="w")
        row.entries = entries
        self.rows.append(row)
        return row

    def remove_row(self, row: _Row):
        if row not in self.rows:
            return
        if len(self.rows) == 1:
            for var in row.vars:
                var.set("")
            row.status.configure(text="")
        else:
            row.frame.destroy()
            self.rows.remove(row)
            for index, other in enumerate(self.rows):
                other.frame.grid(row=index, column=0, sticky="ew", pady=(0, 4))
        self.tab.check(self)

    # ── values ─────────────────────────────────────────────

    def set_values(self, value, recursive: bool):
        """Show *value* (what is saved) and make it the baseline for "not saved yet"."""
        for row in self.rows:
            row.frame.destroy()
        self.rows.clear()
        self.saved_value = value
        self.saved_recursive = bool(recursive)
        kind = self.field.kind
        if kind == "pairs":
            for pair in value:
                self.add_row([pair.get("source", ""), pair.get("destination", "")])
        elif kind == "dirs":
            for path in value:
                self.add_row([path])
        elif value:
            self.add_row([value])
        if not self.rows:
            self.add_row()
        self.recursive_var.set(bool(recursive))
        self._update_subfolder_warning()

    def value(self):
        """What the boxes hold, in the saved shape (blank rows dropped; a half-filled backup pair is kept
        so that Save can refuse it)."""
        rows = [r for r in self.rows if not r.is_empty()]
        kind = self.field.kind
        if kind == "pairs":
            return [{"source": r.vars[0].get().strip(), "destination": r.vars[1].get().strip()}
                    for r in rows]
        if kind == "dirs":
            return [r.vars[0].get().strip() for r in rows]
        return rows[0].vars[0].get().strip() if rows else ""

    def recursive(self) -> bool:
        return bool(self.recursive_var.get()) if self.field.recursive_key else False

    def dirty(self) -> bool:
        value = self.value()
        normalised = self.tab.normalised(self.field, value)
        return (
            normalised != self.saved_value
            # a half-filled backup pair normalises away, but it is an edit Save must still look at (and refuse)
            or (self.field.kind == "pairs" and len(normalised) != len(value))
            or (bool(self.field.recursive_key) and self.recursive() != self.saved_recursive)
        )

    def say(self, text: str, color=None):
        self.message.configure(text=text, text_color=color or DISABLED_FG)

    def set_busy(self, busy: bool):
        self.busy = busy
        state = "disabled" if busy else "normal"
        self.save_btn.configure(state=state)
        self.clear_btn.configure(state=state)

    def _update_subfolder_warning(self):
        if not self.field.recursive_key:
            return
        if self.recursive_var.get():
            self.warning.grid()
        else:
            self.warning.grid_remove()


class FoldersTab(ctk.CTkFrame):
    """The Folders tab of the Settings page."""

    def __init__(self, parent, controller, on_changed=None):
        super().__init__(parent, fg_color="transparent")
        self._ui = UiQueue(self)    # worker threads hand back through this, never through after()
        self._controller = controller
        self._on_changed = on_changed
        self._views: dict[str, _FieldView] = {}
        self._build_ui()

    # ── UI ─────────────────────────────────────────────────

    def _build_ui(self):
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(0, weight=1)
        self._body = ctk.CTkScrollableFrame(self, fg_color="transparent")
        self._body.grid(row=0, column=0, sticky="nsew")
        self._body.grid_columnconfigure(0, weight=1)
        row = 0
        ctk.CTkLabel(
            self._body, text=TAB_INTRO, font=FONT_SMALL, text_color=SUBTITLE_COLOR, anchor="w",
            justify="left", wraplength=_WRAP,
        ).grid(row=row, column=0, sticky="w", pady=(0, PAD_Y))
        row += 1
        for step, fields in self._controller.folder_steps():
            ctk.CTkLabel(self._body, text=step, font=FONT_HEADING, anchor="w").grid(
                row=row, column=0, sticky="w", pady=(PAD_Y, 4))
            row += 1
            for field in fields:
                self._views[field.slug] = _FieldView(self, self._body, field, row)
                row += 1

    # ── helpers ────────────────────────────────────────────

    @staticmethod
    def normalised(field, value):
        return folder_settings.normalise(field, value)

    def _post(self, callback, *args):
        """Hand a worker's result to the Tk thread (queue only, see gui.ui_queue); dropped if the window is gone."""
        self._ui.post(callback, *args)

    def _spawn(self, target, *args):
        """Run *target* off the Tk thread (tests replace this with a direct call)."""
        threading.Thread(target=target, args=args, daemon=True).start()

    def _notify(self, slug: str):
        if self._on_changed is not None:
            self._on_changed(slug)

    # ── refresh and status ─────────────────────────────────

    def refresh(self):
        """Show what is saved now (called whenever the Settings page is shown) and re-check every path."""
        values = self._controller.folder_values()
        for slug, view in self._views.items():
            value, recursive = values[slug]
            view.set_values(value, recursive)
            view.say("")
        for view in self._views.values():
            self.check(view)

    def refresh_slugs(self, slugs):
        """Show what is saved now for just these folders (another tab saved them), leaving the rest as typed."""
        values = self._controller.folder_values()
        for slug in slugs:
            view = self._views.get(slug)
            if view is None or slug not in values:
                continue
            value, recursive = values[slug]
            view.set_values(value, recursive)
            view.say("")
            self.check(view)

    def check(self, view: _FieldView):
        """Re-read the status of every row of *view* off the Tk thread."""
        view.generation += 1
        generation = view.generation
        jobs = []
        for index, row in enumerate(list(view.rows)):
            if row.is_empty():
                row.status.configure(text="")
                continue
            row.status.configure(text=MSG_CHECKING, text_color=DISABLED_FG)
            jobs.append((index, row.item()))
        if not jobs:
            self._show_empty_status(view)
            return
        self._spawn(self._check_worker, view, generation, jobs)

    def _show_empty_status(self, view: _FieldView):
        # Nothing typed: the first row says "Not set" so the field is never blank.
        first = view.rows[0] if view.rows else None
        if first is not None:
            first.status.configure(
                text=folder_settings.STATUS_NOT_SET, text_color=_LEVEL_COLORS["none"])
            if view.field.slug in _FALLBACK_SLUGS:
                # The app falls back to something when this is empty (it looks on disk): ask off the Tk thread.
                self._spawn(self._fallback_worker, view, view.generation)

    def _fallback_worker(self, view: _FieldView, generation: int):
        try:
            text = self._controller.folder_not_set_text(view.field.slug)
        except Exception:
            text = ""
        if text:
            self._post(self._apply_fallback, view, generation, text)

    def _apply_fallback(self, view: _FieldView, generation: int, text: str):
        if generation != view.generation or not view.rows or not view.rows[0].is_empty():
            return  # a newer check is on its way, or something was typed meanwhile
        suffix = f" · {NOT_SAVED_YET}" if view.dirty() else ""
        try:
            view.rows[0].status.configure(text=text + suffix, text_color=_LEVEL_COLORS["none"])
        except tkinter.TclError:
            pass

    def _check_worker(self, view: _FieldView, generation: int, jobs):
        # Only plain strings go to the worker, never a row: a Tk variable must not be freed off the Tk thread.
        results = []
        for index, item in jobs:
            try:
                status = self._controller.folder_check(view.field.slug, item)
            except Exception as exc:  # a vanished drive must show as a status, not kill the worker
                status = folder_settings.FolderStatus(
                    folder_settings.LEVEL_FAIL, f"Could not check: {exc}")
            results.append((index, status))
        self._post(self._apply_status, view, generation, results)

    def _apply_status(self, view: _FieldView, generation: int, results):
        if generation != view.generation:
            return  # a newer check is on its way
        suffix = f" · {NOT_SAVED_YET}" if view.dirty() else ""
        for index, status in results:
            if index >= len(view.rows):
                continue
            try:
                view.rows[index].status.configure(
                    text=status.text + suffix, text_color=_LEVEL_COLORS.get(status.level))
            except tkinter.TclError:
                continue

    # ── Browse ─────────────────────────────────────────────

    def browse(self, view: _FieldView, var: ctk.StringVar):
        current = var.get().strip()
        if view.field.kind == "file":
            initial = None
            if current:
                path = Path(current)
                initial = str(path.parent) if path.is_file() else (current if path.is_dir() else None)
            chosen = filedialog.askopenfilename(
                title="Select the archive CSV", initialdir=initial,
                filetypes=[("CSV files", "*.csv"), ("All files", "*.*")],
            )
        else:
            initial = current if current and Path(current).is_dir() else None
            chosen = filedialog.askdirectory(title="Select folder", initialdir=initial)
        if chosen:
            var.set(chosen)
            view.say("")
            self.check(view)

    # ── Save and Clear ─────────────────────────────────────

    def on_save(self, view: _FieldView):
        """Check the folders off the Tk thread; save only when every one can work."""
        if view.busy:
            return
        if not view.dirty():
            # Not edited: writing it would only put back what was shown, which may be older than the file
            # (another tab saved the same default since).
            view.say(MSG_NO_CHANGES)
            return
        value = view.value()
        recursive = view.recursive()
        view.set_busy(True)
        view.say(MSG_CHECKING)
        self._spawn(self._save_worker, view, value, recursive)

    def _save_worker(self, view: _FieldView, value, recursive: bool):
        try:
            found = self._controller.folder_problems(view.field.slug, value)
        except Exception as exc:
            found = [f"Could not check: {exc}"]
        self._post(self._after_check, view, value, recursive, found)

    def _after_check(self, view: _FieldView, value, recursive: bool, found: list[str]):
        view.set_busy(False)
        if found:
            view.say(MSG_NOT_SAVED.format(problems="\n".join(found)), ERROR_COLOR)
            self.check(view)
            return
        normalised = self.normalised(view.field, value)
        try:
            self._controller.folder_save(view.field.slug, normalised, recursive)
        except OSError as exc:
            view.say(MSG_SAVE_FAILED.format(error=exc), ERROR_COLOR)
            return
        view.set_values(normalised, recursive and bool(normalised))
        view.say(MSG_SAVED if normalised else MSG_CLEARED, SUCCESS_COLOR)
        self.check(view)
        self._notify(view.field.slug)

    def on_clear(self, view: _FieldView):
        try:
            self._controller.folder_clear(view.field.slug)
        except OSError as exc:
            view.say(MSG_CLEAR_FAILED.format(error=exc), ERROR_COLOR)
            return
        view.set_values([] if view.field.kind in ("dirs", "pairs") else "", False)
        view.say(MSG_CLEARED, SUCCESS_COLOR)
        self.check(view)
        self._notify(view.field.slug)
