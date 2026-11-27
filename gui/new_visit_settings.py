"""Settings > New-visit reports: the hand-off to SRI.

What "Prepare reports for new visits" on the Welcome page needs: the two list
folders (this app writes ``exported_by_lab.jsonl`` into one and reads SRI's
``sent_by_sri.jsonl`` from the other), the folder the reports go to, and the
graphs a report carries -- chosen apart for a participant's first visit and
for a follow-up, since a single visit has nothing to draw over time.

The tab also sets the list up (once: every visit already in the data then
counts as sent) and shows the list as both sides last wrote it.

Talks to the backend only through the controller; the set-up runs on a
background thread and comes back with ``after``.
"""

from __future__ import annotations

import threading
from tkinter import filedialog

import customtkinter as ctk

from gui.ui_queue import UiQueue
from gui.theme import (
    ACCENT_COLOR, ACCENT_HOVER, BUTTON_HEIGHT, CORNER_RADIUS, DISABLED_FG, ENTRY_HEIGHT,
    ERROR_COLOR, FONT_BODY, FONT_BUTTON, FONT_HEADING, FONT_SMALL, PAD_X, PAD_Y,
    SUBTITLE_COLOR, SUCCESS_COLOR,
)
from gui.visualization_panel import GRAPH_REGISTRY

# Menu slugs, as handoff.visits names them (the controller's keys).
ONE_VISIT = "one_visit"
MULTI_VISIT = "multi_visit"
_MENU_TABS = (
    (ONE_VISIT, "Patients with one visit"),
    (MULTI_VISIT, "Patients with two or more visits"),
)

_FOLDERS = (
    ("list_export_dir", "This app writes its list to",
     "Folder for exported_by_lab.jsonl, which the dispatch app reads."),
    ("list_import_dir", "This app reads SRI's list from",
     "Folder holding sent_by_sri.jsonl, which the dispatch app writes."),
    ("reports_dir", "Export new-visit reports to",
     "The dispatch app's exported reports folder: one report_<Study>_<ID>_<date>.pdf per visit."),
)

_WARN_COLOR = "#B7791F"
_GRAPH_COLUMNS = 3
_MAX_ROWS_SHOWN = 200


class NewVisitSettingsTab(ctk.CTkFrame):
    """The second tab of the Settings page."""

    def __init__(self, parent, controller, on_folders_saved=None):
        super().__init__(parent, fg_color="transparent")
        self._ui = UiQueue(self)    # worker threads hand back through this, never through after()
        self._controller = controller
        # Called after the three folders were saved here, so the Folders tab shows them (and a later
        # Save there cannot put an older value back).
        self._on_folders_saved = on_folders_saved
        self._busy = False
        self._path_vars: dict[str, ctk.StringVar] = {}
        self._graph_vars: dict[str, dict[str, ctk.BooleanVar]] = {}
        self._build_ui()

    # ── UI ─────────────────────────────────────────────────

    def _build_ui(self):
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(0, weight=1)

        self._body = ctk.CTkScrollableFrame(self, fg_color="transparent")
        self._body.grid(row=0, column=0, sticky="nsew")
        self._body.grid_columnconfigure(1, weight=1)
        row = 0

        ctk.CTkLabel(
            self._body,
            text=(
                "\"Prepare reports for new visits\" on the Welcome page exports a report for "
                "every patient visit whose report SRI has not marked as sent. The data is the "
                "saved archive CSV plus any newer recordings from the saved import folders "
                "(Import Settings page), or a full parse when no archive CSV is found. "
                "Controls get no report."
            ),
            font=FONT_SMALL, text_color=SUBTITLE_COLOR, anchor="w", justify="left",
            wraplength=900,
        ).grid(row=row, column=0, columnspan=3, sticky="w", pady=(0, PAD_Y))
        row += 1

        row = self._heading(row, "Folders")
        for key, label, hint in _FOLDERS:
            ctk.CTkLabel(self._body, text=label, font=FONT_BODY, anchor="w").grid(
                row=row, column=0, sticky="w", padx=(0, PAD_Y), pady=(4, 0),
            )
            var = ctk.StringVar()
            self._path_vars[key] = var
            ctk.CTkEntry(
                self._body, textvariable=var, height=ENTRY_HEIGHT,
                corner_radius=CORNER_RADIUS, font=FONT_BODY,
            ).grid(row=row, column=1, sticky="ew", pady=(4, 0))
            ctk.CTkButton(
                self._body, text="Browse", width=90, height=ENTRY_HEIGHT - 6,
                font=FONT_SMALL, fg_color="transparent", border_width=1,
                command=lambda k=key: self._browse(k),
            ).grid(row=row, column=2, padx=(6, 0), pady=(4, 0))
            row += 1
            ctk.CTkLabel(
                self._body, text=hint, font=FONT_SMALL, text_color=SUBTITLE_COLOR,
                anchor="w",
            ).grid(row=row, column=1, columnspan=2, sticky="w")
            row += 1

        row = self._heading(row, "Graphs in each report")
        ctk.CTkLabel(
            self._body,
            text=(
                "A graph the visit has no data for is left out of that report. The menu is "
                "chosen by the participant's visits up to and including the one reported."
            ),
            font=FONT_SMALL, text_color=SUBTITLE_COLOR, anchor="w", justify="left",
            wraplength=900,
        ).grid(row=row, column=0, columnspan=3, sticky="w")
        row += 1
        self._menus = ctk.CTkTabview(self._body, corner_radius=CORNER_RADIUS, height=420)
        self._menus.grid(row=row, column=0, columnspan=3, sticky="ew", pady=(4, 0))
        for menu, title in _MENU_TABS:
            self._build_graph_menu(self._menus.add(title), menu)
        row += 1

        row = self._heading(row, "The list")
        self._list_frame = ctk.CTkFrame(self._body, fg_color="transparent")
        self._list_frame.grid(row=row, column=0, columnspan=3, sticky="ew")
        self._list_frame.grid_columnconfigure(3, weight=1)

        bar = ctk.CTkFrame(self, fg_color="transparent")
        bar.grid(row=1, column=0, sticky="ew", pady=(PAD_Y, 0))
        bar.grid_columnconfigure(3, weight=1)
        self._save_btn = ctk.CTkButton(
            bar, text="Save settings", width=140, height=BUTTON_HEIGHT, font=FONT_BUTTON,
            fg_color=ACCENT_COLOR, hover_color=ACCENT_HOVER, command=self._on_save,
        )
        self._save_btn.grid(row=0, column=0, sticky="w")
        self._setup_btn = ctk.CTkButton(
            bar, text="Set up the list", width=150, height=BUTTON_HEIGHT, font=FONT_BUTTON,
            fg_color="transparent", border_width=2, border_color=ACCENT_COLOR,
            text_color=ACCENT_COLOR, hover_color=("gray90", "gray25"),
            command=self._on_setup,
        )
        self._setup_btn.grid(row=0, column=1, padx=(8, 0))
        self._refresh_btn = ctk.CTkButton(
            bar, text="Refresh list", width=110, height=BUTTON_HEIGHT, font=FONT_SMALL,
            fg_color="transparent", border_width=1, command=self._render_list,
        )
        self._refresh_btn.grid(row=0, column=2, padx=(8, 0))
        self._message = ctk.CTkLabel(
            bar, text="", font=FONT_SMALL, anchor="w", justify="left", wraplength=560,
        )
        self._message.grid(row=0, column=3, sticky="w", padx=(PAD_Y, 0))
        self._progress = ctk.CTkProgressBar(bar, mode="indeterminate")
        self._progress.grid(row=1, column=0, columnspan=4, sticky="ew", pady=(6, 0))
        self._progress.grid_remove()

    def _heading(self, row: int, text: str) -> int:
        ctk.CTkLabel(self._body, text=text, font=FONT_HEADING, anchor="w").grid(
            row=row, column=0, columnspan=3, sticky="w", pady=(PAD_Y, 4),
        )
        return row + 1

    def _build_graph_menu(self, tab, menu: str):
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(1, weight=1)
        bar = ctk.CTkFrame(tab, fg_color="transparent")
        bar.grid(row=0, column=0, sticky="ew")
        for text, command in (
            ("Tick all", lambda: self._tick_menu(menu, True)),
            ("Untick all", lambda: self._tick_menu(menu, False)),
            ("Use defaults", lambda: self._set_menu(menu, self._controller.default_handoff_graphs(menu))),
        ):
            ctk.CTkButton(
                bar, text=text, width=100, height=28, font=FONT_SMALL,
                fg_color="transparent", border_width=1, command=command,
            ).pack(side="left", padx=(0, 6))

        scroll = ctk.CTkScrollableFrame(tab, fg_color="transparent", height=330)
        scroll.grid(row=1, column=0, sticky="nsew", pady=(6, 0))
        for col in range(_GRAPH_COLUMNS):
            scroll.grid_columnconfigure(col, weight=1)
        variables: dict[str, ctk.BooleanVar] = {}
        groups: dict[str, list] = {}
        for entry in GRAPH_REGISTRY:
            groups.setdefault(entry.group, []).append(entry)
        row = 0
        for group, entries in groups.items():
            ctk.CTkLabel(scroll, text=group, font=FONT_BODY, anchor="w").grid(
                row=row, column=0, columnspan=_GRAPH_COLUMNS, sticky="w", pady=(6, 2),
            )
            row += 1
            for index, entry in enumerate(entries):
                var = ctk.BooleanVar(value=False)
                variables[entry.key] = var
                ctk.CTkCheckBox(
                    scroll, text=entry.label, variable=var, font=FONT_SMALL,
                    checkbox_width=18, checkbox_height=18,
                ).grid(
                    row=row + index // _GRAPH_COLUMNS, column=index % _GRAPH_COLUMNS,
                    sticky="w", padx=(12, 0), pady=1,
                )
            row += (len(entries) + _GRAPH_COLUMNS - 1) // _GRAPH_COLUMNS
        self._graph_vars[menu] = variables

    # ── State ──────────────────────────────────────────────

    def refresh(self):
        """Fill the fields from the saved settings and redraw the list."""
        settings = self._controller.get_handoff_settings()
        for key, var in self._path_vars.items():
            var.set(settings.get(key, ""))
        for menu, _ in _MENU_TABS:
            self._set_menu(menu, settings.get(menu, []))
        self._render_list()

    def reload_folders(self):
        """Show the three saved folders again (they were changed on the Folders tab); graph ticks stay."""
        settings = self._controller.get_handoff_settings()
        for key, var in self._path_vars.items():
            var.set(settings.get(key, ""))
        self._render_list()

    def show_message(self, text: str, error: bool = False, warn: bool = False):
        color = ERROR_COLOR if error else (_WARN_COLOR if warn else SUCCESS_COLOR)
        self._message.configure(text=text, text_color=color)

    def _tick_menu(self, menu: str, value: bool):
        for var in self._graph_vars[menu].values():
            var.set(value)

    def _set_menu(self, menu: str, keys: list[str]):
        wanted = set(keys)
        for key, var in self._graph_vars[menu].items():
            var.set(key in wanted)

    def _menu_keys(self, menu: str) -> list[str]:
        variables = self._graph_vars[menu]
        return [e.key for e in GRAPH_REGISTRY if variables[e.key].get()]

    def _browse(self, key: str):
        current = self._path_vars[key].get().strip()
        chosen = filedialog.askdirectory(initialdir=current or None)
        if chosen:
            self._path_vars[key].set(chosen)

    def _render_list(self):
        for widget in self._list_frame.winfo_children():
            widget.destroy()
        overview = self._controller.handoff_overview()

        def line(text, row, color=None):
            kwargs = {"text_color": color} if color else {}
            ctk.CTkLabel(
                self._list_frame, text=text, font=FONT_SMALL, anchor="w", justify="left",
                wraplength=900, **kwargs,
            ).grid(row=row, column=0, columnspan=5, sticky="w", pady=1)
            return row + 1

        row = 0
        if overview["error"]:
            line(overview["error"], row, _WARN_COLOR)
            self._setup_btn.configure(state="normal", text="Set up the list")
            return
        setup = overview["setup"]
        if setup is None:
            row = line(
                "Not set up yet. \"Set up the list\" records every visit now in the data as "
                "already sent; only visits recorded after that get a new-visit report.",
                row, _WARN_COLOR,
            )
            self._setup_btn.configure(state="normal", text="Set up the list")
        else:
            row = line(
                f"Set up on {setup.at[:16].replace('T', ' ')} by {setup.user} on "
                f"{setup.machine}: {setup.visits} visit(s) counted as already sent.", row,
            )
            self._setup_btn.configure(state="disabled", text="List set up")
        counts = overview["counts"]
        if counts:
            row = line(
                f"{counts.get('exported', 0)} waiting at SRI, {counts.get('sent', 0)} sent, "
                f"{counts.get('closed', 0)} closed by SRI, {counts.get('skipped', 0)} without "
                f"a report (controls, no subject type).", row,
            )
        if not overview["sri_files"]:
            row = line("SRI has not written its list yet (no sent_by_sri.jsonl found).", row,
                       DISABLED_FG)
        if overview["bad_lines"]:
            row = line(f"{overview['bad_lines']} unreadable line(s) in the list were skipped.",
                       row, _WARN_COLOR)
        rows = overview["rows"]
        if not rows:
            return
        for col, text in enumerate(("Visit", "Status", "Exported", "Sent", "File")):
            ctk.CTkLabel(self._list_frame, text=text, font=FONT_BODY, anchor="w").grid(
                row=row, column=col, sticky="w", padx=(0, PAD_X // 2), pady=(6, 2),
            )
        row += 1
        for item in rows[:_MAX_ROWS_SHOWN]:
            color = SUCCESS_COLOR if item["status"] == "sent" else None
            for col, key in enumerate(("visit", "status", "exported", "sent", "file")):
                kwargs = {"text_color": color} if (color and key == "status") else {}
                ctk.CTkLabel(
                    self._list_frame, text=item[key], font=FONT_SMALL, anchor="w", **kwargs,
                ).grid(row=row, column=col, sticky="w", padx=(0, PAD_X // 2), pady=0)
            row += 1
        if len(rows) > _MAX_ROWS_SHOWN:
            line(f"... and {len(rows) - _MAX_ROWS_SHOWN} older visit(s).", row, DISABLED_FG)

    # ── Actions ────────────────────────────────────────────

    def _save(self) -> bool:
        problems = self._controller.save_handoff_settings(
            list_export_dir=self._path_vars["list_export_dir"].get(),
            list_import_dir=self._path_vars["list_import_dir"].get(),
            reports_dir=self._path_vars["reports_dir"].get(),
            graphs_one_visit=self._menu_keys(ONE_VISIT),
            graphs_multi_visit=self._menu_keys(MULTI_VISIT),
        )
        if problems:
            self.show_message("\n".join(problems), error=True)
            return False
        if self._on_folders_saved is not None:
            self._on_folders_saved()
        return True

    def _on_save(self):
        if self._busy:
            return
        if self._save():
            self.show_message("Saved.")
            self._render_list()

    def _on_setup(self):
        if self._busy or not self._save():
            return
        problems = self._controller.handoff_problems(require_setup=False)
        if problems:
            self.show_message("\n".join(problems), error=True)
            return
        self._confirm_setup()

    def _confirm_setup(self):
        popup = ctk.CTkToplevel(self)
        popup.title("Set up the list")
        popup.geometry("520x220")
        popup.resizable(False, False)
        popup.grab_set()
        popup.after(100, popup.focus_force)
        popup.grid_columnconfigure((0, 1), weight=1)
        ctk.CTkLabel(
            popup,
            text=(
                "Every visit in the data now -- the archive CSV plus any newer recordings -- "
                "will be recorded as already sent, so no report is made for it. Only visits "
                "recorded after this get a new-visit report.\n\nThis is done once per list."
            ),
            font=FONT_BODY, wraplength=480, justify="left",
        ).grid(row=0, column=0, columnspan=2, padx=PAD_X // 2, pady=(PAD_Y, PAD_Y))

        def go():
            popup.destroy()
            self._start_setup()

        ctk.CTkButton(
            popup, text="Cancel", width=120, height=BUTTON_HEIGHT, font=FONT_BUTTON,
            fg_color="transparent", border_width=2, border_color=ACCENT_COLOR,
            text_color=ACCENT_COLOR, hover_color=("gray90", "gray25"), command=popup.destroy,
        ).grid(row=1, column=0, sticky="e", padx=(0, 4), pady=(0, PAD_Y))
        ctk.CTkButton(
            popup, text="Set up", width=120, height=BUTTON_HEIGHT, font=FONT_BUTTON,
            fg_color=ACCENT_COLOR, hover_color=ACCENT_HOVER, command=go,
        ).grid(row=1, column=1, sticky="w", padx=(4, 0), pady=(0, PAD_Y))

    def _start_setup(self):
        self._set_busy(True)
        self.show_message("Loading the data...", warn=True)

        def status(msg):
            self._ui.post(self.show_message, msg, False, True)

        def work():
            try:
                result = self._controller.setup_handoff_list(status_callback=status)
            except Exception as exc:
                # Passed to post() as an argument: a lambda reading ``exc``
                # later would find it unbound once this block ends.
                self._ui.post(self._on_setup_failed, exc)
                return
            self._ui.post(self._on_setup_done, result)

        threading.Thread(target=work, daemon=True).start()

    def _on_setup_done(self, result: dict):
        self._set_busy(False)
        self.show_message(
            f"List set up: {result['visits']} visit(s) recorded as already sent "
            f"(latest {result['latest'] or 'n/a'})."
        )
        self._render_list()

    def _on_setup_failed(self, exc: Exception):
        self._set_busy(False)
        self.show_message(f"Set-up failed - {type(exc).__name__}: {exc}", error=True)
        self._render_list()

    def _set_busy(self, busy: bool):
        self._busy = busy
        state = "disabled" if busy else "normal"
        for button in (self._save_btn, self._setup_btn, self._refresh_btn):
            button.configure(state=state)
        if busy:
            self._progress.grid()
            self._progress.start()
        else:
            self._progress.stop()
            self._progress.grid_remove()
