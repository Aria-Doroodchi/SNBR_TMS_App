"""From the analysis app's DataFrame to the visits a hand-off run must report.

Pure functions over the wide DataFrame and a replayed :class:`HandoffState`;
the controller does the loading and the drawing. Imported by the analysis app
only -- it needs pandas, which the dispatch app's list code does not.

Rules (each one the lab's choice, October 2026)
-----------------------------------------------
* A **visit** is one ``(participant number, visit date)``; its recording
  targets (several rows) are one report. Its key takes the study exactly as the
  report file name spells it, so the dispatch app derives the same key from the
  file alone.
* **Patients only.** The visit's own rows decide (``Patient`` if any row says
  so, else ``Control`` if any does); with neither, the participant's latest
  typed visit. Controls and visits with no subject type get no report.
* **Which graph menu**: the participant's visits on or before this one, counted
  per study (a visit naming no study matches any). One visit -> the one-visit
  menu; two or more -> the other.
* **A waiting report is left alone** unless the visit's data changed since it
  was exported -- its source files, or which columns hold a value -- and then
  it is rebuilt over the same file.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime

import pandas as pd

from handoff.visit_list import (
    STATUS_EXPORTED, STATUS_SKIPPED, HandoffState, VisitKey,
)
from processing.cohort_filters import participant_study
from reports.export_naming import default_report_stem, sanitize_token

DATE_FMT = "%d/%m/%Y"

MENU_ONE_VISIT = "one_visit"
MENU_MULTI_VISIT = "multi_visit"
MENU_LABELS = {
    MENU_ONE_VISIT: "one visit",
    MENU_MULTI_VISIT: "two or more visits",
}

SKIP_CONTROL = "control"
SKIP_UNTYPED = "no subject type"


@dataclass(frozen=True)
class DataVisit:
    key: VisitKey
    participant_id: int
    visit_date: datetime
    study: str | None           # as the data names it; drives the file name
    subject_type: str | None    # "Patient", "Control" or None
    visit_number: int           # 1 = the participant's first visit
    fingerprint: str
    report_name: str            # report_<Study>_<ID>_<YYYYMMDD>.pdf

    @property
    def is_patient(self) -> bool:
        return self.subject_type == "Patient"

    @property
    def menu(self) -> str:
        return MENU_ONE_VISIT if self.visit_number <= 1 else MENU_MULTI_VISIT

    @property
    def skip_reason(self) -> str:
        """Why this visit gets no report; ``""`` for a patient."""
        if self.is_patient:
            return ""
        return SKIP_CONTROL if self.subject_type == "Control" else SKIP_UNTYPED


def _type_of(values) -> str | None:
    seen = {str(v).strip().lower() for v in values if isinstance(v, str) and v.strip()}
    if "patient" in seen:
        return "Patient"
    if "control" in seen:
        return "Control"
    return None


def _source_names(values) -> list[str]:
    """Base names of every file behind a visit (``source_file`` is ``"; "``-joined)."""
    names = set()
    for value in values:
        if not isinstance(value, str):
            continue
        for part in value.split(";"):
            part = part.strip()
            if part:
                names.add(part.replace("\\", "/").rsplit("/", 1)[-1])
    return sorted(names)


def _filled_mask(df: pd.DataFrame) -> pd.DataFrame:
    """True where a cell holds a value; blank strings count as empty."""
    filled = df.notna()
    for column in df.columns:
        if df[column].dtype == object:
            filled[column] &= df[column].astype("string").fillna("").str.strip().ne("")
    return filled


def fingerprint_of(files: list[str], columns: list[str]) -> str:
    payload = json.dumps({"files": sorted(files), "columns": sorted(columns)})
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _studies_match(a: str, b: str) -> bool:
    return a == b or not a or not b


def data_visits(df: pd.DataFrame) -> list[DataVisit]:
    """Every dated visit in *df*, sorted by date then key."""
    if df is None or df.empty or "ID" not in df.columns or "Date" not in df.columns:
        return []
    ids = pd.to_numeric(df["ID"], errors="coerce")
    dates = df["Date"].astype("string").fillna("").str.strip()
    usable = ids.notna() & dates.ne("")
    frame = df[usable]
    ids, dates = ids[usable].astype(int), dates[usable]
    filled = _filled_mask(frame)

    raw = []
    for (pid, date_str), rows in frame.groupby([ids, dates], sort=False):
        try:
            when = datetime.strptime(date_str, DATE_FMT)
        except ValueError:
            continue
        study = participant_study(df, pid, visit_date=date_str)
        stem = default_report_stem(study, pid, date_str)
        present = filled.loc[rows.index].any()
        columns = [str(c) for c in present.index[present]]
        files = _source_names(rows["source_file"]) if "source_file" in rows.columns else []
        types = rows["Subject_type"] if "Subject_type" in rows.columns else []
        raw.append({
            "pid": int(pid), "when": when, "study": study,
            "key": VisitKey.make(sanitize_token(study), pid, when),
            "type": _type_of(types),
            "fingerprint": fingerprint_of(files, columns),
            "report_name": f"{stem}.pdf",
        })

    def same_participant(a: dict, b: dict) -> bool:
        return a["pid"] == b["pid"] and _studies_match(a["key"].study, b["key"].study)

    visits = []
    for item in raw:
        history = [o for o in raw if same_participant(item, o)]
        subject_type = item["type"]
        if subject_type is None:
            typed = [o for o in history if o["type"] is not None]
            if typed:
                subject_type = max(typed, key=lambda o: o["when"])["type"]
        number = len({o["when"] for o in history if o["when"] <= item["when"]})
        visits.append(DataVisit(
            key=item["key"], participant_id=item["pid"], visit_date=item["when"],
            study=item["study"], subject_type=subject_type, visit_number=number,
            fingerprint=item["fingerprint"], report_name=item["report_name"],
        ))
    visits.sort(key=lambda v: (v.visit_date, v.key))
    return visits


@dataclass
class RunPlan:
    """What one press of "Prepare reports for new visits" has to do."""

    export: list[DataVisit] = field(default_factory=list)        # build these reports
    regenerate: list[DataVisit] = field(default_factory=list)    # ...of which exported before
    waiting: list[DataVisit] = field(default_factory=list)       # exported, unchanged, unsent
    done: list[DataVisit] = field(default_factory=list)          # sent, closed or baseline
    newly_skipped: list[tuple[DataVisit, str]] = field(default_factory=list)
    still_skipped: list[tuple[DataVisit, str]] = field(default_factory=list)


def plan_run(visits: list[DataVisit], state: HandoffState) -> RunPlan:
    plan = RunPlan()
    for visit in visits:
        entry = state.entry(visit.key)
        status = entry.status if entry is not None else ""
        if entry is not None and entry.done:
            plan.done.append(visit)
        elif status == STATUS_EXPORTED:
            if entry.exported.fingerprint == visit.fingerprint:
                plan.waiting.append(visit)
            else:
                plan.export.append(visit)
                plan.regenerate.append(visit)
        elif visit.is_patient:
            plan.export.append(visit)
        else:
            reason = visit.skip_reason
            if status == STATUS_SKIPPED and entry.skipped_reason == reason:
                plan.still_skipped.append((visit, reason))
            else:
                plan.newly_skipped.append((visit, reason))
    return plan


def choose_graphs(
    menu_keys: list[str], available_keys: list[str],
) -> tuple[list[str], list[str], bool]:
    """``(keys to draw, menu graphs with no data, fell back)``.

    The menu minus what this visit has no data for -- the same rule Quick
    Start applies to its saved selection, including the fallback to every
    available graph when nothing on the menu applies, rather than a report
    that is a lone cover page.
    """
    if not menu_keys:
        return list(available_keys), [], False
    missing = [k for k in menu_keys if k not in available_keys]
    wanted = [k for k in menu_keys if k in available_keys]
    if wanted:
        return wanted, missing, False
    return list(available_keys), missing, True
