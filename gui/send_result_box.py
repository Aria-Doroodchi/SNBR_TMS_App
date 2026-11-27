"""The coloured box that says what a TMS results send did.

One widget for the Export page, the Settings -> TMS Results tab and the Finish page: green (sent), amber
(saved, nothing new to send), red (a problem, with **What to do** and a **Details** button that opens the
log folder). The wording comes from ``tms_send`` (``SendResult.headline`` / ``what_to_do``); only the
labels around it are written here.
"""

from __future__ import annotations

import customtkinter as ctk

from gui.theme import (
    FONT_BODY, FONT_BUTTON, FONT_HEADING, FONT_SMALL,
    ACCENT_COLOR, ERROR_COLOR, SUCCESS_COLOR, SUBTITLE_COLOR, CORNER_RADIUS,
)
from gui import tms_support

AMBER_COLOR = "#F39C12"

LABEL_VISITS = "Visits: {labels}"
LABEL_LATER = "{count} more {visits} will go on the next send."
LABEL_SLIDES = "Some slides could not be drawn for: {labels}. The details are in the log."
LABEL_WHAT_TO_DO = "What to do"
BUTTON_DETAILS = "Details"
BUTTON_DETAILS_TIP = "Opens the folder with the log file."

_LEVEL_COLORS = {"ok": SUCCESS_COLOR, "info": AMBER_COLOR, "error": ERROR_COLOR}


class SendResultBox(ctk.CTkFrame):
    """Filled by :meth:`show`, emptied by :meth:`clear`.

    The box does not place itself: the owner passes *on_visible*, called with True after ``show`` and
    False after ``clear``, and grids / packs / hides the box there (an owner that packs and one that grids
    both use it).
    """

    def __init__(self, parent, open_log=None, wraplength: int = 620, on_visible=None):
        super().__init__(parent, fg_color="transparent", border_width=2, border_color=SUCCESS_COLOR,
                         corner_radius=CORNER_RADIUS)
        self._open_log = open_log
        self._on_visible = on_visible
        self._wrap = wraplength
        self._level = ""
        self._texts: list[str] = []
        self.grid_columnconfigure(0, weight=1)
        self._details_btn = None

    # ── state (read by tests and by the Finish page) ───────

    @property
    def level(self) -> str:
        return self._level

    @property
    def texts(self) -> list[str]:
        """Every line the box shows, in order."""
        return list(self._texts)

    @property
    def details_visible(self) -> bool:
        return self._details_btn is not None

    # ── show / clear ───────────────────────────────────────

    def clear(self) -> None:
        for child in self.winfo_children():
            child.destroy()
        self._details_btn = None
        self._level = ""
        self._texts = []
        if self._on_visible is not None:
            self._on_visible(False)

    def show(self, result) -> None:
        """Fill the box from a ``tms_send.model.SendResult`` and show it."""
        for child in self.winfo_children():
            child.destroy()
        self._details_btn = None
        self._texts = []
        level = result.level if result.level in _LEVEL_COLORS else "error"
        self._level = level
        color = _LEVEL_COLORS[level]
        self.configure(border_color=color)

        row = 0

        def add(text, font=FONT_BODY, text_color=None, pady=(0, 2)):
            nonlocal row
            self._texts.append(text)
            ctk.CTkLabel(
                self, text=text, font=font, anchor="w", justify="left", wraplength=self._wrap,
                text_color=text_color,
            ).grid(row=row, column=0, sticky="w", padx=12, pady=pady)
            row += 1

        add(result.headline, font=FONT_HEADING, text_color=color, pady=(10, 4))
        if result.sent:
            add(LABEL_VISITS.format(labels=", ".join(s.visit.label for s in result.sent)))
        if result.later:
            add(LABEL_LATER.format(count=result.later, visits="visit" if result.later == 1 else "visits"))
        slide_problems = [s.visit.label for s in result.sent if s.slide_errors]
        if slide_problems:
            add(LABEL_SLIDES.format(labels=", ".join(slide_problems)), font=FONT_SMALL,
                text_color=SUBTITLE_COLOR)
        if result.what_to_do:
            add(LABEL_WHAT_TO_DO, font=FONT_HEADING, pady=(6, 0))
            add(result.what_to_do)
        if level == "error":
            self._details_btn = ctk.CTkButton(
                self, text=BUTTON_DETAILS, width=90, height=30, font=FONT_BUTTON,
                fg_color=ACCENT_COLOR, command=self._on_details,
            )
            self._details_btn.grid(row=row, column=0, sticky="w", padx=12, pady=(6, 0))
            row += 1
        ctk.CTkFrame(self, fg_color="transparent", height=8).grid(row=row, column=0)
        if self._on_visible is not None:
            self._on_visible(True)

    def _on_details(self) -> None:
        if self._open_log is not None:
            self._open_log()
        else:
            from tms_send import sender
            tms_support.open_folder(sender.log_path().parent)
