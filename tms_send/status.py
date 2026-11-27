"""Delivery status (stub; agent B fills it) from the outbox, the receipts folder and state.json's
``last_send`` (see sender.py). Read-only."""

from __future__ import annotations

import datetime as dt
from typing import Optional

from .model import DeliveryStatus, TmsSettings


def delivery_status(settings: TmsSettings, now: Optional[dt.datetime] = None) -> DeliveryStatus:
    raise NotImplementedError


def attention_line(settings: TmsSettings, now: Optional[dt.datetime] = None) -> Optional[str]:
    """Welcome page line, only when something needs attention:
    "TMS results: 2 visits waiting for delivery since 25 Nov, see Settings → TMS Results" (a bundle
    waiting > WAITING_WARN_DAYS) or "TMS results: not set up, see Settings → TMS Results"
    (not configured). None otherwise."""
    raise NotImplementedError
