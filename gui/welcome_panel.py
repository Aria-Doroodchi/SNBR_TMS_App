"""Page 0 — Welcome screen: Quick Start, Custom Workflow, and reports for new visits."""

from __future__ import annotations

import threading
import traceback
from pathlib import Path

import customtkinter as ctk
from gui.ui_queue import UiQueue
from gui.theme import (
    FONT_TITLE, FONT_HEADING, FONT_SMALL, FONT_SUBTITLE, FONT_BUTTON,
    ACCENT_COLOR, ACCENT_HOVER, ERROR_COLOR, SUCCESS_COLOR, DISABLED_FG, SUBTITLE_COLOR,
    PAD_X, PAD_Y, BUTTON_HEIGHT, CORNER_RADIUS,
)
from gui.page_shell import resolve_footer
from gui.widgets import add_summary_section
from gui import tms_support

# Shown on the Welcome page only when ``tms_send.status.attention_line`` has something to say (the text
# itself comes from tms_send: "TMS results: not set up, ..." / "TMS results: 2 visits waiting ...").
TMS_ATTENTION_AMBER = "#F39C12"


def graph_summary_lines(s: dict) -> list[str]:
    """The Graphs section of the Quick Start summary.

    A saved graph the participant has no data for is dropped rather than
    failing the run, so the skipped ones are named — otherwise the report is
    silently shorter than the saved selection and nothing says why.
    """
    lines = [f"{i+1}. {g}" for i, g in enumerate(s["graphs"])]
    lines.append(f"Total figures: {s['figure_count']}")
    if s.get("graphs_skipped"):
        lines.append(
            "Skipped (no data for this participant): "
            + ", ".join(s["graphs_skipped"])
        )
    if s.get("graphs_fell_back"):
        lines.append(
            "None of the saved graphs applied — used every available graph."
        )
    # The individual pulses are a saved choice that can only be honoured when
    # the recording's Excel export is found, so say which profiles got them
    # and which were drawn from the .MEM values instead.
    if s.get("pulse_variability"):
        drawn = s.get("pulse_overlay_drawn") or []
        missing = s.get("pulse_overlay_missing") or []
        if drawn:
            lines.append(
                "Individual pulses from the Excel exports drawn on: "
                + ", ".join(drawn)
            )
        if missing:
            lines.append(
                "No matching Excel export, drawn from the .MEM values only: "
                + ", ".join(missing)
            )
        if not drawn and not missing:
            lines.append(
                "Individual pulses were requested, but no profile graph was in the report."
            )
    return lines


def new_visit_summary_sections(s: dict) -> list[tuple[str, list[str]]]:
    """The sections of the pop-up after "Prepare reports for new visits".

    Every visit the run looked at is accounted for: exported, failed, still
    waiting at SRI, or given no report and why -- a visit missing from the
    reports folder must read as a rule or an error, never as an omission.
    """
    sections = []
    exported = []
    for item in s["exported"]:
        line = f"{item['visit']} -> {item['file']} ({item['menu']}, {item['figures']} figure(s))"
        if item.get("regenerated"):
            line += " - rebuilt: the visit's data changed since the last export"
        exported.append(line)
        if item.get("fell_back"):
            exported.append("    None of the menu's graphs had data; every available graph was used.")
        elif item.get("missing"):
            exported.append("    No data for: " + ", ".join(item["missing"]))
        if s.get("pulse_variability") and item.get("pulse_overlay_missing"):
            exported.append(
                "    No matching Excel export, drawn from the .MEM values only: "
                + ", ".join(item["pulse_overlay_missing"])
            )
    sections.append((
        f"Exported ({len(s['exported'])})",
        exported or ["No new patient visits to report."],
    ))
    if s["failed"]:
        sections.append((
            f"Failed ({len(s['failed'])}) - will be tried again next time",
            [f"{f['visit']}: {f['error']}" for f in s["failed"]],
        ))
    if s["waiting"]:
        sections.append((
            f"Waiting at SRI, unchanged ({len(s['waiting'])})",
            list(s["waiting"]),
        ))
    if s["newly_skipped"]:
        sections.append((
            "No report (patients only)",
            [f"{visit}: {reason}" for visit, reason in s["newly_skipped"]],
        ))
    totals = [
        f"Visits in the data: {s['visits_in_data']}",
        f"Already sent, closed by SRI, or before set-up: {s['done']}",
    ]
    if s["still_skipped"]:
        totals.append(f"Controls / no subject type, as before: {s['still_skipped']}")
    if s.get("bad_lines"):
        totals.append(f"Unreadable lines skipped in the list: {s['bad_lines']}")
    sections.append(("Visits", totals))
    data = f"{s['csv_file']} + new recordings" if s["csv_file"] else "full parse of the MEM folders"
    sections.append(("Files", [
        f"Data: {data}",
        f"Reports folder: {s['reports_dir']}",
        f"List: {s['list_file']}",
    ]))
    return sections


class WelcomePanel(ctk.CTkFrame):
    """Welcome page — choose Quick Start (fully automatic) or Custom Workflow."""

    def __init__(self, parent, controller, on_done, on_custom, on_redirect,
                 footer=None, on_new_visit_settings=None, on_tms_results=None):
        super().__init__(parent, fg_color="transparent")
        self._ui = UiQueue(self)    # worker threads hand back through this, never through after()
        # The pinned bar at the bottom of the window; see gui.page_shell.
        self._footer = resolve_footer(self, footer)
        self._controller = controller
        self._on_done = on_done
        self._on_custom = on_custom
        self._on_redirect = on_redirect
        # Opens Settings on the new-visit reports tab, with a message.
        self._on_new_visit_settings = on_new_visit_settings
        # Opens Settings on the TMS Results tab (click on the status line).
        self._on_tms_results = on_tms_results

        self._status_var = ctk.StringVar()
        self._running = False
        self._attention_generation = 0

        self._build_ui()

    # ── UI ─────────────────────────────────────────────────

    def _build_ui(self):
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(0, weight=1)

        inner = ctk.CTkFrame(self, fg_color="transparent")
        inner.grid(row=0, column=0)

        # Title
        ctk.CTkLabel(
            inner, text="Welcome to SNBR TMS Reports", font=FONT_TITLE,
        ).pack(pady=(0, 8))

        ctk.CTkLabel(
            inner,
            text="Generate TMS reports from your data files.",
            font=FONT_SUBTITLE,
            text_color=SUBTITLE_COLOR,
        ).pack(pady=(0, 40))

        # Quick Start button
        self._quick_btn = ctk.CTkButton(
            inner,
            text="Quick Start",
            width=420,
            height=BUTTON_HEIGHT + 8,
            corner_radius=CORNER_RADIUS,
            font=FONT_BUTTON,
            fg_color=ACCENT_COLOR,
            hover_color=ACCENT_HOVER,
            command=self._handle_quick_start,
        )
        self._quick_btn.pack(pady=(0, 4))

        ctk.CTkLabel(
            inner,
            text=(
                "Use saved defaults to automatically generate and export\n"
                "all graphs for the most recent visit."
            ),
            font=FONT_SMALL,
            text_color=SUBTITLE_COLOR,
            justify="center",
        ).pack(pady=(0, 28))

        # Custom Workflow button
        self._custom_btn = ctk.CTkButton(
            inner,
            text="Custom Workflow",
            width=420,
            height=BUTTON_HEIGHT + 8,
            corner_radius=CORNER_RADIUS,
            font=FONT_BUTTON,
            fg_color="transparent",
            hover_color=ACCENT_HOVER,
            border_width=2,
            border_color=ACCENT_COLOR,
            text_color=ACCENT_COLOR,
            command=self._on_custom,
        )
        self._custom_btn.pack(pady=(0, 4))

        ctk.CTkLabel(
            inner,
            text="Choose files, participant, and graphs step by step.",
            font=FONT_SMALL,
            text_color=SUBTITLE_COLOR,
            justify="center",
        ).pack(pady=(0, 28))

        # Reports for new visits (the hand-off to SRI)
        self._new_visits_btn = ctk.CTkButton(
            inner,
            text="Prepare Reports for New Visits",
            width=420,
            height=BUTTON_HEIGHT + 8,
            corner_radius=CORNER_RADIUS,
            font=FONT_BUTTON,
            fg_color="transparent",
            hover_color=ACCENT_HOVER,
            border_width=2,
            border_color=ACCENT_COLOR,
            text_color=ACCENT_COLOR,
            command=self._handle_new_visits,
        )
        self._new_visits_btn.pack(pady=(0, 4))

        ctk.CTkLabel(
            inner,
            text=(
                "Export a report for every patient visit SRI has not marked\n"
                "as sent yet. Set it up under Settings > New-visit reports."
            ),
            font=FONT_SMALL,
            text_color=SUBTITLE_COLOR,
            justify="center",
        ).pack(pady=(0, 36))

        # TMS results status line: packed only when something needs attention.
        self._tms_label = ctk.CTkLabel(
            inner, text="", font=FONT_SMALL, text_color=TMS_ATTENTION_AMBER,
            wraplength=500, justify="center",
        )
        if self._on_tms_results is not None:
            self._tms_label.configure(cursor="hand2")
            self._tms_label.bind("<Button-1>", self._open_tms_results)

        # Progress bar (hidden)
        self._progress = ctk.CTkProgressBar(
            inner, mode="indeterminate", width=380,
        )
        self._progress.pack(pady=(0, 4))
        self._progress.pack_forget()

        # Status label
        self._status_label = ctk.CTkLabel(
            inner,
            textvariable=self._status_var,
            font=FONT_SMALL,
            text_color=DISABLED_FG,
            wraplength=500,
        )
        self._status_label.pack()

    # ── Quick Start ────────────────────────────────────────

    def _handle_quick_start(self):
        if self._running:
            return

        # Pre-flight check: are all required defaults saved?
        redirect = self._controller.check_quick_start_readiness()
        if redirect is not None:
            self._on_redirect(redirect)
            return

        self._set_busy(True)
        self._status_var.set("Starting Quick Start...")
        self._status_label.configure(text_color=DISABLED_FG)

        thread = threading.Thread(
            target=self._quick_start_worker,
            daemon=True,
        )
        thread.start()

    def _quick_start_worker(self):
        try:
            self._run_quick_start()
        except Exception:
            tb = traceback.format_exc()
            self._ui.post(self._on_error, f"Quick Start failed:\n{tb}")

    def _run_quick_start(self):
        ctrl = self._controller

        def _status(msg):
            self._ui.post(self._update_status, msg)

        summary = ctrl.run_default_phases(
            from_index=0,
            to_index=len(ctrl.PAGE_NAMES) - 1,
            status_callback=_status,
        )

        self._ui.post(self._on_quick_start_done, summary)

    # ── Reports for new visits ─────────────────────────────

    def _handle_new_visits(self):
        if self._running:
            return
        problems = self._controller.handoff_problems(require_setup=True)
        if problems:
            if self._on_new_visit_settings is not None:
                self._on_new_visit_settings(" ".join(problems))
            else:
                self._on_error(" ".join(problems))
            return

        self._set_busy(True)
        self._status_var.set("Preparing reports for new visits...")
        self._status_label.configure(text_color=DISABLED_FG)
        threading.Thread(target=self._new_visits_worker, daemon=True).start()

    def _new_visits_worker(self):
        try:
            summary = self._controller.prepare_new_visit_reports(
                status_callback=lambda msg: self._ui.post(self._update_status, msg),
            )
        except Exception as exc:
            self._ui.post(self._on_error, f"Preparing reports failed: {type(exc).__name__}: {exc}")
            return
        self._ui.post(self._on_new_visits_done, summary)

    def _on_new_visits_done(self, summary: dict):
        self._set_busy(False)
        made = len(summary["exported"])
        failed = len(summary["failed"])
        self._status_var.set(
            f"New-visit reports: {made} exported"
            + (f", {failed} failed" if failed else "") + "."
        )
        self._status_label.configure(text_color=ERROR_COLOR if failed else SUCCESS_COLOR)
        self._show_new_visits_popup(summary)

    def _show_new_visits_popup(self, s: dict):
        popup = ctk.CTkToplevel(self)
        popup.title("New-Visit Reports")
        popup.geometry("640x560")
        popup.grab_set()
        popup.after(100, popup.focus_force)
        popup.grid_columnconfigure(0, weight=1)
        popup.grid_rowconfigure(1, weight=1)

        ctk.CTkLabel(popup, text="New-Visit Reports", font=FONT_TITLE).grid(
            row=0, column=0, padx=PAD_X, pady=(PAD_Y, 4), sticky="w",
        )
        scroll = ctk.CTkScrollableFrame(popup, fg_color="transparent")
        scroll.grid(row=1, column=0, sticky="nsew", padx=PAD_X, pady=(0, PAD_Y))
        scroll.grid_columnconfigure(0, weight=1)
        row = 0
        for title, lines in new_visit_summary_sections(s):
            row = add_summary_section(scroll, row, title, lines)

        ctk.CTkButton(
            popup, text="OK", width=120, height=BUTTON_HEIGHT,
            corner_radius=CORNER_RADIUS, font=FONT_BUTTON,
            fg_color=ACCENT_COLOR, hover_color=ACCENT_HOVER, command=popup.destroy,
        ).grid(row=2, column=0, pady=(0, PAD_Y))

    # ── UI update callbacks (main thread) ──────────────────

    def _update_status(self, msg: str):
        self._status_var.set(msg)

    def _redirect(self, page_name: str):
        self._set_busy(False)
        self._on_redirect(page_name)

    def _on_quick_start_done(self, summary: dict):
        self._set_busy(False)
        self._status_var.set("Quick Start complete.")
        self._status_label.configure(text_color=SUCCESS_COLOR)
        self._show_summary_popup(summary)

    def _show_summary_popup(self, s: dict):
        """Show a summary pop-up with details of the Quick Start run."""
        popup = ctk.CTkToplevel(self)
        popup.title("Quick Start Summary")
        popup.geometry("560x520")
        popup.resizable(False, False)
        popup.grab_set()
        popup.after(100, popup.focus_force)

        popup.grid_columnconfigure(0, weight=1)
        popup.grid_rowconfigure(1, weight=1)

        ctk.CTkLabel(
            popup, text="Quick Start Summary", font=FONT_TITLE,
        ).grid(row=0, column=0, padx=PAD_X, pady=(PAD_Y, 4), sticky="w")

        # Scrollable content
        scroll = ctk.CTkScrollableFrame(popup, fg_color="transparent")
        scroll.grid(row=1, column=0, sticky="nsew", padx=PAD_X, pady=(0, PAD_Y))
        scroll.grid_columnconfigure(0, weight=1)

        row = 0

        # Participant info
        study_label = f"{s['study']} - " if s["study"] else ""
        pid_text = f"{study_label}ID {s['pid']}  |  {s['date']}"
        cortex_text = ", ".join(s["cortex"]) if s["cortex"] else "N/A"

        participant_lines = [f"ID: {pid_text}", f"Cortex: {cortex_text}"]
        # The "today's visits" mode reports one participant per run; when
        # several were seen today, name them so the others are not forgotten.
        today = s.get("today_visits") or []
        if len(today) > 1:
            participant_lines.append(
                f"Seen today: {', '.join(today)} — this report covers one; "
                "use Custom Workflow for the others."
            )
        row = add_summary_section(scroll, row, "Participant", participant_lines)

        # Paths
        path_lines = []
        if s["mem_dir"]:
            path_lines.append(f"MEM Dir: {s['mem_dir']}")
        if s["csp_dir"]:
            path_lines.append(f"CSP Dir: {s['csp_dir']}")
        if s.get("xlsx_dir"):
            path_lines.append(f"Qtrac Excel Exports Dir: {s['xlsx_dir']}")
        if s["csv_file"]:
            path_lines.append(f"CSV Source: {s['csv_file']}")
        if s["csv_export"]:
            path_lines.append(f"CSV Export: {s['csv_export']}")
        if s["pdf_export"]:
            path_lines.append(f"PDF Export: {s['pdf_export']}")
        row = add_summary_section(scroll, row, "Paths", path_lines)

        # Graphs
        graph_lines = graph_summary_lines(s)
        row = add_summary_section(scroll, row, "Graphs in Report", graph_lines)

        # REDCap Export
        rc = s.get("redcap_summary")
        redcap_lines = []
        if rc:
            rows = rc.get("rows_changed", 0)
            cells = rc.get("cells_changed", 0) + rc.get("cells_filled", 0)
            out = rc.get("output_path", "")
            if rows > 0:
                redcap_lines.append(f"Rows: {rows}, Cells updated: {cells}")
                if out:
                    redcap_lines.append(f"File: {Path(out).name}")
            else:
                redcap_lines.append("No differences found.")
            qc = rc.get("quality_checks", {})
            if qc.get("warnings"):
                for w in qc["warnings"][:3]:
                    redcap_lines.append(f"Warning: {w}")
        else:
            redcap_lines.append("Skipped (no defaults saved or export failed).")
        row = add_summary_section(scroll, row, "REDCap Export", redcap_lines)

        # Sync
        sync_lines = []
        if s["sync_pairs"]:
            for i, pair in enumerate(s["sync_pairs"], 1):
                sync_lines.append(f"Pair {i}: {pair.source} -> {pair.destination}")
            sr = s["sync_result"]
            if sr:
                sync_lines.append(
                    f"Result: {sr.files_copied} copied, "
                    f"{sr.files_skipped} skipped, "
                    f"{sr.files_failed} failed, "
                    f"{sr.bytes_copied:,} bytes in {sr.duration_seconds:.1f}s"
                )
                if sr.errors:
                    for err in sr.errors[:5]:
                        sync_lines.append(f"Error: {err}")
        else:
            sync_lines.append("No sync pairs configured.")
        row = add_summary_section(scroll, row, "Backup & Sync", sync_lines)

        # TMS results: what the send after the exports did (green / amber / red).
        row = self._add_tms_summary(scroll, row, s)

        # Steps the user turned off. Listed so a missing output reads as a
        # setting rather than as a failure.
        if s.get("skipped_steps"):
            row = add_summary_section(
                scroll, row, "Skipped by Choice", list(s["skipped_steps"]),
            )

        # OK button
        ctk.CTkButton(
            popup,
            text="OK",
            width=120,
            height=BUTTON_HEIGHT,
            corner_radius=CORNER_RADIUS,
            font=FONT_BUTTON,
            fg_color=ACCENT_COLOR,
            hover_color=ACCENT_HOVER,
            command=lambda: self._close_summary(popup),
        ).grid(row=2, column=0, pady=(0, PAD_Y))

    @staticmethod
    def _add_tms_summary(scroll, row: int, s: dict) -> int:
        """One coloured section for the TMS results send; nothing when there was no send step."""
        shown = tms_support.summary_lines(s.get("tms_send"), s.get("tms_send_note", ""))
        if shown is None:
            return row
        level, lines = shown
        color = {"ok": SUCCESS_COLOR, "error": ERROR_COLOR}.get(level, TMS_ATTENTION_AMBER)
        ctk.CTkLabel(
            scroll, text=tms_support.SUMMARY_SECTION, font=FONT_HEADING, anchor="w",
        ).grid(row=row, column=0, sticky="w", pady=(PAD_Y, 2))
        row += 1
        for index, line in enumerate(lines):
            ctk.CTkLabel(
                scroll, text=line, font=FONT_SMALL, anchor="w", wraplength=480, justify="left",
                text_color=color if index == 0 else None,
            ).grid(row=row, column=0, sticky="w", padx=(12, 0), pady=1)
            row += 1
        return row

    def _close_summary(self, popup):
        popup.destroy()
        self._on_done()

    def _on_error(self, msg: str):
        self._set_busy(False)
        self._status_var.set(msg)
        self._status_label.configure(text_color=ERROR_COLOR)

    def _set_busy(self, busy: bool):
        self._running = busy
        if busy:
            self._progress.pack(pady=(0, 4), before=self._status_label)
            self._progress.start()
            self._quick_btn.configure(state="disabled")
            self._custom_btn.configure(state="disabled")
            self._new_visits_btn.configure(state="disabled")
        else:
            self._progress.stop()
            self._progress.pack_forget()
            self._quick_btn.configure(state="normal")
            self._custom_btn.configure(state="normal")
            self._new_visits_btn.configure(state="normal")

    # ── Refresh ────────────────────────────────────────────

    def refresh(self):
        self._status_var.set("")
        self._status_label.configure(text_color=DISABLED_FG)
        self._start_attention_check()

    # ── TMS results status line ────────────────────────────

    def _open_tms_results(self, _event=None):
        if self._on_tms_results is not None:
            self._on_tms_results()

    def _start_attention_check(self):
        """Look for a TMS results problem off the Tk thread (it lists the OneDrive folders)."""
        self._attention_generation += 1
        generation = self._attention_generation
        self._show_attention(generation, None)  # never leave an old line up while we look
        threading.Thread(
            target=self._attention_worker, args=(generation,), daemon=True,
        ).start()

    def _attention_worker(self, generation: int):
        neutral = False
        try:
            settings = self._controller.tms_settings()
            line = self._controller.tms_attention_line(settings)
            neutral = not settings.configured    # "not set up" is information, not a warning
        except Exception:
            line = None  # a status line must never get in the way of starting the app
        self._ui.post(self._show_attention, generation, line, neutral)

    def _show_attention(self, generation: int, line, neutral: bool = False):
        """*neutral*: the line is a plain note (TMS results are not set up on this computer), so it is
        drawn in the quiet text colour; a real problem (visits waiting for days) stays amber."""
        if generation != self._attention_generation:
            return
        if line:
            self._tms_label.configure(
                text=line, text_color=SUBTITLE_COLOR if neutral else TMS_ATTENTION_AMBER)
            if not self._tms_label.winfo_manager():
                self._tms_label.pack(pady=(0, 8), before=self._status_label)
        else:
            self._tms_label.pack_forget()
            self._tms_label.configure(text="")
