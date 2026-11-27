"""Page 5 — export DataFrame to CSV and/or report to PDF."""

from __future__ import annotations

import threading
import traceback
from pathlib import Path
from tkinter import filedialog

import customtkinter as ctk

from core.user_settings import (
    save_defaults, KEY_EXPORT_CSV, KEY_EXPORT_PDF,
    STEP_EXPORT_CSV, STEP_EXPORT_PDF,
)
from gui.ui_queue import UiQueue
from gui.theme import (
    FONT_TITLE, FONT_HEADING, FONT_BODY, FONT_SMALL, FONT_SUBTITLE, FONT_BUTTON,
    ACCENT_COLOR, ACCENT_HOVER, ERROR_COLOR, SUCCESS_COLOR, DISABLED_FG, SUBTITLE_COLOR,
    PAD_X, PAD_Y, SECTION_PAD_Y, ENTRY_HEIGHT, BUTTON_HEIGHT, CORNER_RADIUS,
)
from gui.page_shell import resolve_footer
from gui.send_result_box import SendResultBox
from gui import tms_support
from tms_send.model import LEVEL_ERROR, SendResult

# ── Strings of the "Send TMS results to the clinic" row (kept here for the troubleshooting guide) ──
TMS_ROW_LABEL = "Send TMS results to the clinic"
TMS_ROW_HELPER = (
    "Saves the data to the TMS archive folder and puts one bundle per new visit in the OneDrive "
    "outbox. The bridge computer takes it from there."
)
TMS_SAVE_DEFAULT_LABEL = "Remember this choice"
TMS_ARCHIVE_LINE = "Archive folder: {path}"
TMS_OUTBOX_LINE = "OneDrive outbox: {path}"
TMS_FOLDER_NOT_SET = "(not set)"
TMS_CHANGE_HINT = "Change in Settings → TMS Results"
TMS_NOT_SET_UP_NOTE = tms_support.MSG_NOT_SET_UP_NOTE   # neutral: no tick, nothing is attempted
TMS_PLAN_CHECKING = "Checking what will be sent…"
TMS_PLAN_PROBLEM = "{problem} {what_to_do}"
TMS_PLAN_FAILED = "Could not work out what will be sent."
TMS_NO_DATA = tms_support.MSG_NO_DATA
TMS_NO_DATA_TODO = tms_support.TODO_NO_DATA
TMS_PROGRESS_STARTING = tms_support.PROGRESS_SENDING
TMS_STATUS_NOT_SENT = "The TMS results were not sent. See the message above."


class ExportPanel(ctk.CTkFrame):
    """Export page — page 5 (final) of the workflow."""

    def __init__(self, parent, controller, on_next, on_back, footer=None):
        super().__init__(parent, fg_color="transparent")
        self._ui = UiQueue(self)    # worker threads hand back through this, never through after()
        # The pinned bar at the bottom of the window; see gui.page_shell.
        self._footer = resolve_footer(self, footer)
        self._controller = controller
        self._on_next = on_next
        self._on_back = on_back

        # Checkbox + path state. Folder and file name are separate: a folder on
        # its own is enough, and the name box is what overrides the automatic
        # name (see AppController.resolve_export_target).
        self._csv_check = ctk.BooleanVar(value=False)
        self._csv_dir = ctk.StringVar()
        self._csv_name = ctk.StringVar()
        self._pdf_check = ctk.BooleanVar(value=False)
        self._pdf_dir = ctk.StringVar()
        self._pdf_name = ctk.StringVar()

        self._save_csv_default = ctk.BooleanVar(value=False)
        self._save_pdf_default = ctk.BooleanVar(value=False)

        # "Send TMS results to the clinic": ticked from the saved setting (see refresh()).
        self._tms_check = ctk.BooleanVar(value=False)
        self._save_tms_default = ctk.BooleanVar(value=False)
        self._tms_settings = None
        self._tms_plan_var = ctk.StringVar()
        self._plan_generation = 0
        self._loading_tms = False

        self._status_var = ctk.StringVar()
        self._exporting = False

        self._build_ui()

        # Auto-check when either box is filled in
        self._csv_dir.trace_add("write", self._auto_check_csv)
        self._csv_name.trace_add("write", self._auto_check_csv)
        self._pdf_dir.trace_add("write", self._auto_check_pdf)
        self._pdf_name.trace_add("write", self._auto_check_pdf)

        # Ticking "save as default" on a row with no folder turns that export
        # off for Quick Start, which is worth saying before Next records it.
        self._save_csv_default.trace_add("write", self._skip_hint)
        self._save_pdf_default.trace_add("write", self._skip_hint)

        # Ticking or unticking the send row re-works the "Will send" line.
        self._tms_check.trace_add("write", self._on_tms_toggle)

    # ── UI ─────────────────────────────────────────────────

    def _build_ui(self):
        self.grid_columnconfigure(0, weight=1)

        # Title
        ctk.CTkLabel(
            self, text="Export", font=FONT_TITLE, anchor="w",
        ).grid(row=0, column=0, sticky="w", padx=PAD_X, pady=(SECTION_PAD_Y, 4))

        ctk.CTkLabel(
            self,
            text="Choose export formats and destinations.",
            font=FONT_SUBTITLE,
            text_color=SUBTITLE_COLOR,
            anchor="w",
        ).grid(row=1, column=0, sticky="w", padx=PAD_X, pady=(0, SECTION_PAD_Y))

        # ── Export rows ────────────────────────────────────
        rows_frame = ctk.CTkFrame(self, fg_color="transparent")
        rows_frame.grid(row=2, column=0, sticky="ew", padx=PAD_X)
        rows_frame.grid_columnconfigure(0, weight=1)

        self._csv_dir_entry = self._build_export_row(
            rows_frame, row=0,
            label="Export DataFrame to CSV",
            helper=(
                "Saves the working data frame as a .csv file for future use. "
                "Leave the file name empty to name it automatically (df_<date>); "
                "a name you type gets the _<study>_ID<n>_<date> suffix."
            ),
            check_var=self._csv_check,
            dir_var=self._csv_dir,
            name_var=self._csv_name,
            browse_cmd=self._browse_csv,
            save_var=self._save_csv_default,
        )

        self._pdf_dir_entry = self._build_export_row(
            rows_frame, row=1,
            label="Export Report to PDF",
            helper=(
                "Appends the selected graphs into a single PDF report. "
                "Leave the file name empty to name it automatically "
                "(report_<study>_<participant>); a name you type gets the "
                "_<study>_ID<n>_<date> suffix."
            ),
            check_var=self._pdf_check,
            dir_var=self._pdf_dir,
            name_var=self._pdf_name,
            browse_cmd=self._browse_pdf,
            save_var=self._save_pdf_default,
        )

        self._build_tms_row(rows_frame, row=2)

        # ── Result of the TMS send (hidden until an export has run) ──
        self._send_box = SendResultBox(
            self, open_log=self._open_log_folder, wraplength=620,
            on_visible=lambda visible: (
                self._send_box.grid(row=3, column=0, sticky="ew", padx=PAD_X, pady=(0, PAD_Y))
                if visible else self._send_box.grid_remove()
            ),
        )

        # ── Progress bar (hidden) ──────────────────────────
        self._progress = ctk.CTkProgressBar(
            self._footer, mode="indeterminate", width=400,
        )
        self._progress.grid(row=0, column=0, padx=PAD_X, pady=(PAD_Y, 0))
        self._progress.grid_remove()

        # ── Status label ───────────────────────────────────
        self._status_label = ctk.CTkLabel(
            self._footer,
            textvariable=self._status_var,
            font=FONT_SMALL,
            text_color=DISABLED_FG,
            anchor="w",
            wraplength=700,
        )
        self._status_label.grid(row=1, column=0, sticky="w", padx=PAD_X, pady=(2, 0))

        # ── Navigation (pinned; see gui.page_shell) ────────
        nav = ctk.CTkFrame(self._footer, fg_color="transparent")
        nav.grid(row=2, column=0, sticky="ew", padx=PAD_X, pady=(PAD_Y, PAD_Y))
        nav.grid_columnconfigure(0, weight=1)

        self._back_btn = ctk.CTkButton(
            nav, text="Back", width=100, height=BUTTON_HEIGHT,
            corner_radius=CORNER_RADIUS, font=FONT_BUTTON,
            fg_color=ACCENT_COLOR, hover_color=ACCENT_HOVER,
            command=self._on_back,
        )
        self._back_btn.grid(row=0, column=0, sticky="w")

        self._export_btn = ctk.CTkButton(
            nav, text="Export All", width=120, height=BUTTON_HEIGHT,
            corner_radius=CORNER_RADIUS, font=FONT_BUTTON,
            fg_color=ACCENT_COLOR, hover_color=ACCENT_HOVER,
            command=self._handle_export,
        )
        self._export_btn.grid(row=0, column=1)

        self._next_btn = ctk.CTkButton(
            nav, text="Next", width=100, height=BUTTON_HEIGHT,
            corner_radius=CORNER_RADIUS, font=FONT_BUTTON,
            fg_color=ACCENT_COLOR, hover_color=ACCENT_HOVER,
            command=self._handle_next,
        )
        self._next_btn.grid(row=0, column=2, sticky="e")

    def _build_tms_row(self, parent, row: int):
        """Third row: send the visit bundles to the clinic (the folders are read-only here)."""
        frame = ctk.CTkFrame(parent, fg_color="transparent")
        frame.grid(row=row, column=0, sticky="ew", pady=(0, SECTION_PAD_Y))
        frame.grid_columnconfigure(0, weight=1)
        self._tms_frame = frame

        self._tms_cb = ctk.CTkCheckBox(
            frame, text=TMS_ROW_LABEL, variable=self._tms_check, font=FONT_HEADING,
        )
        self._tms_cb.grid(row=0, column=0, sticky="w", pady=(0, 4))

        ctk.CTkLabel(
            frame, text=TMS_ROW_HELPER, font=FONT_SUBTITLE, text_color=SUBTITLE_COLOR,
            anchor="w", justify="left", wraplength=620,
        ).grid(row=1, column=0, sticky="w", padx=(26, 0))

        self._tms_folders_label = ctk.CTkLabel(
            frame, text="", font=FONT_SMALL, text_color=SUBTITLE_COLOR,
            anchor="w", justify="left", wraplength=620,
        )
        self._tms_folders_label.grid(row=2, column=0, sticky="w", padx=(26, 0), pady=(4, 0))

        self._tms_plan_label = ctk.CTkLabel(
            frame, textvariable=self._tms_plan_var, font=FONT_BODY,
            anchor="w", justify="left", wraplength=620,
        )
        self._tms_plan_label.grid(row=3, column=0, sticky="w", padx=(26, 0), pady=(4, 0))

        self._tms_save_cb = ctk.CTkCheckBox(
            frame, text=TMS_SAVE_DEFAULT_LABEL, variable=self._save_tms_default, font=FONT_SMALL,
        )
        self._tms_save_cb.grid(row=4, column=0, sticky="w", padx=(26, 0), pady=(4, 0))

    def _build_export_row(
        self, parent, row: int, label: str, helper: str,
        check_var: ctk.BooleanVar, dir_var: ctk.StringVar,
        name_var: ctk.StringVar, browse_cmd,
        save_var: ctk.BooleanVar | None = None,
    ):
        frame = ctk.CTkFrame(parent, fg_color="transparent")
        frame.grid(row=row, column=0, sticky="ew", pady=(0, SECTION_PAD_Y))
        frame.grid_columnconfigure(1, weight=1)

        cb = ctk.CTkCheckBox(
            frame, text=label, variable=check_var, font=FONT_HEADING,
        )
        cb.grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 4))

        # Folder + Browse
        ctk.CTkLabel(
            frame, text="Folder", font=FONT_SMALL, text_color=SUBTITLE_COLOR,
            anchor="w", width=64,
        ).grid(row=1, column=0, sticky="w", padx=(26, 4))

        dir_entry = ctk.CTkEntry(
            frame, textvariable=dir_var,
            height=ENTRY_HEIGHT, corner_radius=CORNER_RADIUS, font=FONT_BODY,
        )
        dir_entry.grid(row=1, column=1, sticky="ew", padx=(0, 8))

        ctk.CTkButton(
            frame, text="Browse", width=90, height=ENTRY_HEIGHT,
            corner_radius=CORNER_RADIUS, font=FONT_BODY,
            fg_color=ACCENT_COLOR, hover_color=ACCENT_HOVER,
            command=browse_cmd,
        ).grid(row=1, column=2, sticky="e")

        # Optional file name
        ctk.CTkLabel(
            frame, text="File name", font=FONT_SMALL, text_color=SUBTITLE_COLOR,
            anchor="w", width=72,
        ).grid(row=2, column=0, sticky="w", padx=(26, 4), pady=(4, 0))

        ctk.CTkEntry(
            frame, textvariable=name_var,
            height=ENTRY_HEIGHT, corner_radius=CORNER_RADIUS, font=FONT_BODY,
        ).grid(row=2, column=1, sticky="ew", padx=(0, 8), pady=(4, 0))

        ctk.CTkLabel(
            frame, text=helper, font=FONT_SUBTITLE, text_color=SUBTITLE_COLOR,
            anchor="w", justify="left", wraplength=620,
        ).grid(row=3, column=0, columnspan=3, sticky="w", padx=(26, 0), pady=(2, 0))

        if save_var is not None:
            ctk.CTkCheckBox(
                frame, text="Save folder as default", variable=save_var, font=FONT_SMALL,
            ).grid(row=4, column=0, columnspan=3, sticky="w", padx=(26, 0), pady=(4, 0))

        return dir_entry

    # ── Browse dialogs ─────────────────────────────────────

    def _browse_folder_into(self, var, title: str):
        """Ask for a directory and, if the user picked one, store it in *var*."""
        initial = var.get().strip()
        chosen = filedialog.askdirectory(
            title=title, initialdir=initial or None, mustexist=False,
        )
        if chosen:
            var.set(chosen)

    def _browse_csv(self):
        self._browse_folder_into(self._csv_dir, "Choose a folder for the CSV")

    def _browse_pdf(self):
        self._browse_folder_into(self._pdf_dir, "Choose a folder for the report")

    # ── Turning an export off ──────────────────────────────

    def _step_rows(self):
        """(step, label, requested, folder, save-as-default) per export type."""
        return (
            (STEP_EXPORT_CSV, "CSV export",
             self._csv_check, self._csv_dir, self._save_csv_default),
            (STEP_EXPORT_PDF, "PDF report",
             self._pdf_check, self._pdf_dir, self._save_pdf_default),
        )

    @staticmethod
    def _wants_export(requested, folder) -> bool:
        """Whether this row asks for an export at all.

        A folder the user typed, or a ticked export, both mean yes. Saving an
        empty folder for an export that was not requested is the only way to
        say "there is no folder because I do not want this one".
        """
        return bool(requested.get() or folder.get().strip())

    def _handle_next(self):
        """Record which exports Quick Start should stop doing, then advance."""
        if self._exporting:
            return  # Export All (and the send) is still running: leaving now would hide its result
        for step, _label, requested, folder, save in self._step_rows():
            if not save.get():
                continue  # unticked never changes a saved default
            self._controller.set_step_skipped(
                step, not self._wants_export(requested, folder),
            )
        if self._save_tms_default.get():
            self._save_tms_choice()
        self._on_next()

    def _skip_hint(self, *_args):
        """Say what ticking 'save as default' on an empty row will do."""
        turning_off = [
            label for _step, label, requested, folder, save in self._step_rows()
            if save.get() and not self._wants_export(requested, folder)
        ]
        if turning_off:
            self._status_var.set(
                f"{' and '.join(turning_off)} will be skipped by Quick Start "
                "from now on — no folder was given. Fill a folder in (or tick "
                "the export) to put it back."
            )
            self._status_label.configure(text_color="#F39C12")
            self._showing_skip_hint = True
        elif getattr(self, "_showing_skip_hint", False):
            # The user changed their mind before pressing Next; don't leave a
            # warning standing that no longer describes what will happen.
            notice = self._skipped_notice()
            self._status_var.set(notice)
            self._status_label.configure(
                text_color="#F39C12" if notice else DISABLED_FG,
            )
            self._showing_skip_hint = False

    def _skipped_notice(self) -> str:
        """What Quick Start is currently skipping, for the page's status line."""
        off = [
            label for step, label, *_rest in self._step_rows()
            if self._controller.is_step_skipped(step)
        ]
        if not off:
            return ""
        return f"Quick Start currently skips: {', '.join(off)}."

    # ── Auto-check ─────────────────────────────────────────

    # Filling in either box still ticks the export. Clearing them does not
    # untick it: empty boxes mean "put it in the default folder and name it for
    # me" rather than "skip this export", so the tick is the only thing that
    # says what the user wants. Unticking by hand is how you skip one.
    def _auto_check_csv(self, *_args):
        if self._csv_dir.get().strip() or self._csv_name.get().strip():
            self._csv_check.set(True)

    def _auto_check_pdf(self, *_args):
        if self._pdf_dir.get().strip() or self._pdf_name.get().strip():
            self._pdf_check.set(True)

    # ── Refresh ────────────────────────────────────────────

    @staticmethod
    def _folder_of(saved: str) -> str:
        """The folder half of a saved default.

        Defaults saved before the folder/name split hold a full file path, so
        the filename is dropped rather than shown in the Folder box.
        """
        saved = (saved or "").strip()
        if not saved:
            return ""
        candidate = Path(saved)
        return str(candidate if candidate.is_dir() else candidate.parent)

    def refresh(self):
        # Pre-populate the folder from saved defaults (auto-check ticks via
        # trace). Start from unticked so a page with no saved defaults does not
        # silently request exports the user never asked for, which is also why
        # the computed fallback folder is NOT filled in here: doing so would tick
        # both exports on every visit. Where an empty box lands is spelled out in
        # the helper line under each row instead. (A CTkEntry placeholder cannot
        # carry it: CTkEntry._activate_placeholder only fires when the entry has
        # no textvariable, and these are bound to one.)
        defaults = self._controller.get_default_export_paths()
        self._csv_check.set(False)
        self._pdf_check.set(False)
        self._csv_dir.set(self._folder_of(defaults.get("csv", "")))
        self._pdf_dir.set(self._folder_of(defaults.get("pdf", "")))
        self._csv_name.set("")
        self._pdf_name.set("")
        self._save_csv_default.set(False)
        self._save_pdf_default.set(False)
        notice = self._skipped_notice()
        self._status_var.set(notice)
        self._status_label.configure(
            text_color="#F39C12" if notice else DISABLED_FG,
        )

        msg = self._controller.consume_quick_start_message()
        if msg:
            self._status_var.set(msg)
            self._status_label.configure(text_color="#F39C12")

        self._refresh_tms_row()

    # ── The TMS results row ────────────────────────────────

    def _refresh_tms_row(self):
        """Tick from the saved setting, show the folders, and work out what would be sent."""
        self._send_box.clear()
        self._tms_settings = self._controller.tms_settings()
        configured = bool(self._tms_settings.configured)
        self._loading_tms = True
        try:
            # Not set up on this computer: nothing to tick, nothing is attempted, no red.
            self._tms_check.set(bool(self._tms_settings.enabled) and configured)
        finally:
            self._loading_tms = False
        self._save_tms_default.set(False)
        state = "normal" if configured else "disabled"
        self._tms_cb.configure(state=state)
        self._tms_save_cb.configure(state=state)
        self._update_tms_folders()
        self._start_plan_check()

    def _update_tms_folders(self):
        settings = self._tms_settings
        if not settings.configured:
            self._tms_folders_label.configure(text=TMS_NOT_SET_UP_NOTE)
            return
        lines = [
            TMS_ARCHIVE_LINE.format(path=settings.archive_dir or TMS_FOLDER_NOT_SET),
            TMS_OUTBOX_LINE.format(path=settings.outbox_dir or TMS_FOLDER_NOT_SET),
            TMS_CHANGE_HINT,
        ]
        self._tms_folders_label.configure(text="\n".join(lines))

    def _on_tms_toggle(self, *_args):
        if self._loading_tms:
            return
        self._start_plan_check()

    def _start_plan_check(self):
        """Work out the "Will send: ..." line off the Tk thread (it reloads a CSV)."""
        self._plan_generation += 1
        generation = self._plan_generation
        settings = self._tms_settings
        if settings is None or not self._tms_check.get():
            self._tms_plan_var.set("")
            return
        if not settings.configured:
            self._tms_plan_var.set("")
            return
        self._tms_plan_var.set(TMS_PLAN_CHECKING)
        threading.Thread(
            target=self._plan_worker, args=(generation, settings), daemon=True,
        ).start()

    def _plan_worker(self, generation: int, settings):
        try:
            plan = self._controller.tms_plan_for_export(settings)
            if plan.problem:
                text = TMS_PLAN_PROBLEM.format(
                    problem=plan.problem, what_to_do=plan.what_to_do,
                ).strip()
            else:
                text = plan.summary
        except Exception:
            text = TMS_PLAN_FAILED
        self._post(self._show_plan, generation, text)

    def _show_plan(self, generation: int, text: str):
        if generation == self._plan_generation:  # an older answer must not overwrite a newer one
            self._tms_plan_var.set(text)

    def _save_tms_choice(self):
        """"Remember this choice": the tick becomes the default for next time."""
        try:
            self._controller.tms_set_send_enabled(self._tms_check.get())
        except Exception:
            pass  # a settings file that cannot be written must not stop an export

    def _open_log_folder(self):
        tms_support.open_folder(self._controller.tms_log_folder())

    def _post(self, callback, *args):
        """Hand a worker's result to the Tk thread (queue only, see gui.ui_queue); dropped if the window is gone."""
        self._ui.post(callback, *args)

    # ── Export logic ───────────────────────────────────────

    def _handle_export(self):
        if self._exporting:
            return

        csv_checked = self._csv_check.get()
        pdf_checked = self._pdf_check.get()
        tms_settings = self._controller.tms_settings()
        # A computer where TMS results are not set up never attempts a send (and the row is not ticked).
        tms_checked = bool(self._tms_check.get()) and bool(tms_settings.configured)

        if not csv_checked and not pdf_checked and not tms_checked:
            self._status_var.set("Nothing selected for export.")
            self._status_label.configure(text_color=ERROR_COLOR)
            return

        errors: list[str] = []
        csv_dir = self._csv_dir.get().strip() if csv_checked else ""
        csv_name = self._csv_name.get().strip() if csv_checked else ""
        pdf_dir = self._pdf_dir.get().strip() if pdf_checked else ""
        pdf_name = self._pdf_name.get().strip() if pdf_checked else ""

        # Empty boxes are fine: the controller picks the folder and names the
        # file from the participant and date (see reports.export_naming).
        if pdf_checked and not self._controller.get_report_figures():
            errors.append("No figures available for PDF export.")

        if errors:
            self._status_var.set("\n".join(errors))
            self._status_label.configure(text_color=ERROR_COLOR)
            return

        self._set_busy(True)
        self._status_var.set("Exporting...")
        self._status_label.configure(text_color=DISABLED_FG)
        # A new export: the Finish page must not repeat an older send.
        self._controller.set_last_send_result(None)
        self._send_box.clear()
        tms_settings = tms_settings if tms_checked else None

        thread = threading.Thread(
            target=self._export_worker,
            args=(csv_dir, csv_name, pdf_dir, pdf_name, csv_checked, pdf_checked, tms_settings),
            daemon=True,
        )
        thread.start()

    def _export_worker(
        self, csv_dir: str, csv_name: str, pdf_dir: str, pdf_name: str,
        csv_wanted: bool = True, pdf_wanted: bool = True, tms_settings=None,
    ):
        """Write the checked exports, then send the TMS results when asked.

        The *wanted* flags carry the checkbox state, because empty boxes no
        longer mean "not requested" — they mean "default folder, name it for me".
        *tms_settings* is None when the send row is unticked.

        The send is independent of the CSV and PDF: it never runs inside their
        ``try`` and cannot raise out of ``_run_tms_send``, so a failed send is
        never reported as a failed CSV/PDF export (and the other way round).
        """
        results: list[str] = []
        export_error = None
        try:
            if csv_wanted:
                df = self._controller.get_export_dataframe()
                if df is None:
                    raise ValueError("No DataFrame available.")
                csv_path = self._controller.resolve_export_target(
                    "csv", csv_dir, csv_name,
                )
                out = Path(csv_path)
                out.parent.mkdir(parents=True, exist_ok=True)
                df.to_csv(out, index=False)
                results.append(f"CSV: {out}")

            if pdf_wanted:
                from reports.pdf_renderer import render_figures_to_pdf
                pdf_path = self._controller.resolve_export_target(
                    "pdf", pdf_dir, pdf_name,
                )
                Path(pdf_path).parent.mkdir(parents=True, exist_ok=True)
                figures = self._controller.get_report_figures()
                render_figures_to_pdf(figures, pdf_path)
                self._controller.set_last_exported_pdf(pdf_path)
                results.append(f"PDF: {pdf_path}")
        except Exception:
            export_error = traceback.format_exc()

        send_result = None
        if tms_settings is not None and tms_settings.configured:
            send_result = self._run_tms_send(tms_settings)

        self._post(self._on_export_done, "\n".join(results), export_error, send_result)

    def _run_tms_send(self, settings) -> SendResult:
        """Run the send on the worker thread; always returns a result, never raises."""
        self._post(self._set_status_text, TMS_PROGRESS_STARTING)

        def progress(text, _done=0, _total=0):
            self._post(self._set_status_text, text)

        try:
            result = self._controller.tms_export_all_send(settings, progress)
            if result is None:
                result = SendResult(
                    level=LEVEL_ERROR, headline=TMS_NO_DATA, what_to_do=TMS_NO_DATA_TODO,
                )
            return result
        except Exception:
            return tms_support.crash_result("Export page send failed")

    def _set_status_text(self, text: str):
        self._status_var.set(text)
        self._status_label.configure(text_color=DISABLED_FG)

    def _on_export_done(self, msg: str, export_error, send_result):
        """Both halves are finished: show the send box, then the CSV/PDF outcome as before."""
        if send_result is not None:
            self._controller.set_last_send_result(send_result)
            self._send_box.show(send_result)
        if export_error is None:
            self._on_export_success(msg, send_result)
        else:
            self._on_export_error(export_error)
        # The send row's tick is its own choice: it is remembered whether or not the CSV/PDF half worked.
        if self._save_tms_default.get():
            self._save_tms_choice()
        if send_result is not None:
            self._start_plan_check()  # the "Will send" line now describes what is left

    def _on_export_success(self, msg: str, send_result=None):
        """The CSV/PDF half worked (or there was none). The status line must not say "Export complete"
        in green when the only thing asked for was a send that failed."""
        self._set_busy(False)
        send_failed = send_result is not None and send_result.level == LEVEL_ERROR
        if msg:
            text = f"Export complete:\n{msg}"
            if send_failed:
                text += "\n" + TMS_STATUS_NOT_SENT
        elif send_result is not None:
            # Only the send was ticked: the line says what the send did, in the send's colour.
            text = send_result.headline
        else:
            text = "Export complete."
        self._status_var.set(text)
        if send_failed:
            color = ERROR_COLOR
        elif send_result is not None and not msg and send_result.level != "ok":
            color = "#F39C12"   # saved, nothing new to send
        else:
            color = SUCCESS_COLOR
        self._status_label.configure(text_color=color)

        # Persist the FOLDER only, never the file name: the name is a per-export
        # choice, and remembering it would bring a stale filename back next run
        # (and a typed name is not uniquified, so it would overwrite).
        # The folder actually used is stored, so leaving the box empty and
        # ticking "save as default" pins whatever folder the export landed in.
        to_save = {}
        if self._save_csv_default.get():
            folder = self._csv_dir.get().strip() or self._controller.default_export_folder("csv")
            if folder:
                to_save[KEY_EXPORT_CSV] = folder
        if self._save_pdf_default.get():
            folder = self._pdf_dir.get().strip() or self._controller.default_export_folder("pdf")
            if folder:
                to_save[KEY_EXPORT_PDF] = folder
        if to_save:
            save_defaults(**to_save)

    def _on_export_error(self, msg: str):
        self._set_busy(False)
        self._status_var.set(f"Export failed:\n{msg}")
        self._status_label.configure(text_color=ERROR_COLOR)

    def _set_busy(self, busy: bool):
        self._exporting = busy
        if busy:
            self._progress.grid()
            self._progress.start()
            self._export_btn.configure(state="disabled")
            self._back_btn.configure(state="disabled")
            self._next_btn.configure(state="disabled")
        else:
            self._progress.stop()
            self._progress.grid_remove()
            self._export_btn.configure(state="normal")
            self._back_btn.configure(state="normal")
            self._next_btn.configure(state="normal")
