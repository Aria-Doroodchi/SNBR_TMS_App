"""Delivery status from the outbox, the receipts folder and state.json's ``last_send`` (see sender.py).

Read-only, and never raises on a missing or unreadable folder or file: a status page must not crash
because OneDrive is signed out.

* waiting   - bundle folders in the outbox (``SNBR-195_20261127`` or ``..._v2``) that hold a
              ``manifest.json`` and have no ``<receipts>/<bundle>.json``; age from the manifest's mtime.
* delivered - ``*.json`` receipts whose mtime is in the last 7 days.
* last send - ``state.json`` key ``last_send`` = ``{"at": ISO, "visits": [labels], "archive": name}``.
* failed    - state visits with ``fail_count >= MAX_ATTEMPTS``.
* expired   - state visits marked ``expired_undelivered`` (their bundle was removed from the outbox after
              RETENTION_DAYS without a receipt; Resend a visit... sends them again).

``attention_line`` (Welcome page) names, in this order, visits that could not be sent, visits that were
never delivered and bundles waiting too long; several lines are joined with a newline.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
from pathlib import Path
from typing import List, Optional

from . import MAX_ATTEMPTS, WAITING_WARN_DAYS
from .model import DeliveryStatus, TmsSettings, Visit, WaitingBundle

#: Welcome-page lines (the GUI shows them as they are).
ATTENTION_NOT_SET_UP = "TMS results: not set up, see Settings → TMS Results"
ATTENTION_WAITING = ("TMS results: {count} {visits} waiting for delivery since {since}, "
                     "see Settings → TMS Results")
ATTENTION_FAILED = "TMS results: {count} {visits} could not be sent, see Settings → TMS Results"
ATTENTION_EXPIRED = "TMS results: {count} {visits} {were} never delivered, see Settings → TMS Results"

BUNDLE_RE = re.compile(r"^[A-Z]+-\d+_\d{8}(?:_v\d+)?$")
_BASE_RE = re.compile(r"^([A-Z]+)-(\d+)_(\d{4})(\d{2})(\d{2})")
DELIVERED_WINDOW_DAYS = 7


def label_for_base(base: str) -> str:
    """``SNBR-195_20261127`` (or a bundle name) -> ``SNBR-195 (27 Nov 2026)``; the input if unparsable."""
    m = _BASE_RE.match(base or "")
    if not m:
        return base
    try:
        return Visit(m.group(1), int(m.group(2)),
                     dt.date(int(m.group(3)), int(m.group(4)), int(m.group(5)))).label
    except ValueError:
        return base


def _home() -> Optional[Path]:
    try:
        from . import sender

        return Path(sender.home_dir())
    except Exception:       # NotImplementedError while sender is not there, ImportError, ...
        env = os.environ.get("SNBR_TMS_SEND_HOME")
        return Path(env) if env else None


def _read_state() -> dict:
    home = _home()
    if home is None:
        return {}
    for name in ("state.json", "state.json.bak"):          # the .bak: the previous good copy
        try:
            data = json.loads((home / name).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            continue
        return data if isinstance(data, dict) else {}
    return {}


def _parse_when(value) -> Optional[dt.datetime]:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        when = dt.datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if when.tzinfo is not None:
        when = when.astimezone().replace(tzinfo=None)
    return when


def _mtime(path: Path) -> Optional[dt.datetime]:
    try:
        return dt.datetime.fromtimestamp(path.stat().st_mtime)
    except (OSError, ValueError, OverflowError):
        return None


def _waiting(outbox: Optional[Path], receipts: Optional[Path], now: dt.datetime) -> List[WaitingBundle]:
    if outbox is None:
        return []
    try:
        entries = sorted(outbox.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    found: List[WaitingBundle] = []
    for entry in entries:
        if not BUNDLE_RE.match(entry.name):
            continue
        manifest = entry / "manifest.json"
        try:
            if not entry.is_dir() or not manifest.is_file():
                continue
        except OSError:
            continue
        try:
            if receipts is not None and (receipts / f"{entry.name}.json").is_file():
                continue
        except OSError:
            pass
        written = _mtime(manifest)
        if written is None:
            continue
        found.append(WaitingBundle(entry.name, max(0.0, (now - written).total_seconds() / 86400.0)))
    return found


def _delivered(receipts: Optional[Path], now: dt.datetime) -> int:
    if receipts is None:
        return 0
    try:
        entries = list(receipts.glob("*.json"))
    except OSError:
        return 0
    cutoff = now - dt.timedelta(days=DELIVERED_WINDOW_DAYS)
    count = 0
    for entry in entries:
        written = _mtime(entry)
        if written is not None and written >= cutoff and written <= now + dt.timedelta(days=1):
            count += 1
    return count


def delivery_status(settings: TmsSettings, now: Optional[dt.datetime] = None) -> DeliveryStatus:
    now = now or dt.datetime.now()
    status = DeliveryStatus()
    status.waiting = _waiting(settings.outbox_dir, settings.receipts_dir, now)
    status.delivered_7d = _delivered(settings.receipts_dir, now)

    state = _read_state()
    last = state.get("last_send")
    if isinstance(last, dict):
        status.last_send_at = _parse_when(last.get("at"))
        visits = last.get("visits")
        if isinstance(visits, list):
            status.last_send_visits = [str(v) for v in visits]
    visits = state.get("visits")
    if isinstance(visits, dict):
        for base in sorted(visits):
            entry = visits[base]
            try:
                failures = int(entry.get("fail_count", 0) or 0) if isinstance(entry, dict) else 0
            except (TypeError, ValueError):
                failures = 0
            if failures >= MAX_ATTEMPTS:
                status.failed.append(label_for_base(str(base)))
            if isinstance(entry, dict) and entry.get("expired_undelivered"):
                status.expired.append(label_for_base(str(base)))
    return status


def _visits(count: int) -> str:
    return "visit" if count == 1 else "visits"


def attention_line(settings: TmsSettings, now: Optional[dt.datetime] = None) -> Optional[str]:
    """Welcome page line(s), only when something needs attention (newline-joined, in this order):
    "TMS results: 1 visit could not be sent, see Settings → TMS Results" (a visit that failed
    MAX_ATTEMPTS times), "TMS results: 2 visits were never delivered, see Settings → TMS Results" (bundles
    removed after RETENTION_DAYS without a receipt), "TMS results: 2 visits waiting for delivery since
    25 Nov, see Settings → TMS Results" (a bundle waiting > WAITING_WARN_DAYS); or "TMS results: not set
    up, see Settings → TMS Results" (not configured). None otherwise."""
    now = now or dt.datetime.now()
    if not settings.configured:
        return ATTENTION_NOT_SET_UP
    lines = []
    st = delivery_status(settings, now)
    if st.failed:
        lines.append(ATTENTION_FAILED.format(count=len(st.failed), visits=_visits(len(st.failed))))
    if st.expired:
        n = len(st.expired)
        lines.append(ATTENTION_EXPIRED.format(count=n, visits=_visits(n), were="was" if n == 1 else "were"))
    oldest = st.oldest_waiting_days
    if oldest > WAITING_WARN_DAYS:
        since = now - dt.timedelta(days=oldest)
        lines.append(ATTENTION_WAITING.format(count=len(st.waiting), visits=_visits(len(st.waiting)),
                                              since=f"{since.day} {since:%b}"))
    return "\n".join(lines) if lines else None
