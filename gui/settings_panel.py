"""Settings page — the Quick Start defaults (read-only), the new-visit reports tab, TMS Results and Folders."""

from __future__ import annotations

import customtkinter as ctk

from core.user_settings import (
    KEY_MEM_DIR, KEY_CSP_DIR, KEY_CMAP_DIR, KEY_CSV_FILE, KEY_XLSX_DIR,
    KEY_EXPORT_CSV, KEY_EXPORT_PDF, KEY_SYNC_PAIRS,
    KEY_REDCAP_DATA_DIR, KEY_REDCAP_DICT_DIR,
    KEY_REDCAP_TEMPLATE_DIR, KEY_REDCAP_EXPORT_DIR,
)
from gui.theme import (
    FONT_TITLE, FONT_BODY, FONT_SMALL, FONT_SUBTITLE, FONT_BUTTON,
    ACCENT_COLOR, ACCENT_HOVER, ERROR_COLOR,
    SUBTITLE_COLOR,
    PAD_X, PAD_Y, SECTION_PAD_Y, BUTTON_HEIGHT, CORNER_RADIUS,
)
from gui.folders_panel import FoldersTab
from gui.new_visit_settings import NewVisitSettingsTab
from gui.page_shell import resolve_footer
from gui.tms_results_tab import TmsResultsTab
from gui.widgets import add_summary_section


class SettingsPanel(ctk.CTkFrame):
    """Settings: a read-only Quick Start tab, the editable new-visit reports tab, TMS Results and Folders."""

    TAB_QUICK_START = "Quick Start defaults"
    TAB_NEW_VISITS = "New-visit reports"
    TAB_TMS_RESULTS = "TMS Results"
    TAB_FOLDERS = "Folders"

    def __init__(self, parent, controller, on_back, footer=None):
        super().__init__(parent, fg_color="transparent")
        # The pinned bar at the bottom of the window; see gui.page_shell.
        self._footer = resolve_footer(self, footer)
        self._controller = controller
        self._on_back = on_back

        self._build_ui()

    # ── UI ─────────────────────────────────────────────────

    def _build_ui(self):
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)  # the tabs expand

        # Title
        ctk.CTkLabel(
            self, text="Settings", font=FONT_TITLE, anchor="w",
        ).grid(row=0, column=0, sticky="w", padx=PAD_X, pady=(SECTION_PAD_Y, 4))

        self._tabs = ctk.CTkTabview(self, corner_radius=CORNER_RADIUS)
        self._tabs.grid(row=1, column=0, sticky="nsew", padx=PAD_X, pady=(0, PAD_Y))
        quick = self._tabs.add(self.TAB_QUICK_START)
        new_visits = self._tabs.add(self.TAB_NEW_VISITS)
        tms_results = self._tabs.add(self.TAB_TMS_RESULTS)
        folders = self._tabs.add(self.TAB_FOLDERS)

        quick.grid_columnconfigure(0, weight=1)
        quick.grid_rowconfigure(1, weight=1)  # scrollable area expands
        ctk.CTkLabel(
            quick,
            text=(
                "These are the current default settings for Quick Start.\n"
                "Change the folders on the Folders tab; for the other defaults, run a "
                "Custom Workflow and save new defaults."
            ),
            font=FONT_SUBTITLE,
            text_color=SUBTITLE_COLOR,
            anchor="w",
            justify="left",
        ).grid(row=0, column=0, sticky="w", pady=(0, PAD_Y))

        # Scrollable content area
        self._scroll = ctk.CTkScrollableFrame(quick, fg_color="transparent")
        self._scroll.grid(row=1, column=0, sticky="nsew")
        self._scroll.grid_columnconfigure(0, weight=1)

        new_visits.grid_columnconfigure(0, weight=1)
        new_visits.grid_rowconfigure(0, weight=1)
        self._new_visits = NewVisitSettingsTab(
            new_visits, self._controller, on_folders_saved=self._handoff_folders_saved)
        self._new_visits.grid(row=0, column=0, sticky="nsew")

        tms_results.grid_columnconfigure(0, weight=1)
        tms_results.grid_rowconfigure(0, weight=1)
        self._tms_results = TmsResultsTab(tms_results, self._controller)
        self._tms_results.grid(row=0, column=0, sticky="nsew")

        folders.grid_columnconfigure(0, weight=1)
        folders.grid_rowconfigure(0, weight=1)
        self._folders = FoldersTab(folders, self._controller, on_changed=self._folder_changed)
        self._folders.grid(row=0, column=0, sticky="nsew")

        # Navigation (pinned; see gui.page_shell)
        nav = ctk.CTkFrame(self._footer, fg_color="transparent")
        nav.grid(row=2, column=0, sticky="ew", padx=PAD_X, pady=(PAD_Y, PAD_Y))
        nav.grid_columnconfigure(1, weight=1)

        ctk.CTkButton(
            nav, text="Back", width=100, height=BUTTON_HEIGHT,
            corner_radius=CORNER_RADIUS, font=FONT_BUTTON,
            fg_color=ACCENT_COLOR, hover_color=ACCENT_HOVER,
            command=self._on_back,
        ).grid(row=0, column=0, sticky="w")

        ctk.CTkButton(
            nav, text="Clear All Defaults", width=160, height=BUTTON_HEIGHT,
            corner_radius=CORNER_RADIUS, font=FONT_BUTTON,
            fg_color=ERROR_COLOR, hover_color="#C0392B",
            command=self._confirm_clear_defaults,
        ).grid(row=0, column=2, sticky="e")

    # ── Refresh ────────────────────────────────────────────

    def select_tab(self, name: str, message: str = "") -> None:
        """Bring *name* to the front, optionally with a message on the new-visit tab."""
        self._tabs.set(name)
        if message and name == self.TAB_NEW_VISITS:
            self._new_visits.show_message(message, warn=True)

    def refresh(self):
        """Rebuild both tabs from the current saved defaults."""
        self._new_visits.refresh()
        self._tms_results.refresh()
        self._folders.refresh()
        self._refresh_summary()

    def _handoff_folders_saved(self):
        """The new-visit tab saved the hand-off folders: the Folders tab shows the saved values."""
        self._folders.refresh_slugs(("handoff_export", "handoff_import", "handoff_reports"))

    def _folder_changed(self, slug: str):
        """A folder was saved or cleared on the Folders tab: the other tabs follow."""
        if slug.startswith("handoff_"):
            self._new_visits.reload_folders()
        self._refresh_summary()

    def _refresh_summary(self):
        """Rebuild the read-only Quick Start summary from the saved defaults."""
        # Clear existing content
        for widget in self._scroll.winfo_children():
            widget.destroy()

        defaults = self._controller.get_saved_defaults()
        row = 0

        # Participant
        row = add_summary_section(self._scroll, row, "Participant", [
            "Most recent visit (auto-selected)",
        ])

        # Cortex
        row = add_summary_section(self._scroll, row, "Cortex", [
            "Both hemispheres when available",
        ])

        # Data Import
        row = add_summary_section(self._scroll, row, "Data Import", [
            self._controller.get_data_mode_label(),
        ])

        # Steps Quick Start no longer runs
        skipped = self._controller.skipped_step_labels()
        row = add_summary_section(self._scroll, row, "Skipped in Quick Start", (
            skipped or ["Nothing skipped — every optional step runs."]
        ))

        # Import Paths
        def _fmt(value):
            if isinstance(value, (list, tuple)):
                value = "; ".join(str(p) for p in value if str(p).strip())
            return value or "(not set)"

        import_lines = [
            f"MEM Dir: {_fmt(defaults.get(KEY_MEM_DIR))}",
            f"Qtrac Excel Exports Dir: {_fmt(defaults.get(KEY_XLSX_DIR))}",
            f"CSP Dir: {_fmt(defaults.get(KEY_CSP_DIR))}",
            f"CMAP Dir: {_fmt(defaults.get(KEY_CMAP_DIR))}",
            f"Archive CSV (full data frame): {_fmt(defaults.get(KEY_CSV_FILE))}",
        ]
        row = add_summary_section(self._scroll, row, "Import Paths", import_lines)

        # Export Paths
        export_lines = [
            f"CSV Export: {defaults.get(KEY_EXPORT_CSV) or '(not set)'}",
            f"PDF Export: {defaults.get(KEY_EXPORT_PDF) or '(not set)'}",
        ]
        row = add_summary_section(self._scroll, row, "Export Paths", export_lines)

        # REDCap Export Paths
        redcap_lines = [
            f"Data Dir: {defaults.get(KEY_REDCAP_DATA_DIR) or '(not set)'}",
            f"Dictionary Dir: {defaults.get(KEY_REDCAP_DICT_DIR) or '(not set)'}",
            f"Template Dir: {defaults.get(KEY_REDCAP_TEMPLATE_DIR) or '(not set)'}",
            f"Export Dir: {defaults.get(KEY_REDCAP_EXPORT_DIR) or '(not set)'}",
        ]
        row = add_summary_section(self._scroll, row, "REDCap Export", redcap_lines)

        # Graphs
        from gui.visualization_panel import GRAPH_REGISTRY
        saved_graphs = self._controller.get_selected_graphs_default()
        if saved_graphs:
            labels = {entry.key: entry.label for entry in GRAPH_REGISTRY}
            graph_lines = [
                f"{i+1}. {labels[key]}" for i, key in enumerate(saved_graphs)
            ]
            graph_lines.append(
                f"Total: {len(saved_graphs)} graphs (saved selection; any the "
                "participant has no data for are skipped)"
            )
        else:
            graph_lines = [
                f"{i+1}. {entry.label}" for i, entry in enumerate(GRAPH_REGISTRY)
            ]
            graph_lines.append(f"Total: {len(GRAPH_REGISTRY)} graphs (all available)")
        graph_lines.append(
            "Individual pulses from the Qtrac Excel exports on the profile graphs: "
            + ("on" if self._controller.get_pulse_variability_default() else "off")
        )
        row = add_summary_section(self._scroll, row, "Graphs in Report", graph_lines)

        # Sync Pairs
        sync_pairs = defaults.get(KEY_SYNC_PAIRS, [])
        if sync_pairs:
            sync_lines = [
                f"Pair {i+1}: {p.get('source', '')} -> {p.get('destination', '')}"
                for i, p in enumerate(sync_pairs)
            ]
        else:
            sync_lines = ["No sync pairs configured."]
        row = add_summary_section(self._scroll, row, "Backup & Sync", sync_lines)

    # ── Clear defaults ────────────────────────────────────

    def _confirm_clear_defaults(self):
        """Show a confirmation dialog before clearing all saved defaults."""
        popup = ctk.CTkToplevel(self)
        popup.title("Clear All Defaults")
        popup.geometry("400x160")
        popup.resizable(False, False)
        popup.grab_set()
        popup.after(100, popup.focus_force)

        popup.grid_columnconfigure(0, weight=1)
        popup.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            popup,
            text="Are you sure you want to clear all saved defaults?",
            font=FONT_BODY,
            wraplength=360,
        ).grid(row=0, column=0, columnspan=2, padx=PAD_X, pady=(PAD_Y, 4))

        ctk.CTkLabel(
            popup,
            text="This cannot be undone.",
            font=FONT_SMALL,
            text_color=ERROR_COLOR,
        ).grid(row=1, column=0, columnspan=2, padx=PAD_X, pady=(0, PAD_Y))

        ctk.CTkButton(
            popup, text="Cancel", width=120, height=BUTTON_HEIGHT,
            corner_radius=CORNER_RADIUS, font=FONT_BUTTON,
            fg_color="transparent", border_width=2,
            border_color=ACCENT_COLOR, text_color=ACCENT_COLOR,
            hover_color=("gray90", "gray25"),
            command=popup.destroy,
        ).grid(row=2, column=0, padx=(PAD_X, 4), pady=(0, PAD_Y), sticky="e")

        ctk.CTkButton(
            popup, text="Clear All", width=120, height=BUTTON_HEIGHT,
            corner_radius=CORNER_RADIUS, font=FONT_BUTTON,
            fg_color=ERROR_COLOR, hover_color="#C0392B",
            command=lambda: self._do_clear(popup),
        ).grid(row=2, column=1, padx=(4, PAD_X), pady=(0, PAD_Y), sticky="w")

    def _do_clear(self, popup):
        popup.destroy()
        self._controller.clear_all_defaults()
        self.refresh()

    # ── Helpers ────────────────────────────────────────────

