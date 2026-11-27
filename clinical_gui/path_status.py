"""Per-path status lines for the Settings tab, and the Save-time folder checks.

Every path setting shows whether it works right now: "Found", "Not found",
"Can't write here" (for a place the app writes to) or "Not set". The check
runs off the Tk thread so an unreachable network drive cannot freeze the
window; a stale answer (the entry changed meanwhile) is dropped.

Writability is probed by creating and deleting a small file. ``os.access``
is not trusted: on Windows it ignores folder permissions and share rules.

(The clinical app carries an identical copy, ``clinical_gui/path_status.py``,
because each app is built and shipped on its own.)
"""

from __future__ import annotations

import os
import threading
import uuid
from pathlib import Path

import customtkinter as ctk

from gui.ui_queue import UiQueue
from gui.theme import ERROR_COLOR, FONT_SMALL, SUBTITLE_COLOR, SUCCESS_COLOR

STATUS_FOUND = "Found"
STATUS_NOT_FOUND = "Not found"
STATUS_NOT_SET = "Not set"
STATUS_CANT_WRITE = "Can't write here"
STATUS_WILL_CREATE = "Not found - will be created when first needed"
STATUS_CHECKING = "Checking..."

_WARN_COLOR = "#B7791F"
_COLORS = {
    STATUS_FOUND: SUCCESS_COLOR,
    STATUS_NOT_FOUND: _WARN_COLOR,
    STATUS_WILL_CREATE: SUBTITLE_COLOR,
    STATUS_CANT_WRITE: ERROR_COLOR,
    STATUS_NOT_SET: SUBTITLE_COLOR,
    STATUS_CHECKING: SUBTITLE_COLOR,
}

DEBOUNCE_MS = 400

KIND_FILE = "file"        # an existing file the app reads
KIND_DIR = "dir"          # a folder the app reads
KIND_EXISTING_WRITE_DIR = "xwdir"  # a folder the app writes into that must already exist (never created)
KIND_WRITE_DIR = "wdir"   # a folder the app writes into (created if missing)
KIND_WRITE_FILE = "wfile"  # a file the app appends to (file and folder created if missing)


def can_write_folder(folder) -> bool:
    """True if a small file can be created and removed in *folder*."""
    probe = Path(folder) / f".snbr_write_test_{uuid.uuid4().hex}"
    try:
        fd = os.open(str(probe), os.O_WRONLY | os.O_CREAT | os.O_EXCL)
    except OSError:
        return False
    try:
        os.close(fd)
    finally:
        try:
            os.remove(probe)
        except OSError:
            pass
    return True


def nearest_existing_folder(path) -> Path | None:
    """The deepest existing ancestor of *path* (itself included) that is a folder."""
    p = Path(path)
    for candidate in (p, *p.parents):
        try:
            if candidate.exists():
                return candidate if candidate.is_dir() else None
        except OSError:
            return None
    return None


def check_path(value: str, kind: str) -> str:
    """The status string for one path setting."""
    value = (value or "").strip()
    if not value:
        return STATUS_NOT_SET
    try:
        p = Path(value)
        if kind == KIND_FILE:
            return STATUS_FOUND if p.is_file() else STATUS_NOT_FOUND
        if kind == KIND_DIR:
            return STATUS_FOUND if p.is_dir() else STATUS_NOT_FOUND
        if kind == KIND_EXISTING_WRITE_DIR:
            if not p.is_dir():
                return STATUS_NOT_FOUND
            return STATUS_FOUND if can_write_folder(p) else STATUS_CANT_WRITE
        if kind == KIND_WRITE_DIR:
            if p.is_dir():
                return STATUS_FOUND if can_write_folder(p) else STATUS_CANT_WRITE
            if p.exists():
                return STATUS_NOT_FOUND
            base = nearest_existing_folder(p)
            if base is None:
                return STATUS_NOT_FOUND
            return STATUS_WILL_CREATE if can_write_folder(base) else STATUS_CANT_WRITE
        if kind == KIND_WRITE_FILE:
            if p.is_dir():
                return STATUS_NOT_FOUND
            if p.parent.is_dir():
                if not can_write_folder(p.parent):
                    return STATUS_CANT_WRITE
                return STATUS_FOUND if p.is_file() else STATUS_WILL_CREATE
            base = nearest_existing_folder(p.parent)
            if base is None:
                return STATUS_NOT_FOUND
            return STATUS_WILL_CREATE if can_write_folder(base) else STATUS_CANT_WRITE
    except OSError:
        return STATUS_NOT_FOUND
    return STATUS_NOT_FOUND


def folder_write_problem(value: str, label: str, *, is_file: bool = False) -> str | None:
    """A plain sentence if *value* cannot be written to, else None.

    A missing folder is fine when it can be created (its nearest existing
    ancestor is writable); for a file setting the folder is the file's parent.
    """
    value = (value or "").strip()
    if not value:
        return None
    p = Path(value)
    try:
        if is_file and p.is_dir():
            return f"{label} is a folder, not a file: {value}"
        folder = p.parent if is_file else p
        if folder.exists() and not folder.is_dir():
            return f"{label} is not a folder: {folder}"
        base = folder if folder.is_dir() else nearest_existing_folder(folder)
    except OSError:
        return f"{label} cannot be reached: {value}"
    if base is None:
        return f"{label} folder not found and cannot be created: {folder}"
    if not can_write_folder(base):
        return f"Can't write to the {label.lower()} folder ({base}). Choose a folder you can save into."
    return None


class PathStatusLines:
    """The status labels under the path entries of a Settings tab."""

    def __init__(self, owner, specs: dict[str, str], variables: dict):
        self._owner = owner          # any widget (needs ``after``)
        self._ui = UiQueue(owner)    # the worker's answer comes back through this, never through after()
        self._specs = specs          # key -> KIND_*
        self._vars = variables       # key -> StringVar
        self._labels: dict[str, ctk.CTkLabel] = {}
        self._seq: dict[str, int] = {}
        self._pending: dict[str, str] = {}
        self.text: dict[str, str] = {}

    def add(self, parent, key: str, row: int, column: int = 1):
        label = ctk.CTkLabel(parent, text="", font=FONT_SMALL, anchor="w", height=14)
        label.grid(row=row, column=column, sticky="w", pady=(0, 2))
        self._labels[key] = label
        var = self._vars[key]
        var.trace_add("write", lambda *_a, k=key: self._schedule(k))
        return label

    def _schedule(self, key: str):
        old = self._pending.pop(key, None)
        if old is not None:
            try:
                self._owner.after_cancel(old)
            except Exception:
                pass
        self._pending[key] = self._owner.after(DEBOUNCE_MS, self.refresh, key)

    def refresh_all(self):
        for key in self._labels:
            self.refresh(key)

    def refresh(self, key: str):
        self._pending.pop(key, None)
        value = self._vars[key].get().strip()
        seq = self._seq[key] = self._seq.get(key, 0) + 1
        if not value:
            self._apply(key, seq, STATUS_NOT_SET)
            return
        self._apply(key, seq, STATUS_CHECKING)
        self._run(lambda: check_path(value, self._specs[key]),
                  lambda text: self._apply(key, seq, text))

    def _run(self, work, on_done):
        """Run *work* off the Tk thread, hand the result back through the UI queue."""
        def target():
            try:
                result = work()
            except Exception:
                result = STATUS_NOT_FOUND
            self._ui.post(on_done, result)    # dropped quietly when the window closed meanwhile
        threading.Thread(target=target, daemon=True).start()

    def _apply(self, key: str, seq: int, text: str):
        if seq != self._seq.get(key):
            return                      # the entry changed while this was running
        self.text[key] = text
        try:
            self._labels[key].configure(text=text, text_color=_COLORS.get(text, SUBTITLE_COLOR))
        except Exception:               # label destroyed
            pass
