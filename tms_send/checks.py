"""Check setup (stub; agent B fills it). Items and messages: docs/TMS_APP_SEND_RESULTS_PLAN.md (outreach),
"Check setup items" table. Every what_to_do that needs a person names tms_send.CONTACT_NAME."""

from __future__ import annotations

import datetime as dt
from typing import List, Optional

from .model import CheckItem, TmsSettings


def onedrive_running() -> Optional[bool]:
    """True/False on Windows (OneDrive.exe in the process list); None where it can't be told."""
    raise NotImplementedError


def run_checks(settings: TmsSettings, now: Optional[dt.datetime] = None) -> List[CheckItem]:
    """Archive folder, Outbox, Receipts, OneDrive, Delivery, Disk space, in that order."""
    raise NotImplementedError
