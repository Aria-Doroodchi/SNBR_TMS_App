"""The dispatch window: a Worklist tab, a Hand-off list tab and a Settings tab.

Worklist: load, tick the reports for the batch, Prepare (stamp the identity
onto copies, packed into size-capped part folders), then record what went out
-- per report, per part, or the whole batch at once. The app sends nothing:
the operator emails the files by hand, and "Mark as sent" is their
declaration, which is what the ledger records.

All backend work goes through :class:`dispatch_gui.controller.DispatchController`
on a background thread; results come back through ``gui.ui_queue.UiQueue``.

Hand-off list: the new-visit reports the lab's app exported, read from the
lab's ``exported_by_lab.jsonl``, with what this app has marked sent. Every
"Mark as sent" also lands in ``sent_by_sri.jsonl``, which is how the lab's app
learns a visit is done.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from pathlib import Path
from tkinter import filedialog

import customtkinter as ctk

from gui import macos_tk

# Before any widget exists: each scrollable frame binds its wheel handlers in
# its constructor. No-op except on macOS with Tk 9 (see gui/macos_tk.py).
macos_tk.apply()

from dispatch_gui import path_status as ps
from dispatch_gui.controller import DispatchController
from gui.ui_queue import UiQueue
from gui.theme import (
    ACCENT_COLOR, ACCENT_HOVER, BUTTON_HEIGHT, CORNER_RADIUS, DISABLED_FG, ENTRY_HEIGHT,
    ERROR_COLOR, FONT_BODY, FONT_BUTTON, FONT_HEADING, FONT_SMALL, FONT_SUBTITLE,
    FONT_TITLE, PAD_X, PAD_Y, SECTION_PAD_Y, SUBTITLE_COLOR, SUCCESS_COLOR,
)

# Settings keys are addressed by name so this module needs no dispatch import.
_S = {
    "roster_path": ("Enrolment workbook (.xlsx)", "file"),
    "roster_sheet": ("Worksheet name", "text"),
    "col_patient_id": ("Patient ID column header", "text"),
    "col_patient_name": ("Patient Name column header", "text"),
    "col_mrn": ("MRN column header", "text"),
    "reports_dir": ("Exported reports folder", "dir"),
    "identified_dir": ("Identified reports folder (batches)", "dir"),
    "ledger_path": ("Ledger file (.jsonl, on the shared drive)", "savefile"),
    "size_cap_mb": ("Size cap per part folder (MB)", "int"),
    "handoff_lab_list_dir": ("Hand-off: read the lab's list from (folder)", "dir"),
    "handoff_sri_list_dir": ("Hand-off: write the sent list to (folder)", "dir"),
}

# Which settings are paths, and how the app uses each (see path_status).
_PATH_KINDS = {
    "roster_path": ps.KIND_FILE,
    "reports_dir": ps.KIND_DIR,
    "identified_dir": ps.KIND_WRITE_DIR,
    "ledger_path": ps.KIND_WRITE_FILE,
    "handoff_lab_list_dir": ps.KIND_DIR,
    # Written to, but NOT created when missing: handoff.visit_list.AppendOnlyList.append raises on a missing
    # folder on purpose (a typo'd path must not start a second, empty list the lab never reads), and
    # validate_settings refuses it. So the status line says "Not found", never "will be created".
    # It is also written to, so a read-only folder says "Can't write here" (and Save refuses it).
    "handoff_sri_list_dir": ps.KIND_EXISTING_WRITE_DIR,
}

_STATUS_COLOR = {
    "unsent": ACCENT_COLOR,
    "revision": "#B7791F",
    "sent": SUCCESS_COLOR,
    "closed": DISABLED_FG,
}
_STATUS_ORDER = {"unsent": 0, "revision": 0, "sent": 1, "closed": 2}
_WARN_COLOR = "#B7791F"


def _resolve_logo_dir() -> Path:
    """The dispatch app's own mark, not the analysis app's.

    ``icons/logo_dispatch/`` (the envelope) rather than ``icons/logo/`` (the
    coil), so the two executables are told apart in the taskbar. In a bundle
    ``sys._MEIPASS`` is the extracted data root, where the spec's
    ``('icons', 'icons')`` entry lands -- the whole tree, both marks.
    """
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass) / "icons" / "logo_dispatch"
    return Path(__file__).resolve().parent.parent / "icons" / "logo_dispatch"


def _open_path(path: Path) -> None:
    if sys.platform.startswith("win"):
        os.startfile(str(path))  # noqa: S606 - opening a folder the app wrote
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


class DispatchApp(ctk.CTk):
    WIDTH = 1180
    HEIGHT = 780

    def __init__(self, controller: DispatchController | None = None):
        super().__init__()
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")
        self.title("SNBR Report Dispatch")
        self.geometry(f"{self.WIDTH}x{self.HEIGHT}")
        self.minsize(900, 600)
        self._apply_window_icon()
        self._ui = UiQueue(self)    # worker threads hand back through this, never through after()

        self._controller = controller or DispatchController()
        self._busy = False
        self._saving = False    # Settings > Save is checking the folders off the Tk thread
        self._save_seq = 0
        self._row_vars: list[tuple[ctk.BooleanVar, object]] = []   # (var, WorklistItem)
        self._entry_buttons: list[tuple[object, ctk.CTkButton]] = []   # (BatchEntry, button)
        self._part_buttons: list[tuple[object, ctk.CTkButton]] = []    # (Part, button)
        self._marked: set[int] = set()   # id() of batch entries already dealt with
        self._mark_all_btn: ctk.CTkButton | None = None
        self._setting_vars: dict[str, ctk.StringVar] = {}

        self._build()
        if self._controller.missing_configuration():
            self._tabs.set("Settings")
            self._set_status(
                "Fill in the settings first: "
                + ", ".join(self._controller.missing_configuration()), warn=True,
            )

    def _apply_window_icon(self) -> None:
        """Put the dispatch mark on the window and the taskbar button.

        Windows only, and purely cosmetic -- a missing or unreadable file must
        not stop the app opening. Calling ``iconbitmap`` at all also stops
        CustomTkinter installing its own icon on a timer.
        """
        if not sys.platform.startswith("win"):
            return
        try:
            self.iconbitmap(str(_resolve_logo_dir() / "dispatch.ico"))
        except Exception:
            pass

    # -- layout ------------------------------------------------------------------

    def _build(self):
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        header = ctk.CTkFrame(self, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=PAD_X, pady=(SECTION_PAD_Y, 0))
        ctk.CTkLabel(header, text="SNBR Report Dispatch", font=FONT_TITLE, anchor="w").pack(anchor="w")
        ctk.CTkLabel(
            header,
            text="Bind patient identity to exported reports and keep track of which ones "
                 "have been sent. Reports are emailed by hand, outside this app.",
            font=FONT_SUBTITLE, text_color=SUBTITLE_COLOR, anchor="w", wraplength=1000, justify="left",
        ).pack(anchor="w")

        self._tabs = ctk.CTkTabview(self, corner_radius=CORNER_RADIUS)
        self._tabs.grid(row=1, column=0, sticky="nsew", padx=PAD_X, pady=(PAD_Y, 0))
        self._build_worklist_tab(self._tabs.add("Worklist"))
        self._build_handoff_tab(self._tabs.add("Hand-off list"))
        self._build_settings_tab(self._tabs.add("Settings"))

        footer = ctk.CTkFrame(self, fg_color="transparent")
        footer.grid(row=2, column=0, sticky="ew", padx=PAD_X, pady=(4, PAD_Y))
        self._status_var = ctk.StringVar(value="")
        self._status_label = ctk.CTkLabel(
            footer, textvariable=self._status_var, font=FONT_SMALL, anchor="w",
            wraplength=1100, justify="left",
        )
        self._status_label.pack(anchor="w", fill="x")
        # configure(text_color=None) is rejected by CTk; keep the default to restore.
        self._status_default_color = self._status_label.cget("text_color")

    # -- worklist tab ------------------------------------------------------------

    def _build_worklist_tab(self, tab):
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(1, weight=3)
        tab.grid_rowconfigure(2, weight=1)

        bar = ctk.CTkFrame(tab, fg_color="transparent")
        bar.grid(row=0, column=0, sticky="ew", pady=(0, PAD_Y))
        self._load_btn = ctk.CTkButton(
            bar, text="Load / Refresh", width=140, height=BUTTON_HEIGHT, font=FONT_BUTTON,
            fg_color=ACCENT_COLOR, hover_color=ACCENT_HOVER, command=self._on_load,
        )
        self._load_btn.pack(side="left")
        self._select_all_btn = ctk.CTkButton(
            bar, text="Tick all proposed", width=140, height=BUTTON_HEIGHT, font=FONT_SMALL,
            fg_color="transparent", border_width=1, command=lambda: self._tick_all(True),
        )
        self._select_all_btn.pack(side="left", padx=(PAD_Y, 0))
        self._clear_btn = ctk.CTkButton(
            bar, text="Untick all", width=100, height=BUTTON_HEIGHT, font=FONT_SMALL,
            fg_color="transparent", border_width=1, command=lambda: self._tick_all(False),
        )
        self._clear_btn.pack(side="left", padx=(6, 0))
        self._counts_var = ctk.StringVar(value="Nothing loaded yet.")
        ctk.CTkLabel(bar, textvariable=self._counts_var, font=FONT_SMALL, anchor="w").pack(
            side="left", padx=(PAD_X, 0),
        )
        self._prepare_btn = ctk.CTkButton(
            bar, text="Prepare batch", width=150, height=BUTTON_HEIGHT, font=FONT_BUTTON,
            fg_color=ACCENT_COLOR, hover_color=ACCENT_HOVER, command=self._on_prepare,
            state="disabled",
        )
        self._prepare_btn.pack(side="right")

        self._table = ctk.CTkScrollableFrame(tab, corner_radius=CORNER_RADIUS)
        self._table.grid(row=1, column=0, sticky="nsew")
        for col, weight in ((2, 3), (3, 2), (6, 4)):
            self._table.grid_columnconfigure(col, weight=weight)
        self._render_table_header()

        lower = ctk.CTkFrame(tab, fg_color="transparent")
        lower.grid(row=2, column=0, sticky="nsew", pady=(PAD_Y, 0))
        lower.grid_columnconfigure(0, weight=3)
        lower.grid_columnconfigure(1, weight=2)
        lower.grid_rowconfigure(1, weight=1)

        ctk.CTkLabel(lower, text="This batch", font=FONT_HEADING, anchor="w").grid(
            row=0, column=0, sticky="w",
        )
        self._parts_frame = ctk.CTkScrollableFrame(lower, corner_radius=CORNER_RADIUS)
        self._parts_frame.grid(row=1, column=0, sticky="nsew", padx=(0, PAD_Y))
        self._parts_frame.grid_columnconfigure(0, weight=1)
        self._parts_placeholder = ctk.CTkLabel(
            self._parts_frame, text="Tick the reports to send, then Prepare batch.",
            font=FONT_SMALL, text_color=DISABLED_FG, anchor="w",
        )
        self._parts_placeholder.grid(row=0, column=0, sticky="w", padx=8, pady=8)

        ctk.CTkLabel(lower, text="Issues", font=FONT_HEADING, anchor="w").grid(
            row=0, column=1, sticky="w",
        )
        self._issues = ctk.CTkTextbox(lower, corner_radius=CORNER_RADIUS, font=FONT_SMALL, wrap="word")
        self._issues.grid(row=1, column=1, sticky="nsew")
        self._issues.configure(state="disabled")

    def _render_table_header(self):
        headers = ("", "Study ID", "Patient name", "MRN", "Visit", "Status", "Note")
        for col, text in enumerate(headers):
            ctk.CTkLabel(self._table, text=text, font=FONT_HEADING, anchor="w").grid(
                row=0, column=col, sticky="w", padx=6, pady=(0, 4),
            )

    def _clear_table(self):
        for widget in self._table.winfo_children():
            widget.destroy()
        self._row_vars = []
        self._render_table_header()

    def _apply_worklist(self, worklist):
        """Render *worklist* (called on the Tk thread)."""
        self._clear_table()
        items = sorted(
            worklist.items,
            key=lambda i: (_STATUS_ORDER.get(i.status, 9), i.report.key, i.report.visit_token),
        )
        for row, item in enumerate(items, start=1):
            var = ctk.BooleanVar(value=item.proposed)
            box = ctk.CTkCheckBox(self._table, text="", variable=var, width=24)
            box.grid(row=row, column=0, sticky="w", padx=(6, 0))
            if not item.proposed:
                box.configure(state="disabled")
            self._row_vars.append((var, item))

            status_text = item.status.upper()
            if item.sent is not None:
                status_text += f" ({item.sent.at[:10]} by {item.sent.user})"
            note = item.unresolved_reason
            if item.is_revision:
                note = ("revised since a version was sent" + (f"; {note}" if note else ""))
            cells = (
                item.report.key.label(), item.display_name, item.display_mrn,
                item.report.visit_label, status_text, note or "",
            )
            for col, text in enumerate(cells, start=1):
                color = _STATUS_COLOR.get(item.status) if col == 5 else (
                    _WARN_COLOR if (col == 6 and note) else None
                )
                ctk.CTkLabel(
                    self._table, text=text, font=FONT_SMALL, anchor="w",
                    text_color=color, wraplength=360 if col == 6 else 0, justify="left",
                ).grid(row=row, column=col, sticky="w", padx=6, pady=1)

        counts = worklist.counts()
        self._counts_var.set(
            f"{counts['unsent']} unsent, {counts['revision']} revised, "
            f"{counts['sent']} sent, {counts['closed']} closed"
        )
        self._prepare_btn.configure(state="normal" if worklist.proposed() else "disabled")
        self._set_issues(self._controller.issues_lines())
        self._apply_handoff()

    def _set_issues(self, lines: list[str]):
        self._issues.configure(state="normal")
        self._issues.delete("1.0", "end")
        self._issues.insert("1.0", "\n".join(lines) if lines else "None.")
        self._issues.configure(state="disabled")

    def _tick_all(self, value: bool):
        for var, item in self._row_vars:
            if item.proposed:
                var.set(value)

    def _selected_items(self):
        return [item for var, item in self._row_vars if item.proposed and var.get()]

    # -- batch panel -------------------------------------------------------------

    def _apply_batch(self, batch):
        """Render the parts of *batch* (called on the Tk thread)."""
        for widget in self._parts_frame.winfo_children():
            widget.destroy()
        self._entry_buttons = []
        self._part_buttons = []
        self._marked = set()
        row = 0
        top = ctk.CTkFrame(self._parts_frame, fg_color="transparent")
        top.grid(row=row, column=0, sticky="ew", padx=8, pady=(6, 2))
        top.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            top, text=f"Batch folder: {batch.folder}", font=FONT_SMALL,
            anchor="w", wraplength=420, justify="left",
        ).grid(row=0, column=0, sticky="w")
        ctk.CTkButton(
            top, text="Open batch folder", width=130, height=30, font=FONT_SMALL,
            fg_color="transparent", border_width=1, command=lambda: _open_path(batch.folder),
        ).grid(row=0, column=1, padx=(6, 0))
        self._mark_all_btn = ctk.CTkButton(
            top, text="Mark all as sent", width=140, height=30, font=FONT_BUTTON,
            fg_color=ACCENT_COLOR, hover_color=ACCENT_HOVER, command=self._on_mark_all,
        )
        self._mark_all_btn.grid(row=0, column=2, padx=(6, 0))
        row += 1
        for warning in batch.warnings:
            ctk.CTkLabel(
                self._parts_frame, text=warning, font=FONT_SMALL, text_color=_WARN_COLOR,
                anchor="w", wraplength=620, justify="left",
            ).grid(row=row, column=0, sticky="w", padx=8, pady=1)
            row += 1
        for part in batch.parts:
            card = ctk.CTkFrame(self._parts_frame, corner_radius=CORNER_RADIUS)
            card.grid(row=row, column=0, sticky="ew", padx=6, pady=6)
            card.grid_columnconfigure(0, weight=1)
            row += 1
            size_mb = part.total_bytes / (1024 * 1024)
            head = ctk.CTkFrame(card, fg_color="transparent")
            head.grid(row=0, column=0, columnspan=2, sticky="ew", padx=8, pady=(6, 2))
            head.grid_columnconfigure(0, weight=1)
            ctk.CTkLabel(
                head,
                text=f"Part {part.index} of {part.parts}  -  {len(part.entries)} report(s), {size_mb:.1f} MB",
                font=FONT_BODY, anchor="w",
            ).grid(row=0, column=0, sticky="w")
            ctk.CTkButton(
                head, text="Open folder", width=110, height=30, font=FONT_SMALL,
                fg_color="transparent", border_width=1, command=lambda p=part: _open_path(p.folder),
            ).grid(row=0, column=1, padx=(6, 0))
            part_btn = ctk.CTkButton(
                head, text="Mark part as sent", width=140, height=30, font=FONT_SMALL,
                fg_color="transparent", border_width=1,
                command=lambda p=part: self._on_mark_sent(p),
            )
            part_btn.grid(row=0, column=2, padx=(6, 0))
            self._part_buttons.append((part, part_btn))
            for r, entry in enumerate(part.entries, start=1):
                note = _entry_note(entry.item)
                label_kwargs = {"text_color": _WARN_COLOR} if note else {}
                ctk.CTkLabel(
                    card, text=entry.filename + (f"\n    {note}" if note else ""),
                    font=FONT_SMALL, anchor="w", justify="left", **label_kwargs,
                ).grid(row=r, column=0, sticky="w", padx=(16, 6), pady=1)
                btn = ctk.CTkButton(
                    card, text="Mark as sent", width=110, height=26, font=FONT_SMALL,
                    fg_color=ACCENT_COLOR, hover_color=ACCENT_HOVER,
                    command=lambda e=entry: self._on_mark_entry(e),
                )
                btn.grid(row=r, column=1, sticky="e", padx=8, pady=1)
                self._entry_buttons.append((entry, btn))
            ctk.CTkFrame(card, height=6, fg_color="transparent").grid(
                row=len(part.entries) + 1, column=0, columnspan=2,
            )

    # -- hand-off list tab ----------------------------------------------------------

    _HANDOFF_HEADERS = ("Visit", "Status", "Exported by the lab", "Sent", "Report in folder")

    def _build_handoff_tab(self, tab):
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(1, weight=1)
        self._handoff_summary = ctk.CTkLabel(
            tab, text="Nothing loaded yet.", font=FONT_SMALL, anchor="w",
            wraplength=1050, justify="left",
        )
        self._handoff_summary.grid(row=0, column=0, sticky="ew", pady=(0, PAD_Y))
        self._handoff_table = ctk.CTkScrollableFrame(tab, corner_radius=CORNER_RADIUS)
        self._handoff_table.grid(row=1, column=0, sticky="nsew")
        self._handoff_table.grid_columnconfigure(4, weight=1)

    def _apply_handoff(self):
        """Render the hand-off list (called on the Tk thread)."""
        for widget in self._handoff_table.winfo_children():
            widget.destroy()
        self._handoff_summary.configure(text=self._controller.handoff_summary())
        rows = self._controller.handoff_rows()
        if not rows:
            ctk.CTkLabel(
                self._handoff_table, text="No new-visit reports from the lab yet.",
                font=FONT_SMALL, text_color=DISABLED_FG, anchor="w",
            ).grid(row=0, column=0, columnspan=5, sticky="w", padx=6, pady=6)
            return
        for col, text in enumerate(self._HANDOFF_HEADERS):
            ctk.CTkLabel(self._handoff_table, text=text, font=FONT_HEADING, anchor="w").grid(
                row=0, column=col, sticky="w", padx=6, pady=(0, 4),
            )
        for r, row in enumerate(rows, start=1):
            status_color = (
                SUCCESS_COLOR if row.sent and not row.sent.startswith("closed") else
                (ACCENT_COLOR if row.status.startswith("waiting") else DISABLED_FG)
            )
            folder_text = row.file if row.in_folder else f"{row.file} - not here yet"
            cells = (
                (row.visit, None), (row.status, status_color), (row.exported, None),
                (row.sent or "-", None),
                (folder_text, None if row.in_folder else _WARN_COLOR),
            )
            for col, (text, color) in enumerate(cells):
                kwargs = {"text_color": color} if color else {}
                ctk.CTkLabel(
                    self._handoff_table, text=text, font=FONT_SMALL, anchor="w", **kwargs,
                ).grid(row=r, column=col, sticky="w", padx=6, pady=1)

    # -- settings tab ------------------------------------------------------------

    def _build_settings_tab(self, tab):
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(0, weight=1)
        scroll = ctk.CTkScrollableFrame(tab, fg_color="transparent")
        scroll.grid(row=0, column=0, sticky="nsew")
        scroll.grid_columnconfigure(1, weight=1)

        settings = self._controller.settings
        self._path_lines = ps.PathStatusLines(self, _PATH_KINDS, self._setting_vars)
        for index, (key, (label, kind)) in enumerate(_S.items()):
            row = index * 2
            ctk.CTkLabel(scroll, text=label, font=FONT_BODY, anchor="w").grid(
                row=row, column=0, sticky="w", padx=(0, PAD_Y), pady=4,
            )
            value = settings.get(key, "")
            if isinstance(value, list):
                value = ", ".join(value)
            var = ctk.StringVar(value=str(value))
            self._setting_vars[key] = var
            entry = ctk.CTkEntry(
                scroll, textvariable=var, height=ENTRY_HEIGHT, corner_radius=CORNER_RADIUS,
                font=FONT_BODY,
            )
            entry.grid(row=row, column=1, sticky="ew", pady=4)
            if kind in ("file", "dir", "savefile"):
                ctk.CTkButton(
                    scroll, text="Browse", width=90, height=ENTRY_HEIGHT - 6, font=FONT_SMALL,
                    fg_color="transparent", border_width=1,
                    command=lambda k=key, kd=kind: self._browse(k, kd),
                ).grid(row=row, column=2, padx=(6, 0), pady=4)
            if key in _PATH_KINDS:
                self._path_lines.add(scroll, key, row + 1)

        row = len(_S) * 2
        ctk.CTkLabel(
            scroll,
            text="The identified folder is refused if it sits inside a backup/sync source of the "
                 "analysis app or inside a hand-off folder shared with the lab. The ledger and the "
                 "hand-off lists hold study IDs, visit dates and file names only - never names or "
                 "MRNs. Leave both hand-off folders blank to work without the lab's list.",
            font=FONT_SMALL, text_color=SUBTITLE_COLOR, anchor="w", wraplength=900, justify="left",
        ).grid(row=row, column=0, columnspan=3, sticky="w", pady=(PAD_Y, 4))
        row += 1
        self._save_btn = ctk.CTkButton(
            scroll, text="Save settings", width=150, height=BUTTON_HEIGHT, font=FONT_BUTTON,
            fg_color=ACCENT_COLOR, hover_color=ACCENT_HOVER, command=self._on_save_settings,
        )
        self._save_btn.grid(row=row, column=0, sticky="w", pady=(PAD_Y, 0))
        self._settings_msg = ctk.CTkLabel(
            scroll, text="", font=FONT_SMALL, anchor="w", wraplength=900, justify="left",
        )
        self._settings_msg.grid(row=row, column=1, columnspan=2, sticky="w", pady=(PAD_Y, 0))
        self._path_lines.refresh_all()

    def _browse(self, key: str, kind: str):
        var = self._setting_vars[key]
        current = var.get()
        if kind == "file":
            chosen = filedialog.askopenfilename(
                title="Enrolment workbook", filetypes=[("Excel workbook", "*.xlsx *.xlsm"), ("All files", "*.*")],
                initialdir=str(Path(current).parent) if current else None,
            )
        elif kind == "savefile":
            chosen = filedialog.asksaveasfilename(
                title="Ledger file", defaultextension=".jsonl",
                filetypes=[("JSON Lines", "*.jsonl"), ("All files", "*.*")],
                initialfile=Path(current).name if current else "dispatch_ledger.jsonl",
                initialdir=str(Path(current).parent) if current else None,
                confirmoverwrite=False,
            )
        else:
            chosen = filedialog.askdirectory(initialdir=current or None)
        if chosen:
            var.set(chosen)
            if key in _PATH_KINDS:
                self._path_lines.refresh(key)

    def _settings_values(self) -> dict:
        values = {}
        for key, var in self._setting_vars.items():
            values[key] = var.get().strip()
        return values

    def _on_save_settings(self):
        """Validate (it writes probe files, so off the Tk thread) and save; Save is off meanwhile."""
        if self._saving:
            return
        self._saving = True
        self._save_seq += 1
        seq = self._save_seq
        values = self._settings_values()
        self._save_btn.configure(state="disabled")
        self._settings_msg.configure(text="Checking...", text_color=SUBTITLE_COLOR)

        def work():
            try:
                return self._controller.save_settings(values)
            except Exception as exc:  # e.g. the settings file cannot be written: say so, free the button
                return [f"Could not save the settings: {exc}"]

        self._run_in_thread(work, lambda problems: self._after_save_settings(seq, problems))

    def _after_save_settings(self, seq: int, problems: list[str]):
        if seq != self._save_seq:
            return  # a newer save superseded this one
        self._saving = False
        self._save_btn.configure(state="disabled" if self._busy else "normal")
        if problems:
            self._settings_msg.configure(text="\n".join(problems), text_color=ERROR_COLOR)
            return
        self._settings_msg.configure(text="Saved.", text_color=SUCCESS_COLOR)
        self._path_lines.refresh_all()
        self._set_status("Settings saved.")

    # -- actions -----------------------------------------------------------------

    def _set_busy(self, busy: bool):
        self._busy = busy
        state = "disabled" if busy else "normal"
        for btn in (self._load_btn, self._select_all_btn, self._clear_btn, self._save_btn):
            btn.configure(state=state)
        if busy:
            self._prepare_btn.configure(state="disabled")
        elif self._controller.worklist is not None and self._controller.worklist.proposed():
            self._prepare_btn.configure(state="normal")

    def _set_status(self, text: str, warn: bool = False, error: bool = False):
        self._status_var.set(text)
        color = ERROR_COLOR if error else (_WARN_COLOR if warn else self._status_default_color)
        self._status_label.configure(text_color=color)

    def _run_in_thread(self, work, on_done):
        def target():
            try:
                result = work()
            except Exception as exc:   # surfaced to the status line, never lost
                # Passed as an argument, not read by a lambda later: Python
                # unbinds ``exc`` when this block ends, so a lambda raised
                # NameError inside Tk and the window stayed busy for good.
                self._ui.post(self._on_error, exc)
                return
            self._ui.post(self._deliver, on_done, result)
        threading.Thread(target=target, daemon=True).start()

    def _deliver(self, on_done, result):
        """Hand *result* to *on_done*; a failure there must still free the window."""
        try:
            on_done(result)
        except Exception as exc:
            self._on_error(exc)

    def _on_error(self, exc: Exception):
        self._set_busy(False)
        self._set_status(f"{type(exc).__name__}: {exc}", error=True)

    def _on_load(self):
        if self._busy:
            return
        missing = self._controller.missing_configuration()
        if missing:
            self._tabs.set("Settings")
            self._set_status("Fill in the settings first: " + ", ".join(missing), warn=True)
            return
        self._set_busy(True)
        self._set_status("Reading the roster and indexing reports...")
        self._run_in_thread(self._controller.load, self._on_loaded)

    def _on_loaded(self, worklist):
        self._apply_worklist(worklist)
        self._set_busy(False)
        n = len(worklist.proposed())
        self._set_status(
            f"Loaded {len(worklist.items)} report(s); {n} proposed for the next batch."
            + (f" First run: {self._controller.seeded_on_first_run} older report(s) closed."
               if self._controller.seeded_on_first_run else "")
        )

    def _on_prepare(self):
        if self._busy:
            return
        items = self._selected_items()
        if not items:
            self._set_status("Nothing ticked.", warn=True)
            return
        # Counted apart: a partly identified report still carries a name or an
        # MRN, so calling it de-identified would overstate what is missing.
        partial = sum(1 for i in items if i.partially_identified)
        unidentified = sum(1 for i in items if i.unidentified)
        caveats = []
        if partial:
            caveats.append(f"{partial} with incomplete identification")
        if unidentified:
            caveats.append(f"{unidentified} de-identified")
        self._set_busy(True)
        self._set_status(
            f"Stamping {len(items)} report(s)"
            + (", " + ", ".join(caveats) if caveats else "") + "..."
        )
        self._run_in_thread(lambda: self._controller.prepare_batch(items), self._on_prepared)

    def _on_prepared(self, batch):
        self._apply_batch(batch)
        self._set_busy(False)
        self._set_status(
            f"Batch ready: {batch.count} report(s) in {len(batch.parts)} part folder(s). "
            f"Send them by hand, then mark what went out as sent."
            + (" Warnings above." if batch.warnings else ""),
            warn=bool(batch.warnings),
        )

    def _on_mark_entry(self, entry):
        self._mark_entries([entry], entry.filename)

    def _on_mark_sent(self, part):
        self._mark_entries(part.entries, f"Part {part.index} of {part.parts}")

    def _on_mark_all(self):
        batch = self._controller.batch
        if batch is not None:
            self._mark_entries(batch.entries, "Batch")

    def _mark_entries(self, entries, scope: str):
        """Record the not-yet-marked *entries* as sent and update the buttons.

        Entries already dealt with in this batch are skipped, so "Mark all"
        after a few single marks records only the rest. A refusal means
        someone else marked that report meanwhile; it counts as dealt with.
        """
        pending = [e for e in entries if id(e) not in self._marked]
        if not pending:
            self._set_status(f"{scope}: already recorded as sent.")
            return
        results = self._controller.mark_sent(pending)
        recorded = sum(1 for _, ok, _ in results if ok)
        refused = [(e.filename, msg) for e, ok, msg in results if not ok]
        for entry, _, _ in results:
            self._marked.add(id(entry))
        self._refresh_mark_buttons()
        self._apply_worklist(self._controller.worklist)
        unlisted = self._controller.handoff_write_errors
        if refused:
            self._set_status(
                f"{scope}: {recorded} recorded; {len(refused)} already marked by someone "
                f"else - {refused[0][0]}: {refused[0][1]}", warn=True,
            )
        elif unlisted:
            self._set_status(
                f"{scope}: {recorded} report(s) recorded as sent, but the hand-off list could "
                f"not be updated ({unlisted[-1]}). It is copied across at the next Load.",
                warn=True,
            )
        else:
            self._set_status(f"{scope}: {recorded} report(s) recorded as sent.")

    def _refresh_mark_buttons(self):
        for entry, btn in self._entry_buttons:
            if id(entry) in self._marked:
                btn.configure(text="Sent", state="disabled")
        for part, btn in self._part_buttons:
            if all(id(e) in self._marked for e in part.entries):
                btn.configure(text="Part sent", state="disabled")
        if self._mark_all_btn is not None and all(
            id(e) in self._marked for e, _ in self._entry_buttons
        ):
            self._mark_all_btn.configure(text="All sent", state="disabled")


def _entry_note(item) -> str:
    """What the operator should know about one stamped report before sending it."""
    notes = []
    if item.is_revision:
        notes.append("revised - supersedes a version sent earlier")
    if item.partially_identified:
        notes.append(f"incomplete identification ({item.unresolved_reason})")
    elif item.unidentified:
        notes.append(f"de-identified ({item.unresolved_reason})")
    return "; ".join(notes)
