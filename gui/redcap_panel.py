"""Page 6 — REDCap Export panel.

Lets the user point at directories containing REDCap CSV files
(data export, data dictionary, import template) and an output directory,
then generates a REDCap import CSV containing only the TMS values that
differ from the current REDCap data.
"""

from __future__ import annotations

import threading
from pathlib import Path
from tkinter import filedialog, StringVar, BooleanVar

import customtkinter as ctk

from core.user_settings import STEP_REDCAP
from gui.theme import (
    ACCENT_COLOR, ACCENT_HOVER, DISABLED_FG, ERROR_COLOR,
    FONT_BODY, FONT_BUTTON, FONT_HEADING, FONT_SMALL,
    FONT_SUBTITLE, FONT_TITLE, SUBTITLE_COLOR, SUCCESS_COLOR,
    BUTTON_HEIGHT, CORNER_RADIUS, ENTRY_HEIGHT, PAD_X, PAD_Y,
    SECTION_PAD_Y,
)
from gui.page_shell import resolve_footer


def cycle_count_lines(report: dict) -> str:
    """Status-line text for the cycle counts the export read, or ""."""
    if not report:
        return ""
    found = report.get("found") or {}
    text = "\nCycle counts read: " + ", ".join(
        f"{measure.replace('_', '-')} {found.get(measure, 0)}"
        for measure in ("T_SICI", "A_SICI", "T_SICF", "A_SICF")
    )
    if not report.get("xlsx_folder"):
        text += "\nT-SICF / A-SICF cycles left blank: no Qtrac Excel folder set."
    if not report.get("mem_folder"):
        text += "\nT-SICI / A-SICI cycles left blank: no MEM folder set."
    for item in report.get("unrecordable") or []:
        text += (
            f"\nLeft blank: record {item['record_id']:03d} {item['date']} "
            f"{item['measure'].replace('_', '-')} = {item['cycles']} cycles"
        )
    return text


def tms_testing_lines(report: dict) -> str:
    """Status-line text for the TMS Testing form the export wrote, or ""."""
    if not report:
        return ""
    text = (
        f"\nTMS Testing form: {report.get('visits', 0)} visits read, "
        f"{report.get('rows_written', 0)} rows written "
        f"({report.get('cells_filled', 0)} fields filled, "
        f"{report.get('cells_changed', 0)} corrected)."
    )
    if not report.get("mem_folder"):
        text += "\nTMS Testing notes / cycles / exploratory measures left blank: no MEM folder set."
    for item in report.get("several_rows") or []:
        text += (
            f"\nTMS Testing left for manual entry: record {item['record_id']} "
            f"{item['date']} has several REDCap rows."
        )
    unmapped = report.get("unmapped") or []
    if unmapped:
        text += f"\n{len(unmapped)} TMS Testing detail(s) the form has no option for (see warnings)."
    if report.get("not_in_dictionary"):
        text += (
            "\nTMS Testing fields not in the data dictionary, not written: "
            + ", ".join(report["not_in_dictionary"])
        )
    return text


class RedcapPanel(ctk.CTkFrame):
    """GUI frame for generating a REDCap import CSV."""

    def __init__(
        self,
        parent,
        controller,
        on_next=None,
        on_back=None,
        footer=None,
    ):
        super().__init__(parent, fg_color="transparent")
        # The pinned bar at the bottom of the window; see gui.page_shell.
        self._footer = resolve_footer(self, footer)
        self._controller = controller
        self._on_next = on_next
        self._on_back = on_back

        # Path variables
        self._data_var = StringVar(value="")
        self._dict_var = StringVar(value="")
        self._template_var = StringVar(value="")
        self._export_var = StringVar(value="")
        self._xlsx_var = StringVar(value="")

        # Save-default checkboxes
        self._save_data = BooleanVar(value=False)
        self._save_dict = BooleanVar(value=False)
        self._save_template = BooleanVar(value=False)
        self._save_export = BooleanVar(value=False)
        self._save_xlsx = BooleanVar(value=False)

        # Options: overwrite what REDCap already holds (greyed out until a
        # REDCap data export is found in the data directory), and add rows
        # for participants not yet in the REDCap export.
        self._overwrite = BooleanVar(value=False)
        self._include_new_ids = BooleanVar(value=False)

        # State
        self._status_var = StringVar(value="")
        self._exporting = False

        self._build_ui()

    # ── UI construction ───────────────────────────────────

    def _build_ui(self):
        self.grid_columnconfigure(0, weight=1)
        row = 0

        # Title
        ctk.CTkLabel(
            self, text="REDCap Export", font=FONT_TITLE, anchor="w",
        ).grid(row=row, column=0, sticky="w", padx=PAD_X, pady=(SECTION_PAD_Y, 0))
        row += 1

        ctk.CTkLabel(
            self,
            text="Generate an import file for REDCap TMS values",
            font=FONT_SUBTITLE,
            text_color=SUBTITLE_COLOR,
            anchor="w",
        ).grid(row=row, column=0, sticky="w", padx=PAD_X, pady=(0, SECTION_PAD_Y))
        row += 1

        # Scrollable content for the 4 path rows
        self._fields = ctk.CTkScrollableFrame(self, fg_color="transparent")
        self._fields.grid(
            row=row, column=0, sticky="nsew", padx=PAD_X, pady=(0, PAD_Y),
        )
        self._fields.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(row, weight=1)
        row += 1

        frow = 0
        frow = self._add_path_row(
            self._fields, frow,
            "REDCap Data Directory *",
            "Folder containing SNBR_DATA_*.csv",
            self._data_var,
            self._save_data,
        )
        frow = self._add_path_row(
            self._fields, frow,
            "Data Dictionary Directory *",
            "Folder containing SNBR_DataDictionary_*.csv",
            self._dict_var,
            self._save_dict,
        )
        frow = self._add_path_row(
            self._fields, frow,
            "Import Template Directory *",
            "Folder containing SNBR_ImportTemplate_*.csv",
            self._template_var,
            self._save_template,
        )
        frow = self._add_path_row(
            self._fields, frow,
            "Export Directory *",
            "Where the timestamped import CSV will be saved",
            self._export_var,
            self._save_export,
        )
        frow = self._add_path_row(
            self._fields, frow,
            "Change Report Directory (optional)",
            "Where the human-readable .xlsx diff will be saved. "
            "Leave blank to skip the change report.",
            self._xlsx_var,
            self._save_xlsx,
        )

        # Toggles: overwrite existing REDCap values; include new participants
        options = ctk.CTkFrame(self, fg_color="transparent")
        options.grid(row=row, column=0, sticky="ew", padx=PAD_X, pady=(0, PAD_Y))
        options.grid_columnconfigure(1, weight=1)

        self._overwrite_switch = ctk.CTkSwitch(
            options,
            text="Overwrite values already in REDCap",
            variable=self._overwrite,
            font=FONT_BODY,
        )
        self._overwrite_switch.grid(row=0, column=0, sticky="w")
        self._overwrite_hint = ctk.CTkLabel(
            options,
            text="",
            font=FONT_SMALL,
            text_color=DISABLED_FG,
            anchor="w",
            wraplength=600,
        )
        self._overwrite_hint.grid(row=1, column=0, sticky="w", pady=(2, PAD_Y))

        ctk.CTkSwitch(
            options,
            text="Include new participants (not yet in REDCap)",
            variable=self._include_new_ids,
            font=FONT_BODY,
        ).grid(row=2, column=0, sticky="w")

        ctk.CTkLabel(
            options,
            text=(
                "Off: only update IDs already in REDCap. "
                "On: also add rows for new IDs (event name left blank)."
            ),
            font=FONT_SMALL,
            text_color=DISABLED_FG,
            anchor="w",
            wraplength=600,
        ).grid(row=3, column=0, sticky="w", pady=(2, 0))
        row += 1

        self._data_var.trace_add("write", lambda *_: self._refresh_overwrite_state())
        self._refresh_overwrite_state()

        # Progress bar (hidden)
        self._progress = ctk.CTkProgressBar(self._footer, mode="indeterminate")
        self._progress.grid(
            row=0, column=0, sticky="ew", padx=PAD_X, pady=(PAD_Y, 0),
        )
        self._progress.grid_remove()

        # Status
        self._status_label = ctk.CTkLabel(
            self._footer,
            textvariable=self._status_var,
            font=FONT_SMALL,
            text_color=DISABLED_FG,
            anchor="w",
            wraplength=600,
        )
        self._status_label.grid(row=1, column=0, sticky="w", padx=PAD_X, pady=(2, 0))

        # Navigation (pinned; see gui.page_shell)
        nav = ctk.CTkFrame(self._footer, fg_color="transparent")
        nav.grid(row=2, column=0, sticky="ew", padx=PAD_X, pady=(PAD_Y, PAD_Y))
        nav.grid_columnconfigure(1, weight=1)

        self._back_btn = ctk.CTkButton(
            nav, text="Back", width=100, height=BUTTON_HEIGHT,
            corner_radius=CORNER_RADIUS, font=FONT_BUTTON,
            fg_color="transparent", border_width=2,
            border_color=ACCENT_COLOR, text_color=ACCENT_COLOR,
            hover_color=("gray90", "gray25"),
            command=self._on_back,
        )
        self._back_btn.grid(row=0, column=0, sticky="w")

        self._gen_btn = ctk.CTkButton(
            nav, text="Generate", width=160, height=BUTTON_HEIGHT,
            corner_radius=CORNER_RADIUS, font=FONT_BUTTON,
            fg_color=ACCENT_COLOR, hover_color=ACCENT_HOVER,
            command=self._handle_generate,
        )
        self._gen_btn.grid(row=0, column=1)

        self._next_btn = ctk.CTkButton(
            nav, text="Next", width=100, height=BUTTON_HEIGHT,
            corner_radius=CORNER_RADIUS, font=FONT_BUTTON,
            fg_color=ACCENT_COLOR, hover_color=ACCENT_HOVER,
            command=self._handle_next,
        )
        self._next_btn.grid(row=0, column=2, sticky="e")

    def _add_path_row(
        self,
        parent,
        row: int,
        label: str,
        helper: str,
        var: StringVar,
        save_var: BooleanVar,
    ) -> int:
        """Add a labeled directory path row with Browse and Save checkbox."""
        ctk.CTkLabel(
            parent, text=label, font=FONT_HEADING, anchor="w",
        ).grid(row=row, column=0, columnspan=3, sticky="w", pady=(PAD_Y, 2))
        row += 1

        entry = ctk.CTkEntry(
            parent, textvariable=var, height=ENTRY_HEIGHT,
            font=FONT_BODY, corner_radius=CORNER_RADIUS,
        )
        entry.grid(row=row, column=0, columnspan=2, sticky="ew", padx=(0, 8))

        ctk.CTkButton(
            parent, text="Browse", width=80, height=ENTRY_HEIGHT,
            corner_radius=CORNER_RADIUS, font=FONT_BODY,
            fg_color=ACCENT_COLOR, hover_color=ACCENT_HOVER,
            command=lambda v=var: self._browse_dir(v),
        ).grid(row=row, column=2, sticky="e")
        row += 1

        bottom = ctk.CTkFrame(parent, fg_color="transparent")
        bottom.grid(row=row, column=0, columnspan=3, sticky="ew", pady=(2, 0))

        ctk.CTkLabel(
            bottom, text=helper, font=FONT_SMALL,
            text_color=DISABLED_FG, anchor="w",
        ).pack(side="left")

        ctk.CTkCheckBox(
            bottom, text="Save as default", font=FONT_SMALL,
            variable=save_var, checkbox_width=18, checkbox_height=18,
        ).pack(side="right")
        row += 1

        return row

    # ── Browse ────────────────────────────────────────────

    def _refresh_overwrite_state(self) -> None:
        """Enable the overwrite switch only when a REDCap data export is present.

        Without a REDCap data frame there is nothing to overwrite, so the
        switch is greyed out and off; the export then fills blanks only.
        """
        if self._controller.redcap_data_available(self._data_var.get()):
            self._overwrite_switch.configure(state="normal")
            self._overwrite_hint.configure(
                text="Off: fill only the cells REDCap has nothing in. "
                     "On: also correct values that differ from the parsed files."
            )
        else:
            self._overwrite.set(False)
            self._overwrite_switch.configure(state="disabled")
            self._overwrite_hint.configure(
                text="Greyed out: no REDCap data export (SNBR_DATA_<date>.csv) "
                     "found in the REDCap Data Directory."
            )

    def _browse_dir(self, var: StringVar):
        initial = var.get().strip() or None
        chosen = filedialog.askdirectory(
            title="Select Directory",
            initialdir=initial,
        )
        if chosen:
            var.set(chosen)

    # ── Turning the REDCap step off ───────────────────────

    # The export needs all four of these; the .xlsx report is optional, so it
    # cannot speak for the step as a whole.
    def _required_rows(self):
        return (
            (self._data_var, self._save_data),
            (self._dict_var, self._save_dict),
            (self._template_var, self._save_template),
            (self._export_var, self._save_export),
        )

    def _turning_step_off(self) -> bool:
        """True when a required directory is being saved empty.

        REDCap is all-or-nothing — it cannot run without every one of them — so
        one required directory deliberately saved blank turns the step off.
        """
        return any(
            save.get() and not var.get().strip()
            for var, save in self._required_rows()
        )

    def _handle_next(self):
        """Record whether Quick Start should still run REDCap, then advance."""
        if any(save.get() for _var, save in self._required_rows()):
            self._controller.set_step_skipped(
                STEP_REDCAP, self._turning_step_off(),
            )
        if self._on_next is not None:
            self._on_next()

    # ── Refresh ───────────────────────────────────────────

    def refresh(self):
        """Reload saved defaults into the path entries."""
        defaults = self._controller.get_redcap_defaults()
        # A box is only filled when empty, so typed-but-unsaved paths survive; a saved default that has
        # CHANGED since this page last looked (Settings > Folders edited or cleared it) wins instead.
        seen = getattr(self, "_seen_defaults", {})
        for key, var in (
            ("data_dir", self._data_var), ("dict_dir", self._dict_var),
            ("template_dir", self._template_var), ("export_dir", self._export_var),
            ("xlsx_dir", self._xlsx_var),
        ):
            saved = defaults.get(key, "")
            if saved != seen.get(key, ""):
                var.set(saved)
            elif saved and not var.get().strip():
                var.set(saved)
        self._seen_defaults = dict(defaults)

        if self._controller.is_step_skipped(STEP_REDCAP):
            self._status_var.set(
                "Quick Start currently skips the REDCap export. Fill the "
                "directories in and tick 'Save as default' to put it back."
            )
            self._status_label.configure(text_color="#F39C12")
        else:
            self._status_var.set("")
            self._status_label.configure(text_color=DISABLED_FG)

        # Consume any redirect message from Quick Start
        msg = self._controller.consume_quick_start_message()
        if msg:
            self._status_var.set(msg)
            self._status_label.configure(text_color=ERROR_COLOR)

    # ── Generate ──────────────────────────────────────────

    def _handle_generate(self):
        if self._exporting:
            return

        # Validate all paths provided
        data_dir = self._data_var.get().strip()
        dict_dir = self._dict_var.get().strip()
        template_dir = self._template_var.get().strip()
        export_dir = self._export_var.get().strip()

        missing = []
        if not data_dir:
            missing.append("REDCap Data Directory")
        if not dict_dir:
            missing.append("Data Dictionary Directory")
        if not template_dir:
            missing.append("Import Template Directory")
        if not export_dir:
            missing.append("Export Directory")

        if missing:
            self._status_var.set(
                f"Missing required paths: {', '.join(missing)}"
            )
            self._status_label.configure(text_color=ERROR_COLOR)
            return

        # Validate directories exist
        for label, path in [
            ("REDCap Data", data_dir),
            ("Dictionary", dict_dir),
            ("Template", template_dir),
        ]:
            if not Path(path).is_dir():
                self._status_var.set(f"{label} directory not found: {path}")
                self._status_label.configure(text_color=ERROR_COLOR)
                return

        self._set_busy(True)
        self._status_var.set("Generating REDCap import...")
        self._status_label.configure(text_color=DISABLED_FG)

        include_new_ids = bool(self._include_new_ids.get())
        overwrite = bool(self._overwrite.get())
        xlsx_dir = self._xlsx_var.get().strip() or None
        thread = threading.Thread(
            target=self._generate_worker,
            args=(
                data_dir, dict_dir, template_dir, export_dir,
                include_new_ids, xlsx_dir, overwrite,
            ),
            daemon=True,
        )
        thread.start()

    def _generate_worker(
        self, data_dir, dict_dir, template_dir, export_dir,
        include_new_ids, xlsx_dir, overwrite=False,
    ):
        try:
            summary = self._controller.run_redcap_export(
                data_dir=data_dir,
                dict_dir=dict_dir,
                template_dir=template_dir,
                export_dir=export_dir,
                include_new_ids=include_new_ids,
                overwrite=overwrite,
                xlsx_report_dir=xlsx_dir,
            )
            self.after(0, self._on_success, summary)
        except Exception as exc:
            self.after(0, self._on_error, str(exc))

    def _on_success(self, summary: dict):
        self._set_busy(False)

        # Save defaults if checked
        to_save = {}
        if self._save_data.get():
            to_save["data_dir"] = self._data_var.get().strip()
        if self._save_dict.get():
            to_save["dict_dir"] = self._dict_var.get().strip()
        if self._save_template.get():
            to_save["template_dir"] = self._template_var.get().strip()
        if self._save_export.get():
            to_save["export_dir"] = self._export_var.get().strip()
        if self._save_xlsx.get():
            to_save["xlsx_dir"] = self._xlsx_var.get().strip()
        if to_save:
            self._controller.save_redcap_defaults(**to_save)
            self._seen_defaults = self._controller.get_redcap_defaults()

        rows = summary.get("rows_changed", 0)
        cells_changed = summary.get("cells_changed", 0)
        cells_filled = summary.get("cells_filled", 0)
        total = cells_changed + cells_filled
        output = summary.get("output_path", "")
        qc = summary.get("quality_checks", {})

        mode = (
            "overwrite mode: blanks filled and differing values corrected"
            if summary.get("overwrite")
            else "fill-only mode: blanks filled, values already in REDCap untouched"
        )
        if rows == 0:
            msg = f"Nothing to import ({mode})."
            self._status_label.configure(text_color=SUCCESS_COLOR)
        else:
            msg = (
                f"Generated: {rows} rows, {total} cells "
                f"({cells_changed} changed, {cells_filled} filled blanks); {mode}"
            )
            if output:
                msg += f"\nSaved to: {Path(output).name}"
            xlsx_path = summary.get("xlsx_report_path")
            if xlsx_path:
                msg += f"\nChange report: {Path(xlsx_path).name}"
            if qc.get("warnings"):
                msg += f"\nWarnings: {len(qc['warnings'])}"
            self._status_label.configure(text_color=SUCCESS_COLOR)

        # REDCap holds one record per participant-visit, so only the hand
        # recording is exported. Name what that left out.
        skipped_targets = summary.get("skipped_targets") or []
        if skipped_targets:
            msg += (
                "\nNot exported (REDCap keeps one record per visit): "
                + ", ".join(skipped_targets)
            )

        msg += cycle_count_lines(summary.get("cycle_counts") or {})
        msg += tms_testing_lines(summary.get("tms_testing") or {})

        self._status_var.set(msg)

    def _on_error(self, msg: str):
        self._set_busy(False)
        self._status_var.set(f"Error: {msg}")
        self._status_label.configure(text_color=ERROR_COLOR)

    def _set_busy(self, busy: bool):
        self._exporting = busy
        if busy:
            self._progress.grid()
            self._progress.start()
            self._gen_btn.configure(state="disabled")
            self._back_btn.configure(state="disabled")
            self._next_btn.configure(state="disabled")
        else:
            self._progress.stop()
            self._progress.grid_remove()
            self._gen_btn.configure(state="normal")
            self._back_btn.configure(state="normal")
            self._next_btn.configure(state="normal")
