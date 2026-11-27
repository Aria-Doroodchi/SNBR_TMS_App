"""The one bridge between the dispatch window and the ``dispatch/`` backend.

Holds the session: settings, the loaded roster and report index, the ledger,
the current worklist and the batch being worked. Sending happens outside the
app; the controller records what the operator declares sent -- in the ledger,
and, when the hand-off list is configured, in ``sent_by_sri.jsonl`` too, which
is how the lab's app learns a visit is done. Every method here is
synchronous; the window runs the slow ones (``load``, ``prepare_batch``) on a
thread and marshals results back with ``after(0, ...)``.
"""

from __future__ import annotations

from pathlib import Path

from dispatch import settings as ds
from dispatch.batch import Batch, BatchEntry, Part, mark_sent, write_batch
from dispatch.handoff_link import (
    HandoffRow, awaiting_keys, backfill_sent, handoff_rows, missing_reports, visit_key_of,
)
from dispatch.ledger import Ledger
from dispatch_gui import path_status as ps
from dispatch.report_index import ReportIndex, scan_reports
from dispatch.roster import Roster, load_roster
from dispatch.worklist import Worklist, WorklistItem, build_worklist, ensure_initialised
from handoff.visit_list import HandoffState, SriList, read_state


class DispatchController:
    def __init__(self):
        self.settings: dict = ds.load_settings()
        self.roster: Roster | None = None
        self.index: ReportIndex | None = None
        self.ledger: Ledger | None = None
        self.worklist: Worklist | None = None
        self.batch: Batch | None = None
        self.seeded_on_first_run: int = 0
        # The hand-off list: its last replay, why it could not be read, how
        # many ledger sends were copied onto it at load, and any write that
        # failed since (the next load copies those across).
        self.handoff: HandoffState | None = None
        self.handoff_error: str = ""
        self.handoff_backfilled: int = 0
        self.handoff_write_errors: list[str] = []

    # -- settings ------------------------------------------------------------

    def missing_configuration(self) -> list[str]:
        """Human-readable names of the required settings still blank."""
        labels = {
            ds.KEY_ROSTER_PATH: "Enrolment workbook",
            ds.KEY_REPORTS_DIR: "Exported reports folder",
            ds.KEY_IDENTIFIED_DIR: "Identified reports folder",
            ds.KEY_LEDGER_PATH: "Ledger file",
        }
        return [label for key, label in labels.items() if not str(self.settings.get(key, "")).strip()]

    def validate(self, values: dict) -> list[str]:
        """Problems that must be fixed before *values* can be saved."""
        problems = []
        try:
            cap = int(values.get(ds.KEY_SIZE_CAP_MB, 20))
            if cap <= 0:
                problems.append("Size cap must be a positive number of MB")
        except (TypeError, ValueError):
            problems.append("Size cap must be a whole number of MB")
        conflicts = ds.sync_source_conflicts(
            values.get(ds.KEY_IDENTIFIED_DIR, ""), ds.analysis_app_sync_pairs(),
        )
        for source in conflicts:
            problems.append(
                f"Identified reports folder is inside a backup/sync source ({source}); "
                f"stamped PDFs would be copied automatically. Choose a folder outside it."
            )
        shared = ds.shared_folder_conflicts(
            values.get(ds.KEY_IDENTIFIED_DIR, ""),
            values.get(ds.KEY_REPORTS_DIR, ""),
            [values.get(ds.KEY_LAB_LIST_DIR, ""), values.get(ds.KEY_SRI_LIST_DIR, "")],
        )
        for folder in shared:
            problems.append(
                f"Identified reports folder is inside a folder shared with the lab ({folder}); "
                f"stamped PDFs carry names and MRNs. Choose a folder outside it."
            )
        roster = values.get(ds.KEY_ROSTER_PATH, "")
        if roster and not Path(roster).is_file():
            problems.append(f"Enrolment workbook not found: {roster}")
        reports = values.get(ds.KEY_REPORTS_DIR, "")
        if reports and not Path(reports).is_dir():
            problems.append(f"Exported reports folder not found: {reports}")
        for key, label in (
            (ds.KEY_LAB_LIST_DIR, "Lab's hand-off list folder"),
            (ds.KEY_SRI_LIST_DIR, "Sent list folder"),
        ):
            folder = values.get(key, "")
            if folder and not Path(folder).is_dir():
                problems.append(f"{label} not found: {folder}")
        sri_list = values.get(ds.KEY_SRI_LIST_DIR, "")
        for problem in (
            ps.folder_write_problem(values.get(ds.KEY_IDENTIFIED_DIR, ""), "Identified reports folder"),
            ps.folder_write_problem(values.get(ds.KEY_LEDGER_PATH, ""), "Ledger file", is_file=True),
            # The sent list is written to, and must already exist (checked above), so a folder that is there
            # but read-only is refused here too, as the status line says "Can't write here".
            ps.folder_write_problem(sri_list, "Sent list") if sri_list and Path(sri_list).is_dir() else None,
        ):
            if problem:
                problems.append(problem)
        return problems

    def save_settings(self, values: dict) -> list[str]:
        """Validate then persist; returns the problems (nothing saved if any)."""
        problems = self.validate(values)
        if problems:
            return problems
        ds.save_settings(**values)
        self.settings = ds.load_settings()
        return []

    # -- the hand-off list -------------------------------------------------------

    def handoff_configured(self) -> bool:
        return bool(
            str(self.settings.get(ds.KEY_LAB_LIST_DIR, "")).strip()
            or str(self.settings.get(ds.KEY_SRI_LIST_DIR, "")).strip()
        )

    def _sri_list(self) -> SriList | None:
        folder = str(self.settings.get(ds.KEY_SRI_LIST_DIR, "")).strip()
        return SriList(folder) if folder else None

    def _read_handoff(self) -> None:
        """Replay both sides' lists into ``self.handoff``; never raises.

        The worklist must load whatever state the synced folder is in, so a
        list that cannot be read is reported under Issues instead.
        """
        self.handoff, self.handoff_error = None, ""
        lab = str(self.settings.get(ds.KEY_LAB_LIST_DIR, "")).strip()
        if not self.handoff_configured():
            return
        if not lab:
            self.handoff_error = "the lab's list folder is not set"
            return
        try:
            self.handoff = read_state(lab, self.settings.get(ds.KEY_SRI_LIST_DIR, ""))
        except Exception as exc:
            self.handoff_error = f"{type(exc).__name__}: {exc}"

    def _backfill_handoff(self) -> None:
        """Copy ledger sends the list lacks onto it, then re-read it."""
        self.handoff_backfilled = 0
        sri = self._sri_list()
        if sri is None or self.handoff is None or self.ledger is None:
            return
        try:
            self.handoff_backfilled = backfill_sent(sri, self.handoff, self.ledger.state())
        except Exception as exc:
            self.handoff_write_errors.append(f"copying ledger sends to the list: {exc}")
            return
        if self.handoff_backfilled:
            self._read_handoff()

    def handoff_rows(self) -> list[HandoffRow]:
        return handoff_rows(self.handoff, self.index) if self.handoff is not None else []

    def handoff_summary(self) -> str:
        """One line above the Hand-off list table."""
        if not self.handoff_configured():
            return ("Not configured. Set the two hand-off folders in Settings to see the "
                    "lab's new-visit reports here and tell the lab what was sent.")
        if self.handoff is None:
            return f"The hand-off list could not be read: {self.handoff_error}"
        counts = self.handoff.counts()
        setup = self.handoff.setup
        lines = (
            f"{counts['exported']} waiting to be sent, {counts['sent']} sent, "
            f"{counts['closed']} closed."
        )
        if setup is not None:
            lines += (f" The lab set the list up on {setup.at[:10]}; "
                      f"{setup.visits} earlier visit(s) count as sent.")
        else:
            lines += " The lab has not set the list up yet."
        return lines

    # -- loading -------------------------------------------------------------

    def load(self) -> Worklist:
        """Read the roster, index the reports, replay the ledger. Slow: thread it."""
        s = self.settings
        self.roster = load_roster(
            s[ds.KEY_ROSTER_PATH], s[ds.KEY_ROSTER_SHEET],
            s[ds.KEY_COL_PATIENT_ID], s[ds.KEY_COL_PATIENT_NAME], s[ds.KEY_COL_MRN],
        )
        self.index = scan_reports(s[ds.KEY_REPORTS_DIR])
        self.ledger = Ledger(s[ds.KEY_LEDGER_PATH])
        self.handoff_write_errors = []
        self._read_handoff()
        self.seeded_on_first_run = ensure_initialised(
            self.ledger, self.index.reports, keep=awaiting_keys(self.handoff),
        )
        self.worklist = build_worklist(self.roster, self.index, self.ledger.state())
        self._backfill_handoff()
        self.batch = None
        return self.worklist

    def refresh_statuses(self) -> Worklist:
        """Re-read the ledger and the hand-off list (cheap) and rebuild the worklist."""
        if self.roster is None or self.index is None or self.ledger is None:
            return self.load()
        self.worklist = build_worklist(self.roster, self.index, self.ledger.state())
        self._read_handoff()
        return self.worklist

    # -- batch ---------------------------------------------------------------

    def prepare_batch(self, items: list[WorklistItem]) -> Batch:
        """Stamp and pack *items* into a batch folder. Slow: thread it."""
        s = self.settings
        self.batch = write_batch(
            items, s[ds.KEY_IDENTIFIED_DIR], int(s[ds.KEY_SIZE_CAP_MB]), ledger=self.ledger,
        )
        return self.batch

    def mark_sent(self, entries: list[BatchEntry]) -> list[tuple]:
        """Record *entries* of the current batch as sent (the operator's declaration).

        Each one the ledger records also goes onto the hand-off list, so the
        lab stops proposing that visit. A list write that fails is kept in
        ``handoff_write_errors``; the next load copies the send across.
        """
        results = mark_sent(self.ledger, self.batch, entries)
        sri = self._sri_list()
        if sri is not None:
            for entry, recorded, _ in results:
                key = visit_key_of(entry.item.report)
                if not recorded or key is None:
                    continue
                part = self.batch.part_of(entry)
                try:
                    sri.record_sent(
                        key, entry.item.report.path.name, sha256=entry.item.report.sha256,
                        run_id=self.batch.run_id, part=part.index,
                    )
                except Exception as exc:
                    self.handoff_write_errors.append(f"{key.label()}: {exc}")
        self.refresh_statuses()
        return results

    def mark_part_sent(self, part: Part) -> list[tuple]:
        return self.mark_sent(part.entries)

    def close_report(self, item: WorklistItem, reason: str) -> None:
        self.ledger.close(item.report, reason)
        sri = self._sri_list()
        key = visit_key_of(item.report)
        if sri is not None and key is not None:
            try:
                sri.record_closed(key, item.report.path.name, item.report.sha256, reason)
            except Exception as exc:
                self.handoff_write_errors.append(f"{key.label()}: {exc}")
        self.refresh_statuses()

    # -- text for the issues panel -----------------------------------------------

    def issues_lines(self) -> list[str]:
        wl = self.worklist
        if wl is None:
            return []
        lines: list[str] = []
        if self.seeded_on_first_run:
            lines.append(
                f"First run: {self.seeded_on_first_run} report(s) exported before this week "
                f"were closed without sending."
            )
        if wl.ledger_bad_lines:
            lines.append(f"Ledger: {wl.ledger_bad_lines} unreadable line(s) were skipped.")
        if self.handoff_error:
            lines.append(f"Hand-off list could not be read: {self.handoff_error}")
        if self.handoff is not None:
            if self.handoff.bad_lines:
                lines.append(f"Hand-off list: {self.handoff.bad_lines} unreadable line(s) were skipped.")
            for entry in missing_reports(self.handoff, self.index):
                lines.append(
                    f"The lab exported {entry.key.label()} ({entry.exported.file}) but it is not "
                    f"in the reports folder yet - OneDrive may still be syncing."
                )
        if self.handoff_backfilled:
            lines.append(
                f"Hand-off list: {self.handoff_backfilled} send(s) from the ledger were copied "
                f"onto it."
            )
        for problem in self.handoff_write_errors:
            lines.append(f"Hand-off list not updated ({problem}); it will be copied at the next load.")
        for p in wl.roster_problems:
            lines.append(f"Roster row {p.row}: {p.message} ({p.patient_id_raw or 'blank'})")
        for ident in wl.coverage_missing:
            lines.append(f"No report exported for {ident.key.label()} ({ident.name or 'no name'})")
        for path in wl.unrecognised:
            lines.append(f"Not a report, ignored: {Path(path).name}")
        return lines
