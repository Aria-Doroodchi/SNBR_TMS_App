"""Plain helpers for the TMS Results screens (no widgets, no Tk): text the screens show, opening the log
folder, the support report. Kept apart from the panels so they can be unit-tested without a display.

Every string a technician can read that is written *here* (not in ``tms_send``) is a module-level
constant below.
"""

from __future__ import annotations

import datetime as dt
import os
import platform
import subprocess
import sys
from pathlib import Path
from typing import Iterable, List, Optional

# ----------------------------------------------------------------------------- strings (status lines)

STATUS_CHECKING = "Checking…"
STATUS_NEVER_SENT = "Last send: nothing has been sent yet."
STATUS_LAST_SEND = "Last send: {when}, {visits}"
STATUS_LAST_SEND_NO_VISITS = "Last send: {when}, nothing new to send"
STATUS_NONE_WAITING = "Waiting for delivery: nothing"
STATUS_WAITING = "Waiting for delivery: {count} {visits}, the oldest for {age}"
STATUS_DELIVERED = "Delivered in the last 7 days: {count}"
STATUS_FAILED = "Could not be sent after several tries: {labels}"
AGE_LESS_THAN_AN_HOUR = "less than an hour"
AGE_HOURS = "{n} {unit}"

# ----------------------------------------------------------------------------- strings (sending from the pages)

MSG_NO_DATA = "There is no data to send."
TODO_NO_DATA = "Go back and load the data first, then export again."
NOTE_SEND_OFF = "Not sent (turned off on the Export page)."
PROGRESS_SENDING = "Sending TMS results to the clinic…"
SUMMARY_SECTION = "TMS results"
SUMMARY_VISITS = "Visits: {labels}"
SUMMARY_WHAT_TO_DO = "What to do: {text}"

# ----------------------------------------------------------------------------- strings (support report)

SUPPORT_HEADING = "SNBR TMS App: TMS results support report"
SUPPORT_NO_CHECKS = "(the checks could not be run)"
SUPPORT_NO_LOG = "(no log file yet)"
SUPPORT_NOT_SET = "(not set)"

# ----------------------------------------------------------------------------- strings (dates typed by techs)

MSG_BAD_DATE = "Type the date like 2026-11-27."
DATE_FORMATS = ("%Y-%m-%d", "%Y%m%d", "%d/%m/%Y", "%d %b %Y")

CHECK_SYMBOLS = {"ok": "✓", "warn": "⚠", "fail": "✗"}


# ----------------------------------------------------------------------------- small formatters


def short_date(day: dt.date) -> str:
    """``27 Nov 2026``."""
    return f"{day.day} {day:%b %Y}"


def format_when(when: dt.datetime) -> str:
    """``27 Nov 2026 at 14:05``."""
    return f"{short_date(when.date())} at {when:%H:%M}"


def format_age(days: float) -> str:
    """``less than an hour``, ``5 hours``, ``3 days``."""
    hours = days * 24.0
    if hours < 1:
        return AGE_LESS_THAN_AN_HOUR
    if hours < 48:
        n = int(hours)
        return AGE_HOURS.format(n=n, unit="hour" if n == 1 else "hours")
    n = int(days)
    return AGE_HOURS.format(n=n, unit="day" if n == 1 else "days")


def parse_date_text(text: str) -> Optional[dt.date]:
    """A date typed by a person (``2026-11-27``, ``20261127``, ``27/11/2026``, ``27 Nov 2026``) or None."""
    text = (text or "").strip()
    for fmt in DATE_FORMATS:
        try:
            return dt.datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def status_lines(status) -> List[str]:
    """The status block of the TMS Results tab, one string per line, from a ``DeliveryStatus``."""
    lines: List[str] = []
    if status.last_send_at is None:
        lines.append(STATUS_NEVER_SENT)
    else:
        when = format_when(status.last_send_at)
        if status.last_send_visits:
            lines.append(STATUS_LAST_SEND.format(when=when, visits=", ".join(status.last_send_visits)))
        else:
            lines.append(STATUS_LAST_SEND_NO_VISITS.format(when=when))
    waiting = status.waiting
    if waiting:
        lines.append(STATUS_WAITING.format(
            count=len(waiting), visits="visit" if len(waiting) == 1 else "visits",
            age=format_age(status.oldest_waiting_days)))
    else:
        lines.append(STATUS_NONE_WAITING)
    lines.append(STATUS_DELIVERED.format(count=status.delivered_7d))
    if status.failed:
        lines.append(STATUS_FAILED.format(labels=", ".join(status.failed)))
    return lines


# ----------------------------------------------------------------------------- the log folder


def open_folder(folder) -> bool:
    """Show *folder* in the file manager (Explorer / Finder). False when it could not be opened.
    Never raises."""
    folder = Path(folder)
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    try:
        if sys.platform.startswith("win"):
            os.startfile(str(folder))                       # type: ignore[attr-defined]  # noqa: S606
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(folder)])
        else:
            subprocess.Popen(["xdg-open", str(folder)])
    except (OSError, ValueError):
        return False
    return True


def tail_lines(path, count: int = 20) -> List[str]:
    """The last *count* lines of a text file (the log is at most about 1 MB), [] when unreadable."""
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return text.splitlines()[-count:]


# ----------------------------------------------------------------------------- the support report


def build_support_report(*, app_build: str, tms_send_version: str, settings, status_text: Iterable[str],
                         checks: Optional[Iterable] = None, log_file=None, log_lines: Iterable[str] = (),
                         now: Optional[dt.datetime] = None) -> str:
    """Text a technician pastes into an email to the support person.

    Holds the build, versions, folders, settings, the check results and the last log lines. The log has
    study IDs, dates and file names only (see ``tms_send.sender``), and nothing else is added here.
    """
    now = now or dt.datetime.now()

    def path_text(value) -> str:
        return str(value) if value else SUPPORT_NOT_SET

    lines: List[str] = [SUPPORT_HEADING, f"Created: {now:%Y-%m-%d %H:%M}", ""]
    lines += [
        f"App build: {app_build or 'unknown'}",
        f"tms_send version: {tms_send_version}",
        f"Python: {platform.python_version()} on {platform.system()} {platform.release()}",
        "",
        f"Sending is switched on: {'yes' if settings.enabled else 'no'}",
        f"Set up (folders saved): {'yes' if settings.configured else 'no'}",
        f"Archive folder: {path_text(settings.archive_dir)}",
        f"Outbox folder: {path_text(settings.outbox_dir)}",
        f"Receipts folder: {path_text(settings.receipts_dir)}",
        f"Start date: {settings.start_date.isoformat() if settings.start_date else SUPPORT_NOT_SET}",
        f"Studies: {', '.join(settings.studies)}",
        "",
        "Status",
    ]
    lines += [f"  {text}" for text in status_text]
    lines += ["", "Checks"]
    check_list = list(checks) if checks is not None else None
    if check_list is None:
        lines.append(f"  {SUPPORT_NO_CHECKS}")
    else:
        for item in check_list:
            symbol = CHECK_SYMBOLS.get(item.level, "?")
            lines.append(f"  {symbol} {item.item}: {item.message}")
            if item.what_to_do:
                lines.append(f"      What to do: {item.what_to_do}")
    lines += ["", f"Log (last lines of {path_text(log_file)})"]
    log_lines = list(log_lines)
    lines += [f"  {line}" for line in log_lines] if log_lines else [f"  {SUPPORT_NO_LOG}"]
    return "\n".join(lines) + "\n"


# ----------------------------------------------------------------------------- results made by the GUI itself


def no_data_result():
    """Red result for "there is no data frame to send"."""
    from tms_send.model import LEVEL_ERROR, SendResult

    return SendResult(level=LEVEL_ERROR, headline=MSG_NO_DATA, what_to_do=TODO_NO_DATA)


def crash_result():
    """Red result for an unexpected error around a send (the traceback goes to the log only)."""
    from tms_send import sender
    from tms_send.model import LEVEL_ERROR, SendResult

    sender.log.exception("A send from the GUI failed")
    return SendResult(level=LEVEL_ERROR, headline=sender.MSG_UNEXPECTED, what_to_do=sender.TODO_SUPPORT)


def summary_lines(result, note: str = ""):
    """Quick Start summary pop-up: (level, [lines]) for a send result, or ("info", [note]) when nothing was
    attempted, or None when there is nothing to say."""
    if result is None:
        return ("info", [note]) if note else None
    lines = [result.headline]
    if result.sent:
        lines.append(SUMMARY_VISITS.format(labels=", ".join(s.visit.label for s in result.sent)))
    if result.what_to_do:
        lines.append(SUMMARY_WHAT_TO_DO.format(text=result.what_to_do))
    return (result.level, lines)
