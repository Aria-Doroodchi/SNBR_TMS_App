"""Page 6 — final page with options to restart or close."""

import customtkinter as ctk

from gui.theme import (
    FONT_TITLE, FONT_SUBTITLE, FONT_BUTTON,
    ACCENT_COLOR, ACCENT_HOVER, SUBTITLE_COLOR,
    BUTTON_HEIGHT, CORNER_RADIUS,
)
from gui.page_shell import resolve_footer
from gui.send_result_box import SendResultBox
from gui import tms_support


class FinishPanel(ctk.CTkFrame):
    """Final page — restart with same data or close the app."""

    def __init__(self, parent, controller, on_restart, on_back, footer=None):
        super().__init__(parent, fg_color="transparent")
        # The pinned bar at the bottom of the window; see gui.page_shell.
        self._footer = resolve_footer(self, footer)
        self._controller = controller
        self._on_restart = on_restart
        self._on_back = on_back

        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(0, weight=1)

        inner = ctk.CTkFrame(self, fg_color="transparent")
        inner.grid(row=0, column=0)

        ctk.CTkLabel(
            inner, text="All Done", font=FONT_TITLE,
        ).pack(pady=(0, 8))

        ctk.CTkLabel(
            inner,
            text="Your exports are complete. What would you like to do next?",
            font=FONT_SUBTITLE,
            text_color=SUBTITLE_COLOR,
        ).pack(pady=(0, 20))

        # What the last "Send TMS results to the clinic" did; packed only when there is one.
        self._send_box = SendResultBox(
            inner, open_log=self._open_log_folder, wraplength=520, on_visible=self._place_send_box,
        )

        self._restart_btn = ctk.CTkButton(
            inner,
            text="Create more graphs using the same data frame",
            width=380,
            height=BUTTON_HEIGHT + 4,
            corner_radius=CORNER_RADIUS,
            font=FONT_BUTTON,
            fg_color=ACCENT_COLOR,
            hover_color=ACCENT_HOVER,
            command=self._on_restart,
        )
        self._restart_btn.pack(pady=(0, 12))

        ctk.CTkButton(
            inner,
            text="Close SNBR TMS Reports app",
            width=380,
            height=BUTTON_HEIGHT + 4,
            corner_radius=CORNER_RADIUS,
            font=FONT_BUTTON,
            fg_color="#E74C3C",
            hover_color="#C0392B",
            command=self._close_app,
        ).pack(pady=(0, 20))

        ctk.CTkButton(
            inner,
            text="Back",
            width=100,
            height=BUTTON_HEIGHT,
            corner_radius=CORNER_RADIUS,
            font=FONT_BUTTON,
            fg_color=ACCENT_COLOR,
            hover_color=ACCENT_HOVER,
            command=self._on_back,
        ).pack(anchor="w")

    def refresh(self):
        """Repeat the last TMS results send (set by the Export page), or show nothing."""
        result = self._controller.get_last_send_result()
        if result is None:
            self._send_box.clear()
        else:
            self._send_box.show(result)

    def _place_send_box(self, visible: bool):
        if visible:
            self._send_box.pack(pady=(0, 20), fill="x", padx=20, before=self._restart_btn)
        else:
            self._send_box.pack_forget()

    def _open_log_folder(self):
        tms_support.open_folder(self._controller.tms_log_folder())

    def _close_app(self):
        self.winfo_toplevel().destroy()
