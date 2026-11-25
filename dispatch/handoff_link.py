"""The dispatch app's side of the hand-off list (see ``handoff/``).

The analysis app exports a report for each new patient visit and lists it in
``exported_by_lab.jsonl``; this app writes ``sent_by_sri.jsonl`` as the
operator marks reports sent, which is how the lab learns a visit is done.
Both files key a visit by ``(study, number, visit date)`` -- what the report's
file name says -- so nothing here needs the roster, and nothing written names
a patient.

The ledger stays this app's own record. The hand-off list mirrors the sends
the operator declares, and :func:`backfill_sent` copies across any the ledger
holds that the list lacks (a list configured after some sends, or a write
that failed while OneDrive held the file), so the two cannot drift apart.
"""

from __future__ import annotations

from dataclasses import dataclass

from dispatch.identity import ParticipantKey
from dispatch.ledger import LedgerState
from dispatch.report_index import ReportFile, ReportIndex
from handoff.visit_list import (
    STATUS_EXPORTED, STATUS_LABELS, HandoffState, SriList, VisitEntry, VisitKey,
)


def visit_key_of(report: ReportFile) -> VisitKey | None:
    """The hand-off key of *report*; ``None`` for a legacy name without a date."""
    if report.visit_date is None:
        return None
    return VisitKey.make(report.key.study, report.key.number, report.visit_date)


def ledger_key_of(key: VisitKey) -> tuple[ParticipantKey, str]:
    """The ledger's ``(participant, visit token)`` for a hand-off key."""
    return ParticipantKey(key.study, key.number), key.visit


def awaiting_keys(state: HandoffState | None) -> set[tuple[ParticipantKey, str]]:
    """Visits the lab exported that SRI has not dealt with, in ledger form.

    The ledger's first run closes every report exported before this week; a
    report the lab handed over for sending must not be closed that way.
    """
    if state is None:
        return set()
    return {ledger_key_of(entry.key) for entry in state.awaiting()}


def backfill_sent(sri: SriList, state: HandoffState, ledger_state: LedgerState) -> int:
    """Copy each visit the ledger has a send for, and the list lacks, onto the list.

    Per visit, not per file: a re-export of a visit already sent is a
    revision in the ledger, but for the lab the visit is done. The earliest
    declaration is copied, with its original time and user. A legacy report
    name without a visit date has no hand-off key and is left out. Returns how
    many lines were written.
    """
    written = 0
    for (participant, token), visit in sorted(ledger_state.visits.items()):
        if not visit.sent or token == "unknown":
            continue
        key = VisitKey.make(participant.study, participant.number, token)
        entry = state.entry(key)
        if entry is not None and entry.sent is not None:
            continue
        sha256, record = min(visit.sent.items(), key=lambda pair: pair[1].at)
        sri.record_sent(
            key, record.source_file, sha256=sha256, run_id=record.run_id,
            part=record.part, at=record.at, user=record.user,
        )
        written += 1
    return written


@dataclass
class HandoffRow:
    """One visit the lab exported, as the Hand-off list tab shows it."""

    visit: str
    status: str
    exported: str
    sent: str
    in_folder: bool
    file: str


def handoff_rows(state: HandoffState, index: ReportIndex | None) -> list[HandoffRow]:
    present = {r.path.name.lower() for r in index.reports} if index is not None else set()
    rows = []
    for entry in state.tracked():
        sent = entry.sent
        closed = entry.closed
        if sent is not None:
            sent_text = f"{sent.at[:10]} by {sent.user}"
        elif closed is not None:
            sent_text = f"closed {closed.at[:10]} by {closed.user}"
        else:
            sent_text = ""
        rows.append(HandoffRow(
            visit=entry.key.label(),
            status=STATUS_LABELS[entry.status],
            exported=entry.exported.at[:16].replace("T", " "),
            sent=sent_text,
            in_folder=entry.exported.file.lower() in present,
            file=entry.exported.file,
        ))
    return rows


def missing_reports(state: HandoffState, index: ReportIndex | None) -> list[VisitEntry]:
    """Visits waiting at SRI whose PDF is not in the reports folder (yet)."""
    if index is None:
        return []
    present = {r.path.name.lower() for r in index.reports}
    return [
        entry for entry in state.awaiting()
        if entry.status == STATUS_EXPORTED and entry.exported.file.lower() not in present
    ]
