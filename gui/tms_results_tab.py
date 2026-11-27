"""Settings > TMS Results: what was sent, where results go, and the tools to fix a problem.

Shows the delivery status, the three folders + start date + studies (read-only until **Change folders…**),
and the buttons **Check setup**, **Send now**, **Resend a visit…**, **Open log folder** and **Copy support
report**, plus a read-only note naming the two OneDrive folders the bridge computer must use.

Everything that touches the disk, OneDrive or the CSVs (status, checks, sending, saving) runs on a worker
thread and comes back with ``after`` (through ``_post``, which stays quiet when the window is gone).
Talks to the backend only through the controller.
"""

from __future__ import annotations

import datetime as dt
import threading
import tkinter
from pathlib import Path
from tkinter import filedialog

import customtkinter as ctk

from gui import tms_support
from gui.send_result_box import AMBER_COLOR, SendResultBox
from gui.ui_queue import UiQueue
from gui.theme import (
    ACCENT_COLOR, ACCENT_HOVER, BUTTON_HEIGHT, CORNER_RADIUS, DISABLED_FG, ENTRY_HEIGHT,
    ERROR_COLOR, FONT_BODY, FONT_BUTTON, FONT_HEADING, FONT_SMALL, PAD_X, PAD_Y,
    SUBTITLE_COLOR, SUCCESS_COLOR,
)
from tms_send import (CONTACT_NAME, OUTBOX_FOLDER_NAME, RECEIPTS_FOLDER_NAME)
from tms_send.model import CHECK_FAIL, CHECK_OK, CHECK_WARN

# ── Strings (kept here for the troubleshooting guide) ───────────────────────────────────────────

TAB_INTRO = (
    "Each visit's results go from this computer to the clinic through the OneDrive outbox and the "
    "bridge computer. They are sent when you click Export All with 'Send TMS results to the clinic' "
    "ticked, or with Send now below."
)

SECTION_STATUS = "Status"
SECTION_FOLDERS = "Folders"
SECTION_ACTIONS = "Tools"
SECTION_BRIDGE = "Bridge computer"

LABEL_ARCHIVE = "Archive folder"
LABEL_OUTBOX = "OneDrive outbox"
LABEL_RECEIPTS = "OneDrive receipts"
LABEL_START = "Start date"
LABEL_STUDIES = "Studies"
SETUP_NOT_DONE = (
    "Not set up yet. Click Change folders…, check the folders and click Save. "
    f"If you are not sure, ask {CONTACT_NAME}."
)
FOLDER_NOT_SET = "(not set)"
START_NOT_SET = "(set when the folders are first saved)"
START_HELP = "Visits on or after this date are sent."
START_HELP_EDIT = (
    "Visits on or after this date are sent. Leave it empty the first time to use today's date. "
    "Type it like 2026-11-27."
)
START_EARLIER_TITLE = "Earlier start date"
START_EARLIER_TEXT = "Visits from {date} on that were not sent before will be sent. Continue?"

BTN_CHANGE = "Change folders…"
BTN_SAVE = "Save"
BTN_CANCEL = "Cancel"
BTN_BROWSE = "Browse"
BTN_CHECK = "Check setup"
BTN_SEND = "Send now"
BTN_RESEND = "Resend a visit…"
BTN_RESEND_GO = "Resend"
BTN_ACCEPT = "Accept newest data as the full archive…"
BTN_ACCEPT_GO = "Accept"
BTN_CONTINUE = "Continue"
BTN_LOG = "Open log folder"
BTN_COPY = "Copy support report"
BTN_YES = "Yes"
BTN_NO = "No"

WARN_TITLE = "Change folders"
WARN_TEXT = (
    "Changing these stops results reaching the clinic if the bridge computer isn't changed too."
)
WARN_CONTINUE = "Change folders"

ACCEPT_TITLE = "Accept newest data"
ACCEPT_TEXT = (
    "This treats the newest data in the archive folder as the full archive.\n\n"
    f"Only do this if the data is complete. Ask {CONTACT_NAME} if unsure."
)

CREATE_TITLE = "Create folder?"
CREATE_ONE = "This folder does not exist:\n{paths}\n\nCreate it?"
CREATE_MANY = "These folders do not exist:\n{paths}\n\nCreate them?"

MSG_SAVED = "Saved."
MSG_NOT_SAVED = "Nothing was saved."
MSG_NOT_SAVED_FIX = "Nothing was saved. Fix the items marked ✗ and click Save again."
MSG_BAD_START = f"The start date is not a date. {tms_support.MSG_BAD_DATE}"

RESEND_NOTE = "Builds this visit again from the newest saved data, even if it was sent before."
RESEND_ID_LABEL = "Study ID"
RESEND_ID_HINT = "like SNBR-195 or AA-CNP-012"
RESEND_DATE_LABEL = "Visit date"
RESEND_DATE_HINT = "like 2026-11-27"
MSG_RESEND_NEEDS_ID = "Type the study ID and the visit date."
MSG_BAD_VISIT_DATE = f"The visit date is not a date. {tms_support.MSG_BAD_DATE}"

MSG_CHECKING = "Checking…"
MSG_SENDING = "Sending…"
MSG_ACCEPTING = "Checking the newest data…"
MSG_COPIED = f"Support report copied. Paste it into an email to {CONTACT_NAME}."
MSG_COPY_FAILED = "The support report could not be copied."
MSG_BUSY = "Please wait…"

CHECKS_ALL_OK = "Everything looks fine."
CHECKS_WHAT_TO_DO = "What to do: {text}"

BRIDGE_TEXT = (
    "The bridge computer's OneDrive folders must have exactly these names:\n"
    f"    {OUTBOX_FOLDER_NAME}   (it reads the results from here)\n"
    f"    {RECEIPTS_FOLDER_NAME}   (it writes its receipts here)\n"
    "If the folders above are changed, change the bridge computer to match."
)

_CHECK_COLORS = {CHECK_OK: SUCCESS_COLOR, CHECK_WARN: AMBER_COLOR, CHECK_FAIL: ERROR_COLOR}


class TmsResultsTab(ctk.CTkFrame):
    """The TMS Results tab of the Settings page."""

    def __init__(self, parent, controller):
        super().__init__(parent, fg_color="transparent")
        self._ui = UiQueue(self)    # worker threads hand back through this, never through after()
        self._controller = controller
        self._settings = None
        self._busy = False
        self._editing = False
        # Bumped whenever edit mode is left (Cancel, a refresh when the page is shown, a save): an answer from
        # a Save that was started in an earlier edit session must not save anything.
        self._edit_generation = 0
        self._status_generation = 0
        self._folder_vars: dict[str, ctk.StringVar] = {}
        self._start_var = ctk.StringVar()
        self._resend_id = ctk.StringVar()
        self._resend_date = ctk.StringVar()
        self._action_buttons: list = []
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
            self._body, text=TAB_INTRO, font=FONT_SMALL, text_color=SUBTITLE_COLOR,
            anchor="w", justify="left", wraplength=860,
        ).grid(row=row, column=0, sticky="w", pady=(0, PAD_Y))
        row += 1

        # Status
        row = self._heading(row, SECTION_STATUS)
        self._status_label = ctk.CTkLabel(
            self._body, text=MSG_CHECKING, font=FONT_BODY, anchor="w", justify="left",
            wraplength=860,
        )
        self._status_label.grid(row=row, column=0, sticky="w", padx=(12, 0))
        row += 1

        # Folders (read-only, or editable after "Change folders…")
        row = self._heading(row, SECTION_FOLDERS)
        self._folders_host = ctk.CTkFrame(self._body, fg_color="transparent")
        self._folders_host.grid(row=row, column=0, sticky="ew", padx=(12, 0))
        self._folders_host.grid_columnconfigure(0, weight=1)
        row += 1
        self._build_view_frame()
        self._build_edit_frame()
        self._edit_frame.grid_remove()

        # Tools
        row = self._heading(row, SECTION_ACTIONS)
        bar = ctk.CTkFrame(self._body, fg_color="transparent")
        bar.grid(row=row, column=0, sticky="w", padx=(12, 0))
        row += 1
        self._check_btn = self._action_button(bar, BTN_CHECK, self._on_check_setup, 0)
        self._send_btn = self._action_button(bar, BTN_SEND, self._on_send_now, 1)
        self._resend_btn = self._action_button(bar, BTN_RESEND, self._toggle_resend, 2)
        self._log_btn = self._action_button(bar, BTN_LOG, self._on_open_log, 3, track=False)
        self._copy_btn = self._action_button(bar, BTN_COPY, self._on_copy_report, 4)
        self._accept_btn = self._action_button(bar, BTN_ACCEPT, self._on_accept_archive, 0, row=1)

        self._resend_frame = ctk.CTkFrame(self._body, fg_color="transparent")
        self._resend_frame.grid(row=row, column=0, sticky="w", padx=(12, 0), pady=(PAD_Y, 0))
        row += 1
        self._build_resend_frame()
        self._resend_frame.grid_remove()

        self._message = ctk.CTkLabel(
            self._body, text="", font=FONT_BODY, anchor="w", justify="left", wraplength=860,
        )
        self._message.grid(row=row, column=0, sticky="w", padx=(12, 0), pady=(PAD_Y, 0))
        row += 1
        self._progress = ctk.CTkProgressBar(self._body, mode="indeterminate", width=380)
        self._progress.grid(row=row, column=0, sticky="w", padx=(12, 0), pady=(4, 0))
        self._progress.grid_remove()
        row += 1

        box_row = row
        self._result_box = SendResultBox(
            self._body, open_log=self._on_open_log, wraplength=800,
            on_visible=lambda visible: (
                self._result_box.grid(row=box_row, column=0, sticky="ew", padx=(12, 0),
                                      pady=(PAD_Y, 0))
                if visible else self._result_box.grid_remove()
            ),
        )
        row += 1

        self._checks_frame = ctk.CTkFrame(self._body, fg_color="transparent")
        self._checks_frame.grid(row=row, column=0, sticky="ew", padx=(12, 0), pady=(PAD_Y, 0))
        self._checks_frame.grid_columnconfigure(1, weight=1)
        row += 1

        # Bridge computer
        row = self._heading(row, SECTION_BRIDGE)
        bridge = ctk.CTkTextbox(
            self._body, height=96, font=FONT_BODY, corner_radius=CORNER_RADIUS, wrap="word",
        )
        bridge.insert("1.0", BRIDGE_TEXT)
        bridge.configure(state="disabled")
        bridge.grid(row=row, column=0, sticky="ew", padx=(12, 0), pady=(0, PAD_Y))
        self._bridge_box = bridge

    def _heading(self, row: int, text: str) -> int:
        ctk.CTkLabel(self._body, text=text, font=FONT_HEADING, anchor="w").grid(
            row=row, column=0, sticky="w", pady=(PAD_Y, 4),
        )
        return row + 1

    def _action_button(self, parent, text, command, column, track: bool = True, row: int = 0):
        button = ctk.CTkButton(
            parent, text=text, height=BUTTON_HEIGHT, font=FONT_BUTTON, corner_radius=CORNER_RADIUS,
            fg_color="transparent", border_width=2, border_color=ACCENT_COLOR,
            text_color=ACCENT_COLOR, hover_color=("gray90", "gray25"), command=command,
        )
        button.grid(row=row, column=column, columnspan=2 if row else 1, sticky="w", padx=(0, 8), pady=(0, 4))
        if track:
            self._action_buttons.append(button)
        return button

    def _build_view_frame(self):
        frame = ctk.CTkFrame(self._folders_host, fg_color="transparent")
        frame.grid(row=0, column=0, sticky="ew")
        frame.grid_columnconfigure(1, weight=1)
        self._view_frame = frame
        self._view_values: dict[str, ctk.CTkLabel] = {}
        for index, (key, label) in enumerate((
            ("archive", LABEL_ARCHIVE), ("outbox", LABEL_OUTBOX), ("receipts", LABEL_RECEIPTS),
            ("start", LABEL_START), ("studies", LABEL_STUDIES),
        )):
            ctk.CTkLabel(frame, text=label, font=FONT_SMALL, text_color=SUBTITLE_COLOR,
                         anchor="w", width=130).grid(row=index, column=0, sticky="w", pady=1)
            value = ctk.CTkLabel(frame, text="", font=FONT_BODY, anchor="w", justify="left",
                                 wraplength=700)
            value.grid(row=index, column=1, sticky="w", pady=1)
            self._view_values[key] = value
        self._setup_note = ctk.CTkLabel(
            frame, text="", font=FONT_BODY, text_color=AMBER_COLOR, anchor="w", justify="left",
            wraplength=800,
        )
        self._setup_note.grid(row=5, column=0, columnspan=2, sticky="w", pady=(4, 0))
        ctk.CTkLabel(frame, text=START_HELP, font=FONT_SMALL, text_color=SUBTITLE_COLOR,
                     anchor="w").grid(row=6, column=0, columnspan=2, sticky="w", pady=(2, 0))
        self._change_btn = ctk.CTkButton(
            frame, text=BTN_CHANGE, height=BUTTON_HEIGHT, font=FONT_BUTTON,
            corner_radius=CORNER_RADIUS, fg_color=ACCENT_COLOR, hover_color=ACCENT_HOVER,
            command=self._on_change_folders,
        )
        self._change_btn.grid(row=7, column=0, columnspan=2, sticky="w", pady=(PAD_Y, 0))

    def _build_edit_frame(self):
        frame = ctk.CTkFrame(self._folders_host, fg_color="transparent")
        frame.grid(row=0, column=0, sticky="ew")
        frame.grid_columnconfigure(1, weight=1)
        self._edit_frame = frame
        for index, (key, label) in enumerate((
            ("archive", LABEL_ARCHIVE), ("outbox", LABEL_OUTBOX), ("receipts", LABEL_RECEIPTS),
        )):
            ctk.CTkLabel(frame, text=label, font=FONT_SMALL, text_color=SUBTITLE_COLOR,
                         anchor="w", width=130).grid(row=index, column=0, sticky="w", pady=2)
            var = ctk.StringVar()
            self._folder_vars[key] = var
            ctk.CTkEntry(frame, textvariable=var, height=ENTRY_HEIGHT, corner_radius=CORNER_RADIUS,
                         font=FONT_BODY).grid(row=index, column=1, sticky="ew", pady=2)
            ctk.CTkButton(
                frame, text=BTN_BROWSE, width=90, height=ENTRY_HEIGHT - 6, font=FONT_SMALL,
                fg_color="transparent", border_width=1, command=lambda k=key: self._browse(k),
            ).grid(row=index, column=2, padx=(6, 0), pady=2)
        ctk.CTkLabel(frame, text=LABEL_START, font=FONT_SMALL, text_color=SUBTITLE_COLOR,
                     anchor="w", width=130).grid(row=3, column=0, sticky="w", pady=2)
        ctk.CTkEntry(frame, textvariable=self._start_var, width=160, height=ENTRY_HEIGHT,
                     corner_radius=CORNER_RADIUS, font=FONT_BODY).grid(
            row=3, column=1, sticky="w", pady=2)
        ctk.CTkLabel(frame, text=START_HELP_EDIT, font=FONT_SMALL, text_color=SUBTITLE_COLOR,
                     anchor="w", justify="left", wraplength=800).grid(
            row=4, column=0, columnspan=3, sticky="w")
        buttons = ctk.CTkFrame(frame, fg_color="transparent")
        buttons.grid(row=5, column=0, columnspan=3, sticky="w", pady=(PAD_Y, 0))
        self._save_btn = ctk.CTkButton(
            buttons, text=BTN_SAVE, width=110, height=BUTTON_HEIGHT, font=FONT_BUTTON,
            corner_radius=CORNER_RADIUS, fg_color=ACCENT_COLOR, hover_color=ACCENT_HOVER,
            command=self._on_save,
        )
        self._save_btn.grid(row=0, column=0)
        self._cancel_btn = ctk.CTkButton(
            buttons, text=BTN_CANCEL, width=110, height=BUTTON_HEIGHT, font=FONT_BUTTON,
            corner_radius=CORNER_RADIUS, fg_color="transparent", border_width=2,
            border_color=ACCENT_COLOR, text_color=ACCENT_COLOR, hover_color=("gray90", "gray25"),
            command=self._on_cancel_edit,
        )
        self._cancel_btn.grid(row=0, column=1, padx=(8, 0))

    def _build_resend_frame(self):
        frame = self._resend_frame
        ctk.CTkLabel(frame, text=RESEND_NOTE, font=FONT_SMALL, text_color=SUBTITLE_COLOR,
                     anchor="w").grid(row=0, column=0, columnspan=5, sticky="w", pady=(0, 4))
        ctk.CTkLabel(frame, text=RESEND_ID_LABEL, font=FONT_SMALL, anchor="w").grid(
            row=1, column=0, sticky="w")
        self._resend_id_entry = ctk.CTkEntry(
            frame, textvariable=self._resend_id, width=150, height=ENTRY_HEIGHT,
            corner_radius=CORNER_RADIUS, font=FONT_BODY, placeholder_text=RESEND_ID_HINT)
        self._resend_id_entry.grid(row=1, column=1, padx=(6, 12))
        ctk.CTkLabel(frame, text=RESEND_DATE_LABEL, font=FONT_SMALL, anchor="w").grid(
            row=1, column=2, sticky="w")
        self._resend_date_entry = ctk.CTkEntry(
            frame, textvariable=self._resend_date, width=140, height=ENTRY_HEIGHT,
            corner_radius=CORNER_RADIUS, font=FONT_BODY, placeholder_text=RESEND_DATE_HINT)
        self._resend_date_entry.grid(row=1, column=3, padx=(6, 12))
        self._resend_go_btn = ctk.CTkButton(
            frame, text=BTN_RESEND_GO, width=100, height=BUTTON_HEIGHT, font=FONT_BUTTON,
            corner_radius=CORNER_RADIUS, fg_color=ACCENT_COLOR, hover_color=ACCENT_HOVER,
            command=self._on_resend)
        self._resend_go_btn.grid(row=1, column=4)

    # ── helpers ────────────────────────────────────────────

    def _post(self, callback, *args):
        """Hand a worker's result to the Tk thread (queue only, see gui.ui_queue); dropped if the window is gone."""
        self._ui.post(callback, *args)

    def _say(self, text: str, color=None):
        self._message.configure(text=text, text_color=color or DISABLED_FG)

    def _set_busy(self, busy: bool, text: str = ""):
        self._busy = busy
        state = "disabled" if busy else "normal"
        for button in self._action_buttons:
            button.configure(state=state)
        self._change_btn.configure(state=state)
        self._save_btn.configure(state=state)
        self._cancel_btn.configure(state=state)   # a Save that is checking cannot be cancelled half way
        self._resend_go_btn.configure(state=state)
        if busy:
            self._progress.grid()
            self._progress.start()
            self._say(text)
        else:
            self._progress.stop()
            self._progress.grid_remove()

    def _ask(self, title: str, text: str, yes_label: str, no_label: str, on_yes, warn: bool = False):
        """A small modal question; *on_yes* runs only when the first button is clicked.

        Not blocking: the answer arrives through the button command, so tests can replace this method
        and call *on_yes* directly.
        """
        popup = ctk.CTkToplevel(self)
        popup.title(title)
        popup.geometry("460x220")
        popup.resizable(False, False)
        try:
            popup.transient(self.winfo_toplevel())
            popup.grab_set()
        except tkinter.TclError:
            pass
        popup.after(100, lambda: popup.winfo_exists() and popup.focus_force())
        popup.grid_columnconfigure((0, 1), weight=1)
        ctk.CTkLabel(
            popup, text=text, font=FONT_BODY, wraplength=420, justify="left",
            text_color=AMBER_COLOR if warn else None,
        ).grid(row=0, column=0, columnspan=2, padx=PAD_X, pady=(PAD_Y * 2, PAD_Y), sticky="w")

        def yes():
            popup.destroy()
            on_yes()

        ctk.CTkButton(
            popup, text=no_label, width=130, height=BUTTON_HEIGHT, corner_radius=CORNER_RADIUS,
            font=FONT_BUTTON, fg_color="transparent", border_width=2, border_color=ACCENT_COLOR,
            text_color=ACCENT_COLOR, hover_color=("gray90", "gray25"), command=popup.destroy,
        ).grid(row=1, column=0, padx=(PAD_X, 4), pady=(0, PAD_Y), sticky="e")
        ctk.CTkButton(
            popup, text=yes_label, width=130, height=BUTTON_HEIGHT, corner_radius=CORNER_RADIUS,
            font=FONT_BUTTON, fg_color=ACCENT_COLOR, hover_color=ACCENT_HOVER, command=yes,
        ).grid(row=1, column=1, padx=(4, PAD_X), pady=(0, PAD_Y), sticky="w")

    # ── refresh and status ─────────────────────────────────

    def refresh(self):
        """Re-read the settings and the delivery status (called whenever the Settings page is shown)."""
        self._settings = self._controller.tms_settings()
        self._leave_edit_mode()
        self._update_view()
        self._clear_outputs()
        self._start_status()

    def _clear_outputs(self):
        self._say("")
        self._result_box.clear()
        self._clear_checks()

    def _update_view(self):
        settings = self._settings
        values = self._view_values
        values["archive"].configure(text=str(settings.archive_dir or FOLDER_NOT_SET))
        values["outbox"].configure(text=str(settings.outbox_dir or FOLDER_NOT_SET))
        values["receipts"].configure(text=str(settings.receipts_dir or FOLDER_NOT_SET))
        values["start"].configure(
            text=tms_support.short_date(settings.start_date) if settings.start_date else START_NOT_SET)
        values["studies"].configure(text=", ".join(settings.studies))
        self._setup_note.configure(text="" if settings.configured else SETUP_NOT_DONE)

    def _start_status(self):
        self._status_generation += 1
        generation = self._status_generation
        self._status_label.configure(text=MSG_CHECKING)
        threading.Thread(
            target=self._status_worker, args=(generation, self._settings), daemon=True,
        ).start()

    def _status_worker(self, generation: int, settings):
        try:
            status = self._controller.tms_delivery_status(settings)
            text = "\n".join(tms_support.status_lines(status))
        except Exception:
            text = tms_support.STATUS_NEVER_SENT
        self._post(self._show_status, generation, text)

    def _show_status(self, generation: int, text: str):
        if generation == self._status_generation:
            self._status_label.configure(text=text)

    # ── Change folders ─────────────────────────────────────

    def _on_change_folders(self):
        if self._busy:
            return
        self._ask(WARN_TITLE, WARN_TEXT, WARN_CONTINUE, BTN_CANCEL, self._enter_edit_mode, warn=True)

    def _enter_edit_mode(self):
        settings = self._controller.tms_settings()
        self._folder_vars["archive"].set(str(settings.archive_dir or ""))
        self._folder_vars["outbox"].set(str(settings.outbox_dir or ""))
        self._folder_vars["receipts"].set(str(settings.receipts_dir or ""))
        self._start_var.set(settings.start_date.isoformat() if settings.start_date else "")
        self._editing = True
        self._edit_generation += 1
        self._view_frame.grid_remove()
        self._edit_frame.grid()
        self._clear_outputs()

    def _leave_edit_mode(self):
        self._editing = False
        self._edit_generation += 1          # drops the answer of any Save still in flight
        self._edit_frame.grid_remove()
        self._view_frame.grid()

    def _on_cancel_edit(self):
        if self._busy:
            return
        self._leave_edit_mode()
        self._clear_outputs()

    def _browse(self, key: str):
        var = self._folder_vars[key]
        chosen = filedialog.askdirectory(
            title=f"Choose the {dict(archive=LABEL_ARCHIVE, outbox=LABEL_OUTBOX, receipts=LABEL_RECEIPTS)[key]}",
            initialdir=var.get().strip() or None, mustexist=False,
        )
        if chosen:
            var.set(chosen)

    def _typed_folders(self):
        return (self._folder_vars["archive"].get().strip(),
                self._folder_vars["outbox"].get().strip(),
                self._folder_vars["receipts"].get().strip())

    def _on_save(self):
        """Check the folders first; save only when nothing fails."""
        if self._busy:
            return
        self._clear_outputs()
        start = None
        start_text = self._start_var.get().strip()
        if start_text:
            start = tms_support.parse_iso_date(start_text)    # YYYY-MM-DD only: 12/01/2026 is ambiguous
            if start is None:
                self._say(MSG_BAD_START, ERROR_COLOR)
                return
        archive, outbox, receipts = self._typed_folders()
        generation = self._edit_generation
        saved_start = self._controller.tms_settings().start_date
        if start is not None and saved_start is not None and start < saved_start:
            # Moving the start date back sends visits that were deliberately left out before.
            self._ask(
                START_EARLIER_TITLE,
                START_EARLIER_TEXT.format(date=tms_support.short_date(start)),
                BTN_CONTINUE, BTN_CANCEL,
                lambda: self._begin_validate(generation, archive, outbox, receipts, start),
                warn=True,
            )
            return
        self._begin_validate(generation, archive, outbox, receipts, start)

    def _begin_validate(self, generation, archive, outbox, receipts, start):
        if self._busy or generation != self._edit_generation:
            return
        self._set_busy(True, MSG_CHECKING)
        threading.Thread(
            target=self._validate_worker, args=(generation, archive, outbox, receipts, start),
            daemon=True,
        ).start()

    def _validate_worker(self, generation, archive, outbox, receipts, start):
        try:
            items = self._controller.tms_validate_folders(archive, outbox, receipts)
        except Exception:
            tms_support.log_exception("Checking the folders failed")
            items = None
        self._post(self._after_validate, generation, archive, outbox, receipts, start, items)

    def _after_validate(self, generation, archive, outbox, receipts, start, items):
        self._set_busy(False)
        if generation != self._edit_generation:
            return      # edit mode was left meanwhile (page change, Cancel): nothing is saved
        if items is None:
            self._say(tms_support.unexpected_text(), ERROR_COLOR)
            return
        missing = [f for f in (archive, outbox, receipts) if f and not Path(f).exists()]
        failed = [i for i in items if i.level == CHECK_FAIL]
        if failed and missing:
            # A missing folder is the one problem we can fix on the spot, after asking.
            text = (CREATE_ONE if len(missing) == 1 else CREATE_MANY).format(paths="\n".join(missing))
            self._show_items(items)
            self._say(MSG_NOT_SAVED_FIX, AMBER_COLOR)
            self._ask(
                CREATE_TITLE, text, BTN_YES, BTN_NO,
                lambda: self._save(generation, archive, outbox, receipts, start, create_missing=True),
            )
            return
        if failed:
            self._show_items(items)
            self._say(MSG_NOT_SAVED_FIX, ERROR_COLOR)
            return
        self._save(generation, archive, outbox, receipts, start, create_missing=False)

    def _save(self, generation, archive, outbox, receipts, start, create_missing: bool):
        if generation != self._edit_generation:
            return
        self._set_busy(True, MSG_CHECKING)
        threading.Thread(
            target=self._save_worker, args=(archive, outbox, receipts, start, create_missing),
            daemon=True,
        ).start()

    def _save_worker(self, archive, outbox, receipts, start, create_missing):
        try:
            items = self._controller.tms_save_folders(
                archive, outbox, receipts, start_date=start, create_missing=create_missing)
        except Exception:
            tms_support.log_exception("Saving the TMS folders failed")
            items = None
        self._post(self._after_save, items)

    def _after_save(self, items):
        self._set_busy(False)
        if items is None:
            self._say(tms_support.unexpected_text(), ERROR_COLOR)
            return
        self._show_items(items)
        if any(i.level == CHECK_FAIL for i in items):
            self._say(MSG_NOT_SAVED_FIX, ERROR_COLOR)  # save_folders refused: nothing was written
            return
        self._settings = self._controller.tms_settings()
        self._leave_edit_mode()
        self._update_view()
        self._start_status()
        self._say(MSG_SAVED, SUCCESS_COLOR)

    # ── Check setup ────────────────────────────────────────

    def _clear_checks(self):
        for child in self._checks_frame.winfo_children():
            child.destroy()

    def _show_items(self, items):
        """One row per check item: ✓ / ⚠ / ✗, the item, what was found and what to do."""
        self._clear_checks()
        for index, item in enumerate(items):
            color = _CHECK_COLORS.get(item.level, DISABLED_FG)
            ctk.CTkLabel(
                self._checks_frame, text=tms_support.CHECK_SYMBOLS.get(item.level, "?"),
                font=FONT_HEADING, text_color=color, width=24,
            ).grid(row=index * 2, column=0, sticky="nw")
            ctk.CTkLabel(
                self._checks_frame, text=f"{item.item}: {item.message}", font=FONT_BODY,
                anchor="w", justify="left", wraplength=780,
            ).grid(row=index * 2, column=1, sticky="w")
            if item.what_to_do:
                ctk.CTkLabel(
                    self._checks_frame, text=CHECKS_WHAT_TO_DO.format(text=item.what_to_do),
                    font=FONT_SMALL, text_color=SUBTITLE_COLOR, anchor="w", justify="left",
                    wraplength=780,
                ).grid(row=index * 2 + 1, column=1, sticky="w", pady=(0, 4))

    def checks_text(self) -> list[str]:
        """The lines currently shown in the checklist (for tests)."""
        lines = []
        for child in self._checks_frame.winfo_children():
            if isinstance(child, ctk.CTkLabel):
                lines.append(child.cget("text"))
        return lines

    def _on_check_setup(self):
        if self._busy:
            return
        self._clear_outputs()
        self._set_busy(True, MSG_CHECKING)
        settings = self._controller.tms_settings()
        threading.Thread(target=self._checks_worker, args=(settings,), daemon=True).start()

    def _checks_worker(self, settings):
        try:
            items = self._controller.tms_run_checks(settings)
        except Exception:
            tms_support.log_exception("Check setup failed")
            items = None
        self._post(self._after_checks, items)

    def _after_checks(self, items):
        self._set_busy(False)
        if items is None:
            self._say(tms_support.unexpected_text(), ERROR_COLOR)
            return
        self._show_items(items)
        if all(i.level == CHECK_OK for i in items):
            self._say(CHECKS_ALL_OK, SUCCESS_COLOR)
        else:
            self._say("")

    # ── Send now / Resend ──────────────────────────────────

    def _progress_text(self, text, _done=0, _total=0):
        self._post(self._say, text)

    def _on_send_now(self):
        if self._busy:
            return
        self._clear_outputs()
        self._set_busy(True, MSG_SENDING)
        settings = self._controller.tms_settings()
        threading.Thread(target=self._send_worker, args=(settings,), daemon=True).start()

    def _send_worker(self, settings):
        try:
            result = self._controller.tms_send_now(settings, self._progress_text)
        except Exception:
            result = self._unexpected_result()
        self._post(self._after_send, result)

    def _toggle_resend(self):
        if self._resend_frame.winfo_manager():
            self._resend_frame.grid_remove()
        else:
            self._resend_frame.grid()
            self._resend_id_entry.focus_set()

    def _on_resend(self):
        if self._busy:
            return
        self._clear_outputs()
        participant = self._resend_id.get().strip()
        date_text = self._resend_date.get().strip()
        if not participant or not date_text:
            self._say(MSG_RESEND_NEEDS_ID, ERROR_COLOR)
            return
        day = tms_support.parse_date_text(date_text)
        if day is None:
            self._say(MSG_BAD_VISIT_DATE, ERROR_COLOR)
            return
        self._set_busy(True, MSG_SENDING)
        settings = self._controller.tms_settings()
        threading.Thread(
            target=self._resend_worker, args=(settings, participant, day), daemon=True,
        ).start()

    def _resend_worker(self, settings, participant: str, day: dt.date):
        try:
            result = self._controller.tms_resend_visit(settings, participant, day, self._progress_text)
        except Exception:
            result = self._unexpected_result()
        self._post(self._after_send, result)

    @staticmethod
    def _unexpected_result():
        return tms_support.crash_result("Send from the TMS Results tab failed")

    def _after_send(self, result):
        self._set_busy(False)
        self._say("")
        self._result_box.show(result)
        self._start_status()

    # ── Accept the newest data as the full archive ─────────

    def _on_accept_archive(self):
        if self._busy:
            return
        self._ask(ACCEPT_TITLE, ACCEPT_TEXT, BTN_ACCEPT_GO, BTN_CANCEL, self._accept_archive, warn=True)

    def _accept_archive(self):
        if self._busy:
            return
        self._clear_outputs()
        self._set_busy(True, MSG_ACCEPTING)
        settings = self._controller.tms_settings()
        threading.Thread(target=self._accept_worker, args=(settings,), daemon=True).start()

    def _accept_worker(self, settings):
        try:
            result = self._controller.tms_accept_newest_archive(settings, self._progress_text)
        except Exception:
            result = self._unexpected_result()
        self._post(self._after_send, result)

    # ── Log folder and support report ──────────────────────

    def _on_open_log(self):
        tms_support.open_folder(self._controller.tms_log_folder())

    def _on_copy_report(self):
        if self._busy:
            return
        self._set_busy(True, MSG_CHECKING)
        settings = self._controller.tms_settings()
        threading.Thread(target=self._report_worker, args=(settings,), daemon=True).start()

    def _report_worker(self, settings):
        try:
            try:
                items = self._controller.tms_run_checks(settings)
            except Exception:
                tms_support.log_exception("Check setup failed while making the support report")
                items = None
            text = self._controller.tms_support_report(settings, items)
        except Exception:
            tms_support.log_exception("Support report failed")
            text = None
        self._post(self._after_report, text)

    def _after_report(self, text):
        self._set_busy(False)
        if not text:
            self._say(MSG_COPY_FAILED, ERROR_COLOR)
            return
        try:
            self.clipboard_clear()
            self.clipboard_append(text)
            self.update()  # the clipboard keeps the text after the window closes (Windows/Tk)
        except tkinter.TclError:
            self._say(MSG_COPY_FAILED, ERROR_COLOR)
            return
        self._say(MSG_COPIED, SUCCESS_COLOR)
