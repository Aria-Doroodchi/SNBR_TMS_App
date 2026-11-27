"""Tests for tms_send.exporter and tms_send.sender (TMS result bundles built inside the app).

Ported from the outreach repo's tests/test_v2_tms_export.py (the standalone exporter's tests); the tests
of its command line, watch loop, JSON settings and instance lock were dropped with those features.
Everything runs on synthetic data in temporary folders; matplotlib uses the Agg backend (no windows).

The bundle-reader checks (``snbr_core.tms_results``, the clinic side) run only when the outreach repo
is found (``$SNBR_OUTREACH_REPO``, else ``~/Projects/SNBR_outreach``); it is imported read-only, without
writing byte code into it.
"""

import csv
import datetime as dt
import hashlib
import json
import logging
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot  # noqa: E402

import pandas as pd  # noqa: E402
import pytest  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import tms_send  # noqa: E402
from tms_send import exporter as ex  # noqa: E402
from tms_send import sender as snd  # noqa: E402
from tms_send._v2 import load_v2  # noqa: E402
from tms_send.model import (LEVEL_ERROR, LEVEL_INFO, LEVEL_OK, REASON_CHANGED, REASON_NEW,  # noqa: E402
                            SendPlan, TmsSettings, Visit)

try:
    import pypdf  # noqa: E402
except ImportError:                                        # pragma: no cover
    pypdf = None

V2H = load_v2()

NAME = "Zelda Quimby"
MRN = "7654321"
HEALTH_CARD = "1234-567-890"
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
START = dt.date(2026, 11, 1)


# ----------------------------------------------------------------------------- isolation

@pytest.fixture(autouse=True)
def _isolate_home(tmp_path, monkeypatch):
    """state.json and the log go to a throwaway folder for every test; log handlers are dropped after."""
    monkeypatch.setenv(snd.HOME_ENV, str(tmp_path / "tms_send_home"))
    yield
    # plot_measure_profile leaves its figure open when a visit has no T-SICI (app code, not ours)
    matplotlib.pyplot.close("all")
    lg = logging.getLogger(snd.LOGGER_NAME)
    for h in [h for h in lg.handlers if getattr(h, "_tms_send", False)]:
        lg.removeHandler(h)
        h.close()


def _reader():
    """``snbr_core.tms_results`` from the outreach repo, or None."""
    try:
        from snbr_core import tms_results
        return tms_results
    except ImportError:
        pass
    repo = Path(os.environ.get("SNBR_OUTREACH_REPO") or Path.home() / "Projects" / "SNBR_outreach")
    if not (repo / "snbr_core" / "tms_results.py").is_file():
        return None
    sys.dont_write_bytecode = True                        # read-only: no __pycache__ in that repo
    if str(repo) not in sys.path:
        sys.path.append(str(repo))                        # appended: the app's own packages win
    try:
        from snbr_core import tms_results
        return tms_results
    except Exception:                                     # noqa: BLE001
        return None


def _need_reader(case):
    tr = _reader()
    if tr is None:
        case.skipTest("snbr_core.tms_results (outreach repo) not found")
    return tr


def _need_pypdf(case):
    if pypdf is None:
        case.skipTest("pypdf not installed")


# ----------------------------------------------------------------------------- synthetic archive

def _columns():
    return V2H.output_column_order()


def _tsici_cols():
    return [c for c in _columns() if c.startswith("T_SICI_") and c.endswith("ms")]


def _row(**kw):
    row = {c: "" for c in _columns()}
    row.update(kw)
    return row


def _tsici_values(base):
    return {c: round(base + 2.0 * i, 2) for i, c in enumerate(_tsici_cols())}


CMAP_JSON = json.dumps([
    {"nerve_site": "L Ulnar - FDI / Wrist", "muscle": "FDI", "latency_ms": 2.5, "amplitude_mv": 15.1},
    {"nerve_site": "R Ulnar - FDI / Wrist", "muscle": "FDI", "latency_ms": 2.8, "amplitude_mv": 17.9},
])
MUNIX_JSON = json.dumps([{"num_sip": 20, "a": 300, "alpha": 0.5, "munix": 150, "musix": 55}])


def synthetic_rows(extra_source=("SNBR-195-TP3C61120A.MEM",), cmap=CMAP_JSON, munix=MUNIX_JSON):
    rows = []
    # reference cohorts, one visit each in 2025
    for i in range(12):
        rows.append(_row(Study="SNBR", ID=10 + i, Date="05/03/2025", Age=60 + i, Sex="M" if i % 2 else "F",
                         Subject_type="Control", Stimulated_cortex="L", Muscle="FDI", Recorded_side="Right",
                         source_file=f"SNBR-{10 + i}-CTRL.MEM", **_tsici_values(104 + i % 5)))
    for i in range(12):
        rows.append(_row(Study="SNBR", ID=40 + i, Date="06/03/2025", Age=58 + i, Sex="M" if i % 2 else "F",
                         Subject_type="Patient", Stimulated_cortex="L", Muscle="FDI", Recorded_side="Right",
                         source_file=f"SNBR-{40 + i}-ALS.MEM", **_tsici_values(98 + i % 6)))
    # the visit under test: SNBR-195 on 2026-11-20 (one row per recording, no cortex given, so the
    # profile legend would print the file names)
    for k, src in enumerate(extra_source):
        rows.append(_row(Study="SNBR", ID=195, Date="20/11/2026", Age=61, Sex="F", Subject_type="Patient",
                         Muscle="FDI", Recorded_side="Right", source_file=src,
                         CMAP_table=cmap if k == 0 else "", MUNIX_table=munix if k == 0 else "",
                         **_tsici_values(101 + k)))
    # a visit with only T-SICI (no CMAP / MUNIX) and one with nothing but an RMT
    rows.append(_row(Study="SNBR", ID=196, Date="21/11/2026", Age=55, Sex="M", Subject_type="Control",
                     Muscle="FDI", Recorded_side="Right", source_file="SNBR-196-X.MEM", **_tsici_values(107)))
    rows.append(_row(Study="SNBR", ID=197, Date="22/11/2026", Age=70, Sex="M", Subject_type="Patient",
                     Muscle="FDI", Recorded_side="Right", source_file="SNBR-197-Y.MEM", RMT50=44))
    # an earlier visit of 195 (before the start date) and another study sharing the number 195
    rows.append(_row(Study="SNBR", ID=195, Date="10/10/2026", Age=61, Sex="F", Subject_type="Patient",
                     Muscle="FDI", Recorded_side="Right", source_file="SNBR-195-EARLIER.MEM", **_tsici_values(100)))
    rows.append(_row(Study="NIALS", ID=195, Date="20/11/2026", Age=33, Sex="M", Subject_type="Patient",
                     Muscle="FDI", Recorded_side="Right", source_file="NIALS-195-OTHER.MEM", **_tsici_values(120)))
    return rows


def write_archive(path, rows):
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=_columns() + [k for k in rows[0] if k not in _columns()])
        w.writeheader()
        for r in rows:
            w.writerow(r)
    return path


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def write_receipt(receipts, bundle_dir, **extra):
    """A receipt as snbr_core.tms_results writes it (``_receipt_body`` + received_at/by)."""
    bundle_dir = Path(bundle_dir)
    body = {"schema": 1, "bundle": bundle_dir.name, "study": "SNBR", "participant_id": "195",
            "visit_date": "2026-11-20", "version": 1,
            "manifest_sha256": sha256(bundle_dir / "manifest.json"),
            "received_at": "2026-11-27T10:00:00", "received_by": "CLINIC-PC"}
    body.update(extra)
    path = Path(receipts) / f"{bundle_dir.name}.json"
    path.write_text(json.dumps(body), encoding="utf-8")
    return path


def bundle_bytes(folder):
    return b"".join(p.read_bytes() for p in sorted(Path(folder).iterdir()))


def pdf_text(path):
    return "\n".join(page.extract_text() or "" for page in pypdf.PdfReader(str(path)).pages)


def png_size(path):
    data = Path(path).read_bytes()
    return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")


class TmsExportTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="tms_send_test_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.outbox = self.tmp / "SNBR_TMS_Outbox"
        self.receipts = self.tmp / "SNBR_TMS_Receipts"
        self.outbox.mkdir()
        self.receipts.mkdir()
        self.csv = write_archive(self.tmp / "archive.csv", synthetic_rows())
        self.df = V2H.load_existing_csv(self.csv)


# ----------------------------------------------------------------------------- pure helpers

class CmapMemTests(TmsExportTestCase):
    """The MEM's CMAP(baseline/peak)(mV) line (column CMAP_baseline_peak_mV)."""

    def _archive(self, values, cmap=CMAP_JSON, sides=None, sources=("SNBR-195-TP3C61120A.MEM",)):
        rows = synthetic_rows(extra_source=sources, cmap=cmap)
        k = 0
        for r in rows:
            if r.get("ID") == 195 and r.get("Study") == "SNBR" and r.get("Date") == "20/11/2026":
                r[ex.CMAP_BP_COLUMN] = values[k]
                if sides:
                    r["Recorded_side"] = sides[k]
                k += 1
        return V2H.load_existing_csv(write_archive(self.tmp / ("a%d.csv" % len(list(self.tmp.glob("a*.csv")))), rows))

    def _export(self, df, pid="SNBR-195", day="2026-11-20"):
        res = ex.export_bundle_result(df, pid, day, self.outbox, v2=V2H)
        return res, json.loads((res.path / "manifest.json").read_text(encoding="utf-8"))

    def test_table_and_mem_value(self):
        res, m = self._export(self._archive(["6.6"]))
        self.assertEqual(m["cmap_baseline_peak"], "6.6 mV")
        s1 = m["slides"][0]
        self.assertTrue(s1["has_data"])
        self.assertEqual(s1["caption"], "CMAP: 2 nerve/site recording(s) this visit. MEM CMAP (baseline/peak): 6.6 mV.")
        fig = ex._cover_figure("SNBR-195", dt.date(2026, 11, 20), "right", m["cmap_baseline_peak"])
        self.addCleanup(ex._close, fig)
        self.assertIn("CMAP (baseline/peak): 6.6 mV", ex._figure_texts(fig))

    def test_mem_value_without_a_cmap_table(self):
        res, m = self._export(self._archive(["6.6"], cmap=""))
        s1 = m["slides"][0]
        self.assertTrue(s1["has_data"])
        self.assertEqual(s1["caption"], ex.MEM_ONLY_CAPTION)
        self.assertIn("CMAP (baseline/peak) from the MEM: 6.6 mV", res.slides[0].texts)
        self.assertEqual(m["cmap_baseline_peak"], "6.6 mV")

    def test_neither_keeps_no_data_and_cover_says_not_recorded(self):
        res, m = self._export(self.df, "SNBR-196", "2026-11-21")
        self.assertEqual(m["cmap_baseline_peak"], "")
        self.assertEqual((m["slides"][0]["has_data"], m["slides"][0]["caption"]), (False, ex.NO_DATA_MESSAGE))
        fig = ex._cover_figure("SNBR-196", dt.date(2026, 11, 21), "", "")
        self.addCleanup(ex._close, fig)
        self.assertIn("CMAP (baseline/peak): Not recorded", ex._figure_texts(fig))

    def test_two_recordings_with_different_values_and_the_fallback_agrees(self):
        df = self._archive(["6.6", "7.0"], sides=["R", "L"],               # as the parser stores them
                           sources=("SNBR-195-A.MEM", "SNBR-195-B.MEM"))
        with self.assertLogs("tms_send", level="WARNING"):                 # sides conflict: no strongest arm
            _res, m = self._export(df)
        self.assertEqual(m["cmap_baseline_peak"], "Right FDI 6.6 mV, Left FDI 7 mV")
        rows = ex.visit_rows(ex.prepare_frame(V2H, df, "SNBR", 195), "SNBR", 195, dt.date(2026, 11, 20))
        self.assertEqual(ex._fallback_cmap_text(rows), m["cmap_baseline_peak"])
        with mock.patch.object(V2H, "cmap_text", None):                      # without _cmap_text
            self.assertEqual(ex.cmap_baseline_peak(V2H, rows), m["cmap_baseline_peak"])

    def test_archive_without_the_column_older_v2(self):
        df = self.df.drop(columns=[ex.CMAP_BP_COLUMN])
        _res, m = self._export(df)
        self.assertEqual(m["cmap_baseline_peak"], "")
        self.assertTrue(m["slides"][0]["has_data"])                          # the table is still there

    def test_reader_reads_the_mem_value(self):
        tr = _need_reader(self)
        _res, m = self._export(self._archive(["6.6"]))
        data = self.tmp / "data"
        data.mkdir()
        inbox = tr.ResultsInbox(data)
        inbox.initialise()
        shutil.copytree(_res.path, inbox.inbox_dir / _res.path.name)
        inbox.scan()
        b = inbox.for_visit({"tms_id": "SNBR-195", "date": "2026-11-20"})
        self.assertEqual((b.cmap_baseline_peak, tr.cmap_baseline_peak_label(b)), ("6.6 mV", "6.6 mV"))


class HelperTests(unittest.TestCase):
    def test_participant_and_dates(self):
        self.assertEqual(ex.parse_participant("SNBR-195"), ("SNBR", 195))
        self.assertEqual(ex.parse_participant("snbr 0195"), ("SNBR", 195))
        self.assertEqual(ex.parse_participant(195.0), ("SNBR", 195))
        self.assertEqual(ex.parse_participant("CTMS-0042"), ("CTMS", 42))
        # clinic IDs: the parser drops the "AA-" prefix when it reads a .MEM file (Study "CNP", ID 12)
        self.assertEqual(ex.parse_participant("AA-CNP-012"), ("CNP", 12))
        self.assertEqual(ex.parse_participant("aa cnp 12"), ("CNP", 12))
        self.assertEqual(ex.parse_participant("AA_CNP_0012"), ("CNP", 12))
        self.assertEqual(ex.parse_participant("AA-SNBR-235"), ("SNBR", 235))
        self.assertEqual(ex.parse_participant("AASNBR-68"), ("AASNBR", 68))
        self.assertEqual(ex.parse_participant("AA 195"), ("AA", 195))
        with self.assertRaises(ValueError):
            ex.parse_participant("Jane Doe")
        self.assertEqual(ex.parse_visit_date("2026-11-20"), dt.date(2026, 11, 20))
        self.assertEqual(ex.parse_visit_date("20/11/2026"), dt.date(2026, 11, 20))
        with self.assertRaises(ValueError):
            ex.parse_visit_date("yesterday")

    def test_names_and_versions(self):
        base = ex.bundle_base_name("SNBR", 195, dt.date(2026, 11, 20))
        self.assertEqual(base, "SNBR-195_20261120")
        self.assertEqual(Visit("SNBR", 195, dt.date(2026, 11, 20)).base, base)   # model agrees
        self.assertEqual(ex.bundle_name(base, 1), base)
        self.assertEqual(ex.bundle_name(base, 3), base + "_v3")
        with tempfile.TemporaryDirectory() as t:
            out, rec = Path(t, "o"), Path(t, "r")
            out.mkdir()
            rec.mkdir()
            self.assertEqual(ex.next_version(out, base), 1)
            (out / base).mkdir()
            (out / (base + "_v2")).mkdir()
            (out / "SNBR-196_20261120").mkdir()
            self.assertEqual(ex.next_version(out, base), 3)
            (rec / (base + "_v5.json")).write_text("{}")
            self.assertEqual(ex.next_version(out, base, rec), 6)
            self.assertEqual(ex.next_version(out, base, rec, floor=9), 10)

    def test_study_matching(self):
        self.assertTrue(ex.study_matches("SNBR", "SNBR"))
        self.assertTrue(ex.study_matches("AASNBR", "SNBR"))
        self.assertTrue(ex.study_matches(float("nan"), "SNBR"))
        self.assertFalse(ex.study_matches("NIALS", "SNBR"))
        self.assertFalse(ex.study_matches("", "NIALS"))

    def test_audit_text(self):
        ex.audit_text(["SNBR-195 | 20/11/2026 | T-SICI", "108.80 +/- 8.70", "n=115"])
        for bad in ("MRN 7654321", "card 1234-567-890", "12345678"):
            with self.assertRaises(ex.IdentityLeak):
                ex.audit_text([bad])
        with self.assertRaises(ex.IdentityLeak):
            ex.audit_text(["hello Zelda"], forbidden_terms=["zelda"])

    def test_display_label_is_the_full_id_but_names_and_folders_keep_the_short_form(self):
        self.assertEqual(ex.display_label("CNP", 1), "AA-CNP-001")
        self.assertEqual(ex.display_label("SNBR", 195), "AA-SNBR-195")
        self.assertEqual(ex.display_label("CTMS", 42), "CTMS-042")           # no clinic prefix
        self.assertEqual(ex.label_for("CNP", 1), "CNP-001")
        self.assertEqual(ex.bundle_base_name("CNP", 1, dt.date(2026, 11, 20)), "CNP-001_20261120")
        self.assertEqual(ex.bundle_base_name("SNBR", 195, dt.date(2026, 11, 20)),
                         "SNBR-195_20261120")

    def test_generator_names_the_app_and_only_an_archive_saved_in_this_run(self):
        g = ex.generator_text("df_20261127101500.csv", saved_this_run=True)
        self.assertTrue(g.startswith(f"SNBR_TMS_App tms_send {tms_send.__version__}"), g)
        self.assertTrue(g.endswith(" / archive df_20261127101500.csv"), g)
        # not written by save_archive in this run (Send now / Resend, or any other file): never named
        self.assertTrue(ex.generator_text("df_20261127101500.csv").endswith("archive (other file)"))
        self.assertTrue(ex.generator_text("C:/x/SNBR_MEM_parsed_20261123090000.csv",
                                          saved_this_run=True).endswith("archive (other file)"))
        for unsafe in ("Zelda_Quimby_7654321.csv", "df_Quimby.csv", "notes.csv", "df_20261127101500.csv.bak",
                       "df_12345678901234.csv", "df_20261399101500.csv", "df_7654321000000.csv"):
            g = ex.generator_text(unsafe, saved_this_run=True)
            self.assertTrue(g.endswith("archive (other file)"), (unsafe, g))
            self.assertNotIn("Quimby", g)
            self.assertNotIn("7654321", g)
        self.assertNotIn("archive", ex.generator_text(""))
        # the log's rule: the app's own names with a real timestamp, else "(other file)"
        self.assertEqual(ex.log_archive_name("SNBR_MEM_parsed_20261123090000.csv"),
                         "SNBR_MEM_parsed_20261123090000.csv")
        self.assertEqual(ex.log_archive_name("df_12345678901234.csv"), "(other file)")
        self.assertEqual(ex.log_archive_name("Zelda_Quimby.csv"), "(other file)")


# ----------------------------------------------------------------------------- slides

class SlideTests(TmsExportTestCase):
    def test_four_slides_with_data(self):
        slides = ex.build_slides(self.df, "SNBR-195", "2026-11-20", v2=V2H)
        try:
            self.assertEqual([s.key for s in slides],
                             ["cmap_table", "munix_table", "profile__t_sici", "t_sici_overall"])
            self.assertEqual([s.filename for s in slides],
                             ["slide_01_cmap.png", "slide_02_munix.png", "slide_03_tsici_profile.png",
                              "slide_04_tsici_cohort.png"])
            self.assertTrue(all(s.has_data for s in slides), [(s.key, s.error) for s in slides])
            titles = " ".join(" ".join(s.texts) for s in slides)
            self.assertIn("SNBR-195", titles)
            self.assertIn("Controls", titles)
            self.assertTrue(any("Ulnar" in t for t in slides[0].texts), "table cell text is audited too")
        finally:
            for s in slides:
                ex._close(s.figure)

    def test_missing_cmap_and_munix_give_message_slides(self):
        slides = ex.build_slides(self.df, "SNBR-196", "2026-11-21", v2=V2H)
        try:
            flags = {s.key: s.has_data for s in slides}
            self.assertEqual(flags, {"cmap_table": False, "munix_table": False,
                                     "profile__t_sici": True, "t_sici_overall": True})
            cmap = slides[0]
            self.assertIn(ex.NO_DATA_MESSAGE, cmap.texts)
            self.assertEqual(cmap.caption, ex.NO_DATA_MESSAGE)
            self.assertEqual(slides[0].error, "")
        finally:
            for s in slides:
                ex._close(s.figure)

    def test_visit_without_tsici_has_no_data_slides(self):
        slides = ex.build_slides(self.df, "SNBR-197", "2026-11-22", v2=V2H)
        try:
            self.assertEqual([s.has_data for s in slides], [False] * 4)
            self.assertTrue(all(ex.NO_DATA_MESSAGE in s.texts for s in slides))
        finally:
            for s in slides:
                ex._close(s.figure)

    def test_unknown_visit_raises_and_writes_nothing(self):
        with self.assertRaises(ex.VisitNotFound):
            ex.export_bundle(self.df, "SNBR-195", "2026-01-01", self.outbox, v2=V2H)
        with self.assertRaises(ex.VisitNotFound):
            ex.export_bundle(self.df, "SNBR-999", "2026-11-20", self.outbox, v2=V2H)
        self.assertEqual(list(self.outbox.iterdir()), [])

    def test_other_study_with_the_same_number_is_not_mixed_in(self):
        # NIALS-195 on the same day has T-SICI ~120; SNBR-195's slides must show ~101-102
        slides = ex.build_slides(self.df, "SNBR-195", "2026-11-20", v2=V2H)
        try:
            self.assertIn("Patient: 1", slides[3].caption)
            value = float(slides[3].caption.split("Patient:")[1].split()[0])
            self.assertLess(value, 115)
        finally:
            for s in slides:
                ex._close(s.figure)


# ----------------------------------------------------------------------------- bundles

class BundleTests(TmsExportTestCase):
    def test_layout_manifest_and_hashes(self):
        _need_pypdf(self)
        result = ex.export_bundle_result(self.df, "SNBR-195", "2026-11-20", self.outbox, v2=V2H,
                                         archive_name="df_20261127101500.csv", archive_saved_this_run=True)
        path = result.path
        self.assertEqual(path, self.outbox / "SNBR-195_20261120")
        self.assertEqual(sorted(p.name for p in path.iterdir()),
                         ["manifest.json", "report.pdf", "slide_01_cmap.png", "slide_02_munix.png",
                          "slide_03_tsici_profile.png", "slide_04_tsici_cohort.png"])
        self.assertEqual([p.name for p in self.outbox.iterdir()], ["SNBR-195_20261120"],
                         "no .partial folder may be left behind")
        m = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(m["schema"], 1)
        self.assertEqual((m["study"], m["participant_id"], m["visit_date"], m["version"]),
                         ("SNBR", "195", "2026-11-20", 1))
        self.assertIn("SNBR_TMS_App", m["generator"])
        self.assertIn("archive df_20261127101500.csv", m["generator"])
        self.assertEqual(set(m), {"schema", "study", "participant_id", "visit_date", "version", "generated_at",
                                  "generator", "strongest_arm", "cmap_baseline_peak", "cohort", "slides",
                                  "pdf", "sha256", "data_hash"})
        self.assertEqual(m["data_hash"], "%d:%s" % (ex.HASH_SPEC, ex.visit_data_hash(
            self.df, "SNBR", 195, dt.date(2026, 11, 20))))
        self.assertEqual(m["pdf"], "report.pdf")
        self.assertEqual([s["key"] for s in m["slides"]],
                         ["cmap_table", "munix_table", "profile__t_sici", "t_sici_overall"])
        self.assertTrue(all(s["has_data"] for s in m["slides"]))
        self.assertEqual(sorted(m["sha256"]), sorted(p.name for p in path.iterdir() if p.name != "manifest.json"))
        for fname, digest in m["sha256"].items():
            self.assertEqual(sha256(path / fname), digest, fname)
        for p in path.glob("*.png"):
            self.assertEqual(p.read_bytes()[:8], PNG_MAGIC)
            w, h = png_size(p)
            self.assertGreater(w, 7.0 * 150, p.name)           # >= 150 dpi on a >= 7 inch figure
            self.assertLess(w, 10.0 * 200, p.name)
        reader = pypdf.PdfReader(str(path / "report.pdf"))
        self.assertGreaterEqual(len(reader.pages), 2)
        self.assertAlmostEqual(float(reader.pages[0].mediabox.width), 612, delta=1)      # letter portrait
        self.assertAlmostEqual(float(reader.pages[0].mediabox.height), 792, delta=1)
        # the manifest is the last file written
        newest = max(path.iterdir(), key=lambda p: p.stat().st_mtime_ns)
        self.assertEqual(newest.name, "manifest.json")
        self.assertEqual(ex.BUNDLE_FORMAT, 2)

    def test_versions_and_never_overwrite(self):
        p1 = ex.export_bundle(self.df, "SNBR-195", "2026-11-20", self.outbox, v2=V2H)
        p2 = ex.export_bundle(self.df, "SNBR-195", "2026-11-20", self.outbox, v2=V2H)
        p3 = ex.export_bundle(self.df, "SNBR-195", "2026-11-20", self.outbox, v2=V2H)
        self.assertEqual([p.name for p in (p1, p2, p3)],
                         ["SNBR-195_20261120", "SNBR-195_20261120_v2", "SNBR-195_20261120_v3"])
        self.assertEqual(json.loads((p3 / "manifest.json").read_text())["version"], 3)
        before = sha256(p2 / "manifest.json")
        with self.assertRaises(FileExistsError):
            ex.export_bundle(self.df, "SNBR-195", "2026-11-20", self.outbox, version=2, v2=V2H)
        self.assertEqual(sha256(p2 / "manifest.json"), before)
        # delivered versions (receipts) also count, even after the outbox copy was deleted
        shutil.rmtree(p3)
        (self.receipts / "SNBR-195_20261120_v3.json").write_text("{}")
        p4 = ex.export_bundle(self.df, "SNBR-195", "2026-11-20", self.outbox, receipts=self.receipts, v2=V2H)
        self.assertEqual(p4.name, "SNBR-195_20261120_v4")

    def test_missing_data_bundle(self):
        path = ex.export_bundle(self.df, "SNBR-196", "2026-11-21", self.outbox, v2=V2H)
        m = json.loads((path / "manifest.json").read_text())
        self.assertEqual([s["has_data"] for s in m["slides"]], [False, False, True, True])
        self.assertEqual(m["slides"][0]["caption"], ex.NO_DATA_MESSAGE)
        self.assertTrue((path / "slide_01_cmap.png").is_file(), "a no-data slide still has an image")

    def _with_clinic_visit(self):
        rows = synthetic_rows() + [_row(Study="CNP", ID=1, Date="20/11/2026", Age=64, Sex="M",
                                        Subject_type="Patient", Muscle="FDI", Recorded_side="Left",
                                        source_file="AA-CNP-001-X.MEM", CMAP_table=CMAP_JSON,
                                        MUNIX_table=MUNIX_JSON, **_tsici_values(103))]
        return V2H.load_existing_csv(write_archive(self.tmp / "clinic.csv", rows))

    def test_cover_and_titles_show_the_full_study_id_but_the_folder_name_does_not_change(self):
        # Display only: the bundle folder and manifest stay "CNP-001..." / study "CNP" /
        # participant_id "1" so that snbr_core.tms_results keeps matching them.
        import re
        _need_pypdf(self)
        tr = _reader()
        df = self._with_clinic_visit()
        for pid, short, full, other in (("AA-CNP-001", "CNP-001", "AA-CNP-001", "SNBR-001"),
                                        ("SNBR-195", "SNBR-195", "AA-SNBR-195", "AA-AA")):
            day = "2026-11-20"
            slides = ex.build_slides(df, pid, day, v2=V2H)
            try:
                texts = [t for s_ in slides for t in s_.texts]
            finally:
                for s_ in slides:
                    ex._close(s_.figure)
            self.assertTrue(any(full in t for t in texts), (full, texts))
            self.assertFalse([t for t in texts if other in t], (other, texts))
            bare = re.compile(r"(?<![A-Za-z0-9-])" + re.escape(short))
            self.assertFalse([t for t in texts if bare.search(t)], "the short form is not shown")
            with mock.patch.object(ex, "_cover_figure", wraps=ex._cover_figure) as cover:
                path = ex.export_bundle(df, pid, day, self.outbox, v2=V2H)
            self.assertEqual(path.name, "%s_20261120" % short)         # folder: unchanged form
            self.assertEqual(cover.call_args[0][0], full)               # the cover gets the full ID
            fig = ex._cover_figure(full, dt.date(2026, 11, 20))
            self.addCleanup(ex._close, fig)
            self.assertEqual(ex._figure_texts(fig)[:2], ["%s | TMS results" % full,
                                                         "Study ID: %s" % full])
            self.assertNotIn("AA-AA", pdf_text(path / "report.pdf"))
            m = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual((m["study"], m["participant_id"]), (short.split("-")[0], str(int(short.split("-")[1]))))
            self.assertNotIn("AA-", json.dumps(m))
            if tr is None:
                continue
            data = self.tmp / ("data_" + short)
            data.mkdir()
            inbox = tr.ResultsInbox(data)
            inbox.initialise()
            shutil.copytree(path, inbox.inbox_dir / path.name)
            inbox.scan()
            for tms_id in (full, short):
                b = inbox.for_visit({"tms_id": tms_id, "date": day})
                self.assertIsNotNone(b, tms_id)
                self.assertEqual(b.id_norm, tr.normalize_tms_id(full))
            self.assertEqual(inbox.problems, {})

    def test_strongest_arm_in_manifest_and_cover(self):
        path = ex.export_bundle(self.df, "SNBR-195", "2026-11-20", self.outbox, v2=V2H)
        m = json.loads((path / "manifest.json").read_text())
        self.assertEqual(m["strongest_arm"], "right")
        for arm, shown in (("right", "Right"), ("left", "Left"), ("", "Not recorded")):
            fig = ex._cover_figure("SNBR-195", dt.date(2026, 11, 20), arm)
            self.addCleanup(ex._close, fig)
            self.assertIn(f"Strongest arm: {shown}", ex._figure_texts(fig))

    def test_strongest_arm_missing_or_conflicting(self):
        rows = synthetic_rows(extra_source=("SNBR-195-A.MEM", "SNBR-195-B.MEM"))
        for r in rows:
            if r.get("ID") == 195 and r.get("Study") == "SNBR" and r.get("Date") == "20/11/2026":
                r["Recorded_side"] = "Left" if r["source_file"].endswith("B.MEM") else "Right"
        df = V2H.load_existing_csv(write_archive(self.tmp / "conflict.csv", rows))
        with self.assertLogs("tms_send", level="WARNING"):
            path = ex.export_bundle(df, "SNBR-195", "2026-11-20", self.outbox, v2=V2H)
        self.assertEqual(json.loads((path / "manifest.json").read_text())["strongest_arm"], "")
        rows = synthetic_rows()
        for r in rows:
            r["Recorded_side"] = ""
        df = V2H.load_existing_csv(write_archive(self.tmp / "noside.csv", rows))
        path = ex.export_bundle(df, "SNBR-196", "2026-11-21", self.outbox, v2=V2H)
        self.assertEqual(json.loads((path / "manifest.json").read_text())["strongest_arm"], "")

    def test_crashed_slide_has_a_caption(self):
        with mock.patch.object(V2H, "build_cmap_table_figure", side_effect=RuntimeError("boom")):
            path = ex.export_bundle(self.df, "SNBR-195", "2026-11-20", self.outbox, v2=V2H)
        m = json.loads((path / "manifest.json").read_text())
        self.assertFalse(m["slides"][0]["has_data"])
        self.assertEqual(m["slides"][0]["caption"], "Plot could not be generated.")

    def test_failed_export_leaves_no_partial_folder(self):
        with mock.patch.object(V2H, "render_figures_to_pdf", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                ex.export_bundle(self.df, "SNBR-195", "2026-11-20", self.outbox, v2=V2H)
        self.assertEqual(list(self.outbox.iterdir()), [])

    def test_missing_outbox_parent_is_an_error(self):
        with self.assertRaises(ex.ExportError):
            ex.export_bundle(self.df, "SNBR-195", "2026-11-20", self.tmp / "no" / "such" / "outbox", v2=V2H)

    def test_bundle_is_valid_for_the_reader(self):
        tr = _need_reader(self)
        ex.export_bundle(self.df, "SNBR-195", "2026-11-20", self.outbox, v2=V2H)
        ex.export_bundle(self.df, "SNBR-195", "2026-11-20", self.outbox, v2=V2H)
        data = self.tmp / "data"
        shutil.copytree(self.outbox, data / "tms_inbox")
        inbox = tr.ResultsInbox(data)
        inbox.initialise()
        inbox.scan()
        [bundle] = inbox.bundles()
        self.assertEqual(bundle.id_norm, tr.normalize_tms_id("SNBR-195"))
        self.assertEqual(bundle.version, 2)
        self.assertEqual(bundle.visit_date, dt.date(2026, 11, 20))
        self.assertEqual(len(bundle.slides), 4)
        self.assertEqual(inbox.problems, {})


# ----------------------------------------------------------------------------- slide 4 cohort

def _cnp_row(pid, base, **kw):
    row = dict(Study="CNP", ID=pid, Date="20/11/2026", Age=64, Sex="M", Subject_type="Patient",
               Muscle="FDI", Recorded_side="Right", source_file=f"AA-CNP-{pid:03d}-X.MEM",
               **_tsici_values(base))
    row.update(kw)
    return _row(**row)


class CohortTests(TmsExportTestCase):
    """Slide 4 compares clinic (CNP) patients with the SNBR cohorts."""

    def _slide4(self, rows, pid, day="2026-11-20"):
        df = V2H.load_existing_csv(write_archive(self.tmp / f"cohort_{len(rows)}.csv", rows))
        slides = ex.build_slides(df, pid, day, v2=V2H)
        try:
            return slides[3]
        finally:
            for s in slides:
                ex._close(s.figure)

    @staticmethod
    def _group(texts, name):
        """'SNBR ALS\nn=14\n...' -> 14 (None when the group isn't drawn)."""
        for t in texts:
            if t.startswith(name + "\n"):
                return int(t.split("\n")[1].removeprefix("n="))
        return None

    def test_clinic_patient_is_compared_with_the_snbr_cohort(self):
        s4 = self._slide4(synthetic_rows() + [_cnp_row(1, 103)], "AA-CNP-001")
        joined = "\n".join(s4.texts)
        self.assertTrue(s4.has_data)
        self.assertEqual(s4.cohort, "SNBR")
        self.assertNotIn("All studies", joined)
        # SNBR patients only: the 12 reference ALS + SNBR-195 + SNBR-197 (NIALS-195 is not in it)
        self.assertEqual((self._group(s4.texts, "SNBR ALS"), self._group(s4.texts, "SNBR Controls")),
                         (14, 13))
        self.assertIn("AA-CNP-001", joined)
        self.assertTrue(s4.title.startswith(ex.SLIDE_SPECS[3][2][:10]))

    def test_other_clinic_patients_never_join_the_cohort(self):
        one = self._slide4(synthetic_rows() + [_cnp_row(1, 103)], "AA-CNP-001")
        more = self._slide4(synthetic_rows() + [_cnp_row(1, 103), _cnp_row(2, 90), _cnp_row(3, 95)],
                            "AA-CNP-001")
        self.assertEqual(self._group(more.texts, "SNBR ALS"), self._group(one.texts, "SNBR ALS"))
        self.assertEqual(self._group(more.texts, "SNBR Controls"), self._group(one.texts, "SNBR Controls"))

    def test_snbr_participant_with_the_same_number_stays_in_the_cohort(self):
        # SNBR-012 is a reference control; AA-CNP-012 is a clinic patient with clearly different values
        s4 = self._slide4(synthetic_rows() + [_cnp_row(12, 130)], "AA-CNP-012")
        alone = self._slide4(synthetic_rows() + [_cnp_row(99, 130)], "AA-CNP-099")   # no number clash
        point = [t.split("\n")[-1] for t in s4.texts if t.startswith("AA-CNP-012\n")]
        expected = [t.split("\n")[-1] for t in alone.texts if t.startswith("AA-CNP-099\n")]
        self.assertTrue(point and expected, s4.texts)
        self.assertEqual(point[0], expected[0])                         # the clinic patient's own value
        self.assertEqual(self._group(s4.texts, "SNBR Controls"), 13)      # SNBR-012 still counted

    def test_temporary_id_never_leaves_the_exporter(self):
        _need_pypdf(self)
        rows = synthetic_rows() + [_cnp_row(1, 103)]
        df = V2H.load_existing_csv(write_archive(self.tmp / "temp_id.csv", rows))
        temp, _frame = ex.reference_cohort_frame(V2H, df, "CNP", 1)
        self.assertNotIn(temp, set(pd.to_numeric(df["ID"], errors="coerce").dropna().astype(int)))
        result = ex.export_bundle_result(df, "AA-CNP-001", "2026-11-20", self.outbox, v2=V2H)
        manifest = (result.path / ex.MANIFEST_NAME).read_text(encoding="utf-8")
        texts = "\n".join(t for s in result.slides for t in s.texts)
        pdf = pdf_text(result.path / ex.PDF_NAME)
        for where, text in (("slides", texts), ("pdf", pdf), ("manifest", manifest)):
            self.assertNotIn(str(temp), text, where)
            self.assertNotIn(V2H.format_participant_label(temp), text, where)
        self.assertEqual(json.loads(manifest)["cohort"], "SNBR")
        self.assertIn("AA-CNP-001", texts)
        self.assertEqual(len(df), len(rows))                                # the archive copy untouched

    @staticmethod
    def _snbr_901():
        return _row(Study="SNBR", ID=901, Date="20/11/2026", Age=60, Sex="F", Subject_type="Patient",
                    Muscle="FDI", Recorded_side="Right", source_file="SNBR-901.MEM", **_tsici_values(102))

    def _cohort_texts(self, rows, pid):
        s4 = self._slide4(rows, pid)
        return [t for t in s4.texts if t.startswith(("SNBR ALS\n", "SNBR Controls\n"))], s4

    def test_snbr_visits_use_the_snbr_only_cohort_whatever_other_studies_reuse_the_number(self):
        rows = synthetic_rows() + [self._snbr_901()]
        without = [r for r in rows if r["Study"] != "NIALS"]
        other_day = [dict(r, Date="01/01/2026") if r["Study"] == "NIALS" else r for r in rows]
        expected, s4 = self._cohort_texts(without, "SNBR-901")
        self.assertEqual((self._group(s4.texts, "SNBR ALS"), self._group(s4.texts, "SNBR Controls")),
                         (14, 13))
        self.assertEqual(self._cohort_texts(rows, "SNBR-901")[0], expected)
        self.assertEqual(self._cohort_texts(other_day, "SNBR-901")[0], expected)
        self.assertEqual(s4.cohort, "SNBR")
        # the clinic patient sees the same SNBR cohort (plus SNBR-901, who is not themself)
        cnp, _ = self._cohort_texts(rows + [_cnp_row(1, 103)], "AA-CNP-001")
        self.assertEqual(self._group(cnp, "SNBR ALS"), 15)
        self.assertEqual(self._group(cnp, "SNBR Controls"), 13)

    def test_snbr_participant_sharing_a_number_keeps_their_own_point(self):
        rows = synthetic_rows()
        with_nials, s4 = self._cohort_texts(rows, "SNBR-195")
        alone, s4_alone = self._cohort_texts([r for r in rows if r["Study"] != "NIALS"], "SNBR-195")
        self.assertEqual(with_nials, alone)                              # NIALS rows never counted
        point = [t for t in s4.texts if t.startswith("AA-SNBR-195\n")]
        point_alone = [t for t in s4_alone.texts if t.startswith("AA-SNBR-195\n")]
        self.assertEqual(point, point_alone)                             # SNBR-195's value, not NIALS-195's
        self.assertTrue(point)

    def test_slides_1_to_3_do_not_depend_on_the_cohort_code(self):
        import io as _io

        def pngs(slides):
            out = []
            for sl in slides[:3]:
                buf = _io.BytesIO()
                sl.figure.savefig(buf, format="png", dpi=50, metadata={"Software": None})
                out.append(buf.getvalue())
                ex._close(sl.figure)
            for sl in slides[3:]:
                ex._close(sl.figure)
            return out
        real = pngs(ex.build_slides(self.df, "SNBR-195", "2026-11-20", v2=V2H))
        with mock.patch.object(ex, "reference_cohort_frame", side_effect=RuntimeError("off")):
            off = pngs(ex.build_slides(self.df, "SNBR-195", "2026-11-20", v2=V2H))
        self.assertEqual(real, off)

    def test_without_snbr_controls_the_pooled_cohort_is_named(self):
        rows = [r for r in synthetic_rows() + [_cnp_row(1, 103)]
                if not (r["Study"] == "SNBR" and r["Subject_type"] == "Control")]
        rows.append(_row(Study="NIALS", ID=500, Date="05/03/2025", Age=50, Sex="F", Subject_type="Control",
                         Stimulated_cortex="L", Muscle="FDI", Recorded_side="Right",
                         source_file="NIALS-500-CTRL.MEM", **_tsici_values(109)))
        df = V2H.load_existing_csv(write_archive(self.tmp / "no_controls.csv", rows))
        result = ex.export_bundle_result(df, "AA-CNP-001", "2026-11-20", self.outbox, v2=V2H)
        s4 = result.slides[3]
        self.assertEqual(s4.cohort, ex.COHORT_ALL_STUDIES)
        self.assertTrue(s4.caption.startswith(ex.ALL_STUDIES_CAPTION), s4.caption)
        self.assertIn("All studies", "\n".join(s4.texts))
        m = json.loads((result.path / ex.MANIFEST_NAME).read_text(encoding="utf-8"))
        self.assertEqual(m["cohort"], "all studies")
        self.assertTrue(m["slides"][3]["caption"].startswith(ex.ALL_STUDIES_CAPTION))

    def test_reader_accepts_the_cohort_key(self):
        tr = _need_reader(self)
        df = V2H.load_existing_csv(write_archive(self.tmp / "reader.csv", synthetic_rows() + [_cnp_row(1, 103)]))
        ex.export_bundle(df, "AA-CNP-001", "2026-11-20", self.outbox, v2=V2H)
        data = self.tmp / "data"
        shutil.copytree(self.outbox, data / "tms_inbox")
        inbox = tr.ResultsInbox(data)
        inbox.initialise()
        inbox.scan()
        self.assertEqual(inbox.problems, {})
        self.assertEqual([b.id_norm for b in inbox.bundles()], ["AA-CNP-001"])


# ----------------------------------------------------------------------------- de-identification

class DeidentificationTests(TmsExportTestCase):
    def _planted_frame(self):
        """Raw archive (not run through the loader) with a name/MRN in the file names and extra columns."""
        rows = synthetic_rows(extra_source=(f"SNBR-195 {NAME.replace(' ', '_').upper()} {MRN}.MEM",
                                            f"SNBR-195 {NAME.split()[1].upper()}{NAME.split()[0].upper()}.MEM"))
        for r in rows:
            r["Patient_Name"] = NAME if r["ID"] == 195 else ""
            r["MRN"] = MRN if r["ID"] == 195 else ""
            r["DOB"] = "1950-02-03" if r["ID"] == 195 else ""
            r["HealthCard"] = HEALTH_CARD if r["ID"] == 195 else ""
        path = write_archive(self.tmp / "planted.csv", rows)
        return pd.read_csv(path)

    def _forbidden(self):
        return [NAME, NAME.upper(), NAME.replace(" ", "_").upper(), "QUIMBY", "ZELDA", MRN, HEALTH_CARD,
                "1950-02-03", "Patient_Name", "HealthCard"]

    def test_planted_identity_never_reaches_the_bundle(self):
        _need_pypdf(self)
        raw = self._planted_frame()
        self.assertIn(NAME, set(raw["Patient_Name"].dropna()), "guard: the identity really is in the input")
        slides = ex.build_slides(raw, "SNBR-195", "2026-11-20", v2=V2H)
        try:
            all_text = "\n".join("\n".join(s.texts) + s.title + s.caption for s in slides)
            # the profile legend (two recordings, no cortex) is where the file names would be printed
            self.assertIn("Recording 1", all_text)
            self.assertIn("Recording 2", all_text)
        finally:
            for s in slides:
                ex._close(s.figure)
        path = ex.export_bundle(raw, "SNBR-195", "2026-11-20", self.outbox, v2=V2H,
                                forbidden_terms=[NAME, MRN], archive_name=f"{NAME}_{MRN}.csv")
        blob = bundle_bytes(path)
        text = pdf_text(path / "report.pdf")
        manifest_text = (path / "manifest.json").read_text(encoding="utf-8")
        for needle in self._forbidden():
            self.assertNotIn(needle.encode("utf-8"), blob, needle)
            self.assertNotIn(needle.encode("utf-16-be"), blob, needle)
            self.assertNotIn(needle.lower(), text.lower(), needle)
            self.assertNotIn(needle.lower(), manifest_text.lower(), needle)
        for p in path.iterdir():
            self.assertNotIn(b"/Author", p.read_bytes()[:200000] if p.suffix == ".pdf" else b"")
        # only the study ID and the visit date identify the visit
        self.assertEqual(json.loads(manifest_text)["participant_id"], "195")
        self.assertIn("archive (other file)", json.loads(manifest_text)["generator"])

    def test_text_of_other_columns_is_not_drawn(self):
        raw = self._planted_frame()
        prepared = ex.prepare_frame(V2H, raw, "SNBR", 195)
        self.assertFalse({"Patient_Name", "MRN", "DOB", "HealthCard"} & set(prepared.columns))
        mine = prepared[pd.to_numeric(prepared["ID"], errors="coerce") == 195]
        self.assertTrue(all(str(s).startswith("Recording ") for s in mine["source_file"]))
        self.assertNotIn("NIALS", set(prepared["Study"].dropna()), "another study's participant 195 is dropped")
        # other participants' file names are relabelled too (cohort data), one label per distinct file
        others = prepared[pd.to_numeric(prepared["ID"], errors="coerce") != 195]
        names = set(others["source_file"].dropna())
        self.assertTrue(names and all(str(n).startswith("Cohort recording ") for n in names), names)
        self.assertEqual(len(names), others["source_file"].nunique())
        self.assertFalse(any(".MEM" in str(n) for n in prepared["source_file"].dropna()))
        self.assertEqual(len(others), len(raw[pd.to_numeric(raw["ID"], errors="coerce") != 195]),
                         "no cohort row is dropped by the relabelling")

    def test_other_participants_file_names_are_relabelled_whatever_they_hold(self):
        rows = synthetic_rows()
        for r in rows:
            if r["ID"] in (10, 40):
                r["source_file"] = f"SNBR-{r['ID']} {NAME.replace(' ', '_').upper()} {MRN}.MEM"
        df = pd.read_csv(write_archive(self.tmp / "others.csv", rows))
        prepared = ex.prepare_frame(V2H, df, "SNBR", 195)
        blob = "\n".join(str(v) for v in prepared["source_file"].dropna())
        for needle in (NAME.upper().replace(" ", "_"), "QUIMBY", MRN, ".MEM"):
            self.assertNotIn(needle, blob)
        # two rows from one file keep sharing a label
        dup = pd.concat([df, df[df["ID"] == 10]], ignore_index=True)
        out = ex.prepare_frame(V2H, dup, "SNBR", 195)
        ten = out[pd.to_numeric(out["ID"], errors="coerce") == 10]["source_file"]
        self.assertEqual((len(ten), ten.nunique()), (2, 1))
        # the bundle is still built (the cohort slide uses the relabelled frame)
        path = ex.export_bundle(df, "SNBR-195", "2026-11-20", self.outbox, v2=V2H)
        self.assertNotIn(MRN.encode(), bundle_bytes(path))

    def test_identity_in_the_nerve_site_is_shown_as_other_never_drawn(self):
        # The CMAP report's nerve/site cell is free text: only known words are drawn (S2).
        poisoned = json.dumps([{"nerve_site": f"L Ulnar {NAME} / Wrist", "muscle": "FDI",
                                "latency_ms": 2.5, "amplitude_mv": 15.1}])
        df = V2H.load_existing_csv(write_archive(self.tmp / "p.csv", synthetic_rows(cmap=poisoned)))
        res = ex.export_bundle_result(df, "SNBR-195", "2026-11-20", self.outbox, v2=V2H)
        texts = res.slides[0].texts
        self.assertIn("Other", texts)
        self.assertFalse([t for t in texts if "Zelda" in t or "Quimby" in t], texts)

    def test_mrn_like_digits_in_text_are_blocked(self):
        # Defence in depth: should a digit run get past the allow-lists into any drawn text (here a
        # simulated hole in the nerve/site allow-list), the audit still blocks the bundle.
        with mock.patch.object(ex, "safe_nerve_site", side_effect=lambda v: f"L Ulnar {MRN}"):
            with self.assertRaises(ex.IdentityLeak):
                ex.export_bundle(self.df, "SNBR-195", "2026-11-20", self.outbox, v2=V2H)
        self.assertEqual(list(self.outbox.iterdir()), [], "nothing, not even a .partial folder, is left")

    def test_manifest_values_are_still_audited(self):
        # The generator is the only manifest key left out of the text audit (built from safe parts);
        # anything else with a long digit run still blocks the bundle.
        with mock.patch.object(ex, "cmap_baseline_peak", return_value=f"{MRN} mV"):
            with self.assertRaises(ex.IdentityLeak):
                ex.export_bundle(self.df, "SNBR-195", "2026-11-20", self.outbox, v2=V2H)
        self.assertEqual(list(self.outbox.iterdir()), [])

    def test_pdf_has_our_cover_not_the_apps_summary(self):
        _need_pypdf(self)
        path = ex.export_bundle(self.df, "SNBR-195", "2026-11-20", self.outbox, v2=V2H)
        meta = pypdf.PdfReader(str(path / "report.pdf")).metadata or {}
        self.assertFalse({"/Author", "/Subject", "/Title", "/Keywords"} & set(meta.keys()))
        # the app's summary page would list ages, sexes and every visit date; ours must not
        text = pdf_text(path / "report.pdf")
        self.assertNotIn("Age", text)
        self.assertNotIn("10/10/2026", text)

    def test_archive_rows_carry_no_names_so_there_is_nothing_to_forbid(self):
        # Decision (see tms_send/sender.py "Identity audit"): the app does not keep patient names in its
        # archive - its schema has no such column and its loader drops unknown ones - so the sender has
        # no names to build a forbidden-terms list from; the audit there is the MRN / health-card digit
        # check plus the whitelist of columns. If names ever reach the archive this test fails: build
        # forbidden_terms from those rows per visit then.
        wordy = ("name", "mrn", "dob", "birth", "patient", "health", "initial", "surname")
        cols = V2H.output_column_order()
        self.assertEqual([c for c in cols if any(w in c.lower() for w in wordy)], [])
        rows = synthetic_rows()
        for r in rows:
            r["Patient_Name"] = NAME
        df = V2H.load_existing_csv(write_archive(self.tmp / "named.csv", rows))
        self.assertNotIn("Patient_Name", df.columns)
        self.assertNotIn(NAME, " ".join(map(str, df.to_numpy().ravel())))
        self.assertIn("Identity audit", snd.__doc__)


# ----------------------------------------------------------------------------- clean-up

class CleanupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="tms_cleanup_test_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.out = self.tmp / "out"
        self.rec = self.tmp / "rec"
        self.out.mkdir()
        self.rec.mkdir()

    def _bundle(self, name, age_days=0.0, manifest=True):
        folder = self.out / name
        folder.mkdir()
        (folder / "slide_01_cmap.png").write_bytes(b"x")
        if manifest:
            (folder / "manifest.json").write_text('{"schema": 1}')
        when = time.time() - age_days * 86400
        for p in (folder / "manifest.json", folder):
            if p.exists():
                os.utime(p, (when, when))
        return folder

    def test_receipt_deletes_only_that_bundle(self):
        self._bundle("SNBR-195_20261120")
        self._bundle("SNBR-195_20261120_v2")
        self._bundle("SNBR-196_20261121")
        write_receipt(self.rec, self.out / "SNBR-195_20261120")
        removed = snd.cleanup_outbox(self.out, self.rec)
        self.assertEqual(removed, ["SNBR-195_20261120"])
        self.assertEqual(sorted(p.name for p in self.out.iterdir()), ["SNBR-195_20261120_v2", "SNBR-196_20261121"])
        self.assertEqual([p.name for p in self.rec.iterdir()], ["SNBR-195_20261120.json"], "receipts are read-only")

    def test_receipt_manifest_hash_must_match(self):
        folder = self._bundle("SNBR-195_20261120")
        write_receipt(self.rec, folder, manifest_sha256="0" * 64)
        self.assertEqual(snd.cleanup_outbox(self.out, self.rec), [])
        write_receipt(self.rec, folder)
        self.assertEqual(snd.cleanup_outbox(self.out, self.rec), ["SNBR-195_20261120"])

    def test_old_bundle_without_receipt_is_deleted_after_30_days(self):
        self._bundle("SNBR-195_20261120", age_days=29)
        self._bundle("SNBR-196_20261121", age_days=31)
        self.assertEqual(snd.cleanup_outbox(self.out, self.rec, 30), ["SNBR-196_20261121"])
        self.assertEqual(tms_send.RETENTION_DAYS, 30)
        self.assertTrue((self.out / "SNBR-195_20261120").is_dir())

    def test_never_touches_unrelated_or_unfinished_things(self):
        self._bundle("SNBR-195_20261120", age_days=90, manifest=False)       # no manifest: not complete
        (self.out / "Holiday photos").mkdir()
        (self.out / "Holiday photos" / "a.jpg").write_bytes(b"x")
        (self.out / "notes.txt").write_text("hi")
        self._bundle("not-a-bundle_20261120", age_days=90)
        (self.rec / "not-a-bundle_20261120.json").write_text("{}")
        self.assertEqual(snd.cleanup_outbox(self.out, self.rec), [])
        self.assertEqual(sorted(p.name for p in self.out.iterdir()),
                         ["Holiday photos", "SNBR-195_20261120", "not-a-bundle_20261120", "notes.txt"])

    def test_stale_partial_removed_fresh_partial_kept(self):
        stale = self.out / ".SNBR-195_20261120.partial"
        fresh = self.out / ".SNBR-196_20261121.partial"
        other = self.out / ".keep.partial"
        for p in (stale, fresh, other):
            p.mkdir()
        old = time.time() - 7200
        os.utime(stale, (old, old))
        os.utime(other, (old, old))
        self.assertEqual(snd.cleanup_outbox(self.out, self.rec), [stale.name])
        self.assertTrue(fresh.is_dir() and other.is_dir())

    def test_missing_folders_are_fine(self):
        self.assertEqual(snd.cleanup_outbox(self.tmp / "nope", self.rec), [])
        self._bundle("SNBR-195_20261120")
        self.assertEqual(snd.cleanup_outbox(self.out, self.tmp / "nope"), [])


# ----------------------------------------------------------------------------- the sender

class SenderTestCase(TmsExportTestCase):
    def setUp(self):
        super().setUp()
        self.archive_dir = self.tmp / "SNBR_CSV_Archive"
        self.archive_dir.mkdir()
        self.settings = TmsSettings(archive_dir=self.archive_dir, outbox_dir=self.outbox,
                                    receipts_dir=self.receipts, start_date=START, studies=["SNBR", "CNP"],
                                    saved=True)

    def _bundles(self):
        return sorted(p.name for p in self.outbox.iterdir())

    def _archive_files(self):
        return sorted(p.name for p in self.archive_dir.iterdir())

    def _plan(self, df=None, csv_path=None, settings=None):
        return snd.plan_send(csv_path or self.csv, settings or self.settings, df=df)

    def _send(self, df=None, csv_path=None, settings=None, **kw):
        settings = settings or self.settings
        return snd.send(self._plan(df, csv_path, settings), settings, **kw)

    def _state(self):
        return json.loads((snd.home_dir() / snd.STATE_NAME).read_text(encoding="utf-8"))

    def _rewrite(self, rows):
        write_archive(self.csv, rows)
        self.df = V2H.load_existing_csv(self.csv)

    @staticmethod
    def _bases(plan):
        return [p.visit.base for p in plan.visits]


class HomeAndLogTests(SenderTestCase):
    def test_home_dir_is_per_user_and_the_override_wins(self):
        self.assertEqual(snd.home_dir(), Path(os.environ[snd.HOME_ENV]))
        with mock.patch.dict(os.environ, {snd.HOME_ENV: ""}):
            home = snd.home_dir()
        self.assertEqual(home.parts[-2:], ("SNBR_TMS_App", "tms_send"))
        self.assertNotIn(str(ROOT), str(home), "never inside the repo")
        with mock.patch.dict(os.environ, {snd.HOME_ENV: "", "APPDATA": r"C:\Users\tech\AppData\Roaming"}), \
                mock.patch.object(snd.sys, "platform", "win32"):
            self.assertEqual(str(snd.home_dir()).replace("\\", "/"),
                             "C:/Users/tech/AppData/Roaming/SNBR_TMS_App/tms_send")
        self.assertEqual(snd.log_path(), snd.home_dir() / "tms_send.log")

    def test_log_file_is_created_rotates_and_is_attached_once(self):
        path = snd.setup_logging()
        self.assertEqual(snd.setup_logging(), path)
        lg = logging.getLogger("tms_send")
        ours = [h for h in lg.handlers if getattr(h, "_tms_send", False)]
        self.assertEqual(len(ours), 1)
        self.assertTrue(ours[0].maxBytes == 1024 * 1024 and ours[0].backupCount == 3)
        logging.getLogger("tms_send.sender").info("hello")
        self.assertTrue(path.is_file())
        self.assertIn("hello", path.read_text(encoding="utf-8"))


class PlanAndSendTests(SenderTestCase):
    def test_list_visits_respects_the_start_date_and_study(self):
        visits = snd.list_visits(self.df, ["SNBR"], START)
        self.assertEqual([(v.study, v.number, v.day.isoformat()) for v in visits],
                         [("SNBR", 197, "2026-11-22"), ("SNBR", 196, "2026-11-21"), ("SNBR", 195, "2026-11-20")])
        everything = snd.list_visits(self.df, ["*"], START)
        self.assertIn(("NIALS", 195), [(v.study, v.number) for v in everything])
        self.assertEqual(snd.list_visits(self.df, ["SNBR"], dt.date(2027, 1, 1)), [])

    def test_start_date_visits_before_it_are_not_listed_visits_on_it_are(self):
        on = snd.list_visits(self.df, ["SNBR"], dt.date(2026, 11, 21))
        self.assertEqual([v.base for v in on], ["SNBR-197_20261122", "SNBR-196_20261121"])
        self.settings.start_date = dt.date(2026, 11, 21)
        plan = self._plan()
        self.assertEqual(self._bases(plan), ["SNBR-197_20261122", "SNBR-196_20261121"])
        self.settings.start_date = dt.date(2026, 10, 10)        # the earlier SNBR-195 visit's own day
        self.assertIn("SNBR-195_20261010", self._bases(self._plan()))

    def test_plan_lists_new_visits_writes_nothing_and_a_second_plan_after_a_send_lists_none(self):
        plan = self._plan()
        self.assertEqual(plan.problem, "")
        self.assertEqual(self._bases(plan), ["SNBR-197_20261122", "SNBR-196_20261121", "SNBR-195_20261120"])
        self.assertEqual({p.reason for p in plan.visits}, {REASON_NEW})
        self.assertEqual(plan.participants, 28)
        self.assertEqual(plan.summary, "Will send: SNBR-197 (22 Nov 2026), SNBR-196 (21 Nov 2026), "
                                       "SNBR-195 (20 Nov 2026)")
        self.assertEqual(self._bundles(), [])
        self.assertFalse(snd.home_dir().exists(), "planning writes nothing, not even the state folder")

        result = snd.send(plan, self.settings)
        self.assertEqual(result.level, LEVEL_OK, (result.headline, result.failed))
        self.assertEqual(result.headline, "Sent 3 visits. They reach the fellow app in about 15 minutes.")
        self.assertEqual(result.what_to_do, "")
        self.assertEqual([s.bundle for s in result.sent],
                         ["SNBR-197_20261122", "SNBR-196_20261121", "SNBR-195_20261120"])
        self.assertEqual(self._bundles(), ["SNBR-195_20261120", "SNBR-196_20261121", "SNBR-197_20261122"])

        again = self._plan()
        self.assertEqual(again.visits, [])
        self.assertTrue(again.nothing_to_send)
        self.assertEqual(again.summary, "Nothing new to send")
        nothing = snd.send(again, self.settings)
        self.assertEqual((nothing.level, nothing.headline), (LEVEL_INFO, "Nothing new to send."))
        self.assertEqual(len(self._bundles()), 3)

    def test_one_visit_headline_and_progress_text(self):
        self.settings.start_date = dt.date(2026, 11, 22)
        calls = []
        result = self._send(progress=lambda text, done, total: calls.append((text, done, total)))
        self.assertEqual(result.headline, "Sent 1 visit. It reaches the fellow app in about 15 minutes.")
        self.assertIn(("Building slides for SNBR-197 (1 of 1)…", 0, 1), calls)
        self.assertEqual(calls[-1][1:], (1, 1))

    def test_progress_counts_every_visit(self):
        calls = []
        self._send(progress=lambda text, done, total: calls.append(text))
        self.assertEqual([c for c in calls if c.startswith("Building")],
                         ["Building slides for SNBR-197 (1 of 3)…", "Building slides for SNBR-196 (2 of 3)…",
                          "Building slides for SNBR-195 (3 of 3)…"])

    def test_a_broken_progress_callback_does_not_stop_the_send(self):
        def boom(*_a):
            raise RuntimeError("gui gone")
        result = self._send(progress=boom)
        self.assertEqual((result.level, len(result.sent)), (LEVEL_OK, 3))

    def test_changed_visit_gets_a_new_version_unchanged_ones_do_not(self):
        self._send()
        rows = synthetic_rows()
        for r in rows:
            if r["ID"] == 195 and r["Study"] == "SNBR" and r["Date"] == "20/11/2026":
                r["T_SICI_1.0ms"] = 150.0
        self._rewrite(rows)
        plan = self._plan()
        self.assertEqual([(p.visit.base, p.reason) for p in plan.visits], [("SNBR-195_20261120", REASON_CHANGED)])
        result = snd.send(plan, self.settings)
        self.assertEqual([s.bundle for s in result.sent], ["SNBR-195_20261120_v2"])
        self.assertEqual(self._bundles(), ["SNBR-195_20261120", "SNBR-195_20261120_v2",
                                           "SNBR-196_20261121", "SNBR-197_20261122"])
        self.assertEqual(json.loads((self.outbox / "SNBR-195_20261120_v2" / "manifest.json").read_text())["version"], 2)

    def test_delivered_bundle_is_removed_and_not_sent_again(self):
        self._send()
        write_receipt(self.receipts, self.outbox / "SNBR-195_20261120")
        result = self._send()
        self.assertEqual(result.removed, ["SNBR-195_20261120"])
        self.assertEqual(result.sent, [], "a delivered, unchanged visit must not be sent again")
        self.assertNotIn("SNBR-195_20261120", self._bundles())
        # a change after delivery goes out as v2 (v1 is already on Z:)
        rows = synthetic_rows()
        rows[24]["T_SICI_1.0ms"] = 99.0           # SNBR-195's row
        self._rewrite(rows)
        self._send()
        self.assertIn("SNBR-195_20261120_v2", self._bundles())
        self.assertEqual(list(self.receipts.iterdir()), [self.receipts / "SNBR-195_20261120.json"])

    def test_lost_state_adopts_the_bundles_and_does_not_flood_the_outbox(self):
        self._send()
        # one of them was delivered (receipt, bundle already gone from the outbox) before the state was lost
        shutil.rmtree(self.outbox / "SNBR-196_20261121")
        (self.receipts / "SNBR-196_20261121.json").write_text("{}")
        snd.close_logging()    # an open log file cannot be deleted on Windows
        shutil.rmtree(snd.home_dir())
        before = self._bundles()
        plan = self._plan()
        self.assertEqual(plan.visits, [])
        self.assertEqual(sorted(a[0] for a in plan.adopt),
                         ["SNBR-195_20261120", "SNBR-196_20261121", "SNBR-197_20261122"])
        result = snd.send(plan, self.settings)
        self.assertEqual((len(result.sent), sorted(result.adopted)),
                         (0, ["SNBR-195_20261120", "SNBR-196_20261121", "SNBR-197_20261122"]))
        self.assertEqual(self._bundles(), before)
        self.assertEqual(self._state()["visits"]["SNBR-196_20261121"]["version"], 1)
        self.assertEqual(self._plan().adopt, [], "adopted once, then known")
        self.assertEqual(self._state()["visits"]["SNBR-195_20261120"]["format"], ex.BUNDLE_FORMAT)
        self.assertEqual(self._plan().visits, [], "an adopted visit is not re-sent as a format upgrade")

    def test_cleanup_with_receipts_runs_on_every_send(self):
        self._send()
        for name in ("SNBR-196_20261121", "SNBR-197_20261122"):
            write_receipt(self.receipts, self.outbox / name)
        result = self._send()
        self.assertEqual(sorted(result.removed), ["SNBR-196_20261121", "SNBR-197_20261122"])
        self.assertEqual(self._bundles(), ["SNBR-195_20261120"])
        self.assertEqual(result.level, LEVEL_INFO)

    def test_missing_or_corrupt_archive_is_a_plain_problem(self):
        plan = self._plan(csv_path=self.tmp / "gone.csv")
        self.assertEqual(plan.problem, "The saved data file could not be read, so nothing was sent.")
        bad = self.tmp / "bad.csv"
        bad.write_text("this,is,not\nan,archive,at all\n")
        plan = self._plan(csv_path=bad)
        self.assertEqual(plan.problem, snd.MSG_ARCHIVE_UNREADABLE)
        result = snd.send(plan, self.settings)
        self.assertEqual((result.level, result.headline), (LEVEL_ERROR, snd.MSG_ARCHIVE_UNREADABLE))
        self.assertEqual(self._bundles(), [])

    def test_failing_visit_is_retried_a_limited_number_of_times(self):
        real = ex.export_bundle_result

        def flaky(df, pid, day, *args, **kw):
            if str(pid).endswith("196"):
                raise RuntimeError("boom")
            return real(df, pid, day, *args, **kw)

        with mock.patch.object(ex, "export_bundle_result", flaky):
            first = self._send()
            self.assertEqual((len(first.sent), len(first.failed)), (2, 1))
            self.assertEqual(first.level, LEVEL_ERROR)
            self.assertEqual(first.headline, "SNBR-196 (21 Nov 2026) could not be sent. The other 2 visits were sent.")
            self.assertEqual(first.what_to_do, snd.TODO_VISIT_FAILED)
            self.assertIn("Ali Doroodchi", first.what_to_do)
            self.assertIn("support report", first.what_to_do)
            self.assertEqual(first.failed[0].message, "SNBR-196 (21 Nov 2026) could not be sent (try 1 of 3).")
            second = self._send()
            third = self._send()
            self.assertEqual(third.failed[0].attempts, tms_send.MAX_ATTEMPTS)
            self.assertEqual(third.what_to_do, snd.TODO_VISIT_GAVE_UP)
            self.assertEqual(second.headline, "SNBR-196 (21 Nov 2026) could not be sent.")
            for _ in range(3):
                later = self._send()
                self.assertEqual((later.sent, later.failed), ([], []))
        hash196 = ex.visit_data_hash(self.df, "SNBR", 196, dt.date(2026, 11, 21))
        self.assertEqual(snd.State().attempts("SNBR-196_20261121", hash196), tms_send.MAX_ATTEMPTS)
        self.assertEqual(self._bundles(), ["SNBR-195_20261120", "SNBR-197_20261122"])
        log_text = snd.log_path().read_text(encoding="utf-8")
        # class and place only: a message or a traceback could quote a cell value (S16)
        self.assertIn("RuntimeError at test_tms_send_export.py:", log_text)
        self.assertNotIn("Traceback", log_text)
        self.assertNotIn("boom", log_text)
        self.assertIn("SNBR-196_20261121", log_text)

    def test_identity_check_failure_names_the_visit_and_sends_the_others(self):
        # only SNBR-195 has a CMAP table: a (simulated) hole in its allow-list blocks that visit only
        with mock.patch.object(ex, "safe_nerve_site", side_effect=lambda v: f"L Ulnar {MRN}"):
            result = self._send()
        self.assertEqual([f.visit.base for f in result.failed], ["SNBR-195_20261120"])
        self.assertEqual(self._bundles(), ["SNBR-196_20261121", "SNBR-197_20261122"])
        self.assertTrue(result.headline.startswith("SNBR-195 (20 Nov 2026) could not be sent."))
        self.assertNotIn(MRN, snd.log_path().read_text(encoding="utf-8"), "no data values in the log")

    def test_clinic_ids_are_sent_by_default_and_match_the_visit(self):
        rows = synthetic_rows() + [_row(Study="CNP", ID=12, Date="20/11/2026", Age=64, Sex="M",
                                        Subject_type="Patient", Muscle="FDI", Recorded_side="Left",
                                        source_file="AA-CNP-012-X.MEM", **_tsici_values(103))]
        self._rewrite(rows)
        visits = snd.list_visits(self.df, list(tms_send.DEFAULT_STUDIES), START)
        self.assertIn(("CNP", 12, "2026-11-20"), [(v.study, v.number, v.day.isoformat()) for v in visits])
        result = self._send()
        self.assertEqual((len(result.sent), len(result.failed)), (4, 0))
        self.assertIn("CNP-012_20261120", self._bundles())
        m = json.loads((self.outbox / "CNP-012_20261120" / "manifest.json").read_text())
        self.assertEqual((m["study"], m["participant_id"], m["strongest_arm"]), ("CNP", "12", "left"))
        tr = _reader()
        if tr is None:
            return
        inbox = tr.ResultsInbox(self.tmp)
        inbox.initialise()
        shutil.copytree(self.outbox / "CNP-012_20261120", inbox.inbox_dir / "CNP-012_20261120")
        inbox.scan()
        b = inbox.for_visit({"tms_id": "AA-CNP-012", "date": "2026-11-20"})
        self.assertIsNotNone(b)
        self.assertEqual(b.id_norm, "AA-CNP-012")

    def test_wildcard_studies_send_other_studies_too(self):
        self.settings.studies = ["*"]
        self._send()
        self.assertIn("NIALS-195_20261120", self._bundles())
        m = json.loads((self.outbox / "NIALS-195_20261120" / "manifest.json").read_text())
        self.assertEqual((m["study"], m["participant_id"]), ("NIALS", "195"))

    def test_per_click_cap_leaves_the_rest_for_the_next_send(self):
        with mock.patch.object(snd, "MAX_BUNDLES_PER_SEND", 2):
            plan = self._plan()
            self.assertEqual((len(plan.visits), plan.later), (2, 1))
            self.assertTrue(plan.summary.endswith("(and 1 more on the next send)"))
            result = snd.send(plan, self.settings)
            self.assertEqual(result.later, 1)
            nxt = self._plan()
            self.assertEqual((self._bases(nxt), nxt.later), (["SNBR-195_20261120"], 0))

    def test_format_upgrade_once_only_for_visits_with_a_mem_value(self):
        rows = synthetic_rows()
        for r in rows:
            if r.get("ID") == 195 and r.get("Study") == "SNBR" and r.get("Date") == "20/11/2026":
                r[ex.CMAP_BP_COLUMN] = "6.6"
        self._rewrite(rows)
        self.assertEqual(len(self._send().sent), 3)
        state_file = snd.home_dir() / snd.STATE_NAME
        state = self._state()
        self.assertEqual({v["format"] for v in state["visits"].values()}, {ex.BUNDLE_FORMAT})
        for v in state["visits"].values():                     # as an exporter before formats left it
            del v["format"]
        state_file.write_text(json.dumps(state), encoding="utf-8")
        plan = self._plan()
        self.assertEqual([(p.visit.base, p.reason) for p in plan.visits],
                         [("SNBR-195_20261120", "format_upgrade")])
        result = snd.send(plan, self.settings)
        self.assertEqual([s.bundle for s in result.sent], ["SNBR-195_20261120_v2"])
        m = json.loads((self.outbox / "SNBR-195_20261120_v2" / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(m["cmap_baseline_peak"], "6.6 mV")
        self.assertEqual({v["format"] for v in self._state()["visits"].values()}, {ex.BUNDLE_FORMAT})
        self.assertEqual(self._plan().visits, [])            # once only

    def test_last_send_is_written(self):
        when = dt.datetime(2026, 11, 27, 16, 5, 9)
        self.settings.start_date = dt.date(2026, 11, 21)
        result = self._send(now=when)
        self.assertEqual(result.finished_at, when)
        last = self._state()["last_send"]
        self.assertEqual(last, {"at": "2026-11-27T16:05:09", "archive": "archive.csv", "failed": [],
                                "visits": ["SNBR-197 (22 Nov 2026)", "SNBR-196 (21 Nov 2026)"]})
        self.assertEqual(self._state()["archive"], {"file": "archive.csv", "participants": 28,
                                                    "newest": "2026-11-22"})
        self._send(now=when + dt.timedelta(hours=1))
        self.assertEqual(self._state()["last_send"]["visits"], [])
        self.assertEqual(snd.State().last_send["at"], "2026-11-27T17:05:09")

    def test_not_configured_is_refused_in_plain_words(self):
        for settings in (TmsSettings(), TmsSettings(archive_dir=self.archive_dir, outbox_dir=self.outbox,
                                                    receipts_dir=self.receipts, start_date=START, saved=False)):
            plan = snd.plan_send(self.csv, settings)
            self.assertEqual(plan.problem, "TMS results are not set up yet, so nothing was sent.")
            self.assertEqual(plan.what_to_do, "Ask Ali Doroodchi to set the folders in Settings → TMS Results.")
            for result in (snd.send(plan, settings), snd.export_all_send(self.df, settings),
                           snd.send_now(settings), snd.resend_visit(settings, "SNBR-195", dt.date(2026, 11, 20))):
                self.assertEqual((result.level, result.headline, result.what_to_do),
                                 (LEVEL_ERROR, plan.problem, plan.what_to_do))
            self.assertEqual(snd.plan_for_export_page(settings, self.df).problem,
                             "TMS results are not set up yet, so nothing will be sent.")
        self.assertEqual(self._bundles(), [])
        self.assertEqual(self._archive_files(), [])

    def test_missing_outbox_is_refused_in_plain_words(self):
        shutil.rmtree(self.outbox)
        result = self._send()
        self.assertEqual((result.level, result.headline, result.what_to_do),
                         (LEVEL_ERROR, "The OneDrive outbox folder is missing, so nothing was sent.",
                          "Check OneDrive is signed in, or set the folder in Settings → TMS Results."))
        self.assertFalse(self.outbox.exists(), "the outbox is never created by a send")
        self.assertFalse((snd.home_dir() / snd.STATE_NAME).exists())

    def test_unwritable_outbox_is_refused(self):
        with mock.patch.object(snd, "is_writable", return_value=False):
            result = self._send()
        self.assertEqual(result.headline, snd.MSG_OUTBOX_UNWRITABLE)
        self.assertEqual(result.what_to_do, snd.TODO_OUTBOX)

    def test_unexpected_error_is_never_raised(self):
        with mock.patch.object(snd, "cleanup_outbox", side_effect=RuntimeError("x")), \
                mock.patch.object(snd.State, "save", side_effect=RuntimeError("disk on fire")):
            result = self._send()
        self.assertEqual((result.level, result.what_to_do), (LEVEL_ERROR, snd.TODO_SUPPORT))
        self.assertEqual(result.headline, snd.MSG_STATE_UNSAVED)
        with mock.patch.object(snd, "cleanup_outbox", side_effect=RuntimeError("x")), \
                mock.patch.object(snd, "_plan_from_frame", side_effect=RuntimeError("y")):
            result = self._send()
        self.assertEqual(result.level, LEVEL_ERROR)
        with mock.patch.object(snd, "_exclusions", side_effect=RuntimeError("z")):
            result = self._send()
        self.assertEqual((result.level, result.headline, result.what_to_do),
                         (LEVEL_ERROR, snd.MSG_UNEXPECTED, snd.TODO_SUPPORT))


class ArchiveTests(SenderTestCase):
    """The archive folder: Export All saves the frame there; the newest *full* CSV is used."""

    def _csv(self, stamp, rows, age=600, stem="SNBR_MEM_parsed"):
        path = write_archive(self.archive_dir / f"{stem}_{stamp}.csv", rows)
        t = time.time() - age
        os.utime(path, (t, t))
        return path

    @staticmethod
    def _without(rows, pid):
        return [r for r in rows if not (r["Study"] == "SNBR" and r["ID"] == pid)]

    @staticmethod
    def _today_only(rows):
        return [r for r in rows if r["Date"] == "22/11/2026"]           # one visit, one participant

    def test_export_all_saves_reloads_and_sends(self):
        when = dt.datetime(2026, 11, 27, 10, 15, 0)
        result = snd.export_all_send(self.df, self.settings, now=when)
        self.assertEqual(result.level, LEVEL_OK, (result.headline, result.failed))
        self.assertEqual(self._archive_files(), ["df_20261127101500.csv"])
        self.assertEqual(result.archive_csv, self.archive_dir / "df_20261127101500.csv")
        saved = V2H.load_existing_csv(self.archive_dir / "df_20261127101500.csv")
        self.assertEqual(len(saved), len(self.df))
        self.assertEqual(self._bundles(), ["SNBR-195_20261120", "SNBR-196_20261121", "SNBR-197_20261122"])
        m = json.loads((self.outbox / "SNBR-195_20261120" / "manifest.json").read_text(encoding="utf-8"))
        self.assertTrue(m["generator"].endswith("/ archive df_20261127101500.csv"), m["generator"])
        self.assertEqual(self._state()["archive"], {"file": "df_20261127101500.csv", "participants": 28,
                                                    "newest": "2026-11-22"})
        # the same click again: a new archive file, nothing new to send
        again = snd.export_all_send(self.df, self.settings, now=when)
        self.assertEqual((again.level, again.headline, again.what_to_do), (LEVEL_INFO, "Saved, nothing new to send.", ""))
        self.assertEqual(self._archive_files(), ["df_20261127101500.csv", "df_20261127101501.csv"])

    def test_bundles_are_built_from_the_saved_file_not_the_frame(self):
        seen = []
        real = snd.plan_send

        def spy(archive_csv, settings, df=None):
            seen.append((Path(archive_csv).name, df))
            return real(archive_csv, settings, df=df)

        with mock.patch.object(snd, "plan_send", spy):
            snd.export_all_send(self.df, self.settings, now=dt.datetime(2026, 11, 27, 9, 0, 0))
        self.assertEqual(seen, [("df_20261127090000.csv", None)])

    def test_partial_frame_is_refused_and_nothing_is_written(self):
        partial = V2H.load_existing_csv(write_archive(
            self.tmp / "partial.csv",
            [r for r in synthetic_rows() if r["Study"] == "SNBR" and r["ID"] in (195, 196, 197)]))
        self.assertEqual(snd.count_participants(partial), 3)
        result = snd.export_all_send(partial, self.settings)
        self.assertEqual((result.level, result.headline, result.what_to_do),
                         (LEVEL_ERROR, "This data has only 3 participants, so it was not sent.",
                          "Use 'Add today's visits to the previous data frame' and export again."))
        self.assertEqual(self._archive_files(), [], "nothing written to the archive folder")
        self.assertEqual(self._bundles(), [], "nothing written to the outbox")
        saved = snd.save_archive(partial, self.settings)
        self.assertEqual((saved.path, saved.participants, saved.refused),
                         (None, 3, "This data has only 3 participants, so it was not sent."))
        self.assertEqual(snd.plan_for_export_page(self.settings, partial).summary,
                         "This data has only 3 participants, so it will not be sent.")
        one = snd.save_archive(partial[pd.to_numeric(partial["ID"]) == 197], self.settings)
        self.assertEqual(one.refused, "This data has only 1 participant, so it was not sent.")
        self.assertEqual(self._archive_files(), [])

    def test_frame_far_smaller_than_the_last_accepted_one_is_refused(self):
        snd.export_all_send(self.df, self.settings, now=dt.datetime(2026, 11, 27, 9, 0, 0))   # 28 accepted
        shrunk = self.df[~((self.df["Study"] == "SNBR") & pd.to_numeric(self.df["ID"]).between(40, 46))]
        self.assertEqual(snd.count_participants(shrunk), 21)   # above 20, below 80% of 28
        result = snd.export_all_send(shrunk, self.settings, now=dt.datetime(2026, 11, 27, 10, 0, 0))
        self.assertEqual(result.headline,
                         "This data has only 21 participants, far fewer than the 28 used before, so it was not sent.")
        # the data is otherwise complete: no "Add today's visits", but how to get it accepted
        self.assertEqual(result.what_to_do, snd.TODO_SHRUNK)
        self.assertIn("ask Ali Doroodchi to accept it in Settings → TMS Results", result.what_to_do)
        self.assertNotIn("Add today's visits", result.what_to_do)
        self.assertEqual(self._archive_files(), ["df_20261127090000.csv"])

    def test_missing_archive_folder_is_refused(self):
        shutil.rmtree(self.archive_dir)
        result = snd.export_all_send(self.df, self.settings)
        self.assertEqual((result.headline, result.what_to_do),
                         ("The TMS archive folder is missing, so nothing was sent.",
                          "Ask Ali Doroodchi to set the archive folder in Settings → TMS Results."))
        self.assertFalse(self.archive_dir.exists(), "never created by a send")
        self.assertEqual(self._bundles(), [])

    def test_newest_full_csv_is_used_and_a_newer_one_sends_the_new_visit(self):
        rows = synthetic_rows()
        self._csv("20261101120000", self._without(self._without(rows, 196), 197), age=3000)
        self._csv("20261110120000", self._without(rows, 197), age=2000)
        result = snd.send_now(self.settings)
        self.assertEqual([s.bundle for s in result.sent], ["SNBR-196_20261121", "SNBR-195_20261120"])
        self.assertEqual(snd.send_now(self.settings).headline, "Nothing new to send.")
        self._csv("20261123090000", rows, age=100)                      # next clinic day's export
        result = snd.send_now(self.settings)
        self.assertEqual([s.bundle for s in result.sent], ["SNBR-197_20261122"])
        self.assertEqual(self._state()["archive"], {"file": "SNBR_MEM_parsed_20261123090000.csv",
                                                    "participants": 28, "newest": "2026-11-22"})

    def test_newer_partial_csv_is_skipped_with_one_warning(self):
        full = self._csv("20261110120000", synthetic_rows(), age=2000)
        self.assertEqual(len(snd.send_now(self.settings).sent), 3)
        partial = self._csv("20261123090000", self._today_only(synthetic_rows()), age=100)
        with self.assertLogs("tms_send", "WARNING") as cm:
            choice = snd.pick_archive(self.archive_dir)
        self.assertEqual((choice.path, choice.participants), (full, 28))
        self.assertEqual(len(cm.output), 1)
        self.assertIn(partial.name, cm.output[0])
        self.assertIn("only 1 participants", cm.output[0])
        self.assertIn(full.name, cm.output[0])
        with mock.patch.object(snd.log, "warning") as warn:            # once per file, not every call
            snd.pick_archive(self.archive_dir)
        warn.assert_not_called()
        self.assertEqual(snd.send_now(self.settings).sent, [])

    def test_newer_csv_with_far_fewer_participants_than_the_last_is_skipped(self):
        rows = synthetic_rows()
        self._csv("20261110120000", rows, age=2000)                     # 28 participants accepted
        snd.send_now(self.settings)
        shrunk = [r for r in rows if not (r["Study"] == "SNBR" and 40 <= int(r["ID"]) < 47)]
        self._csv("20261123090000", shrunk, age=100)                    # 21: above 20, below 80% of 28
        with self.assertLogs("tms_send", "WARNING") as cm:
            choice = snd.pick_archive(self.archive_dir)
        self.assertEqual(choice.path.name, "SNBR_MEM_parsed_20261110120000.csv")
        self.assertIn("80% of the last one's 28", cm.output[0])

    def test_non_tms_csv_is_ignored(self):
        self._csv("20261110120000", synthetic_rows(), age=2000)
        junk = self.archive_dir / "SNBR_MEM_parsed_20261124000000.csv"
        junk.write_text("name,amount\nfoo,1\n", encoding="utf-8")
        (self.archive_dir / "~$SNBR_MEM_parsed_20261125000000.csv").write_text("lock")
        (self.archive_dir / ".df_20261126000000.csv.tmp").write_text("half")
        with self.assertLogs("tms_send", "WARNING") as cm:
            result = snd.send_now(self.settings)
        self.assertEqual(len(result.sent), 3, result.headline)
        self.assertIn(junk.name, "\n".join(cm.output))                  # skipped, with a reason
        self.assertNotIn("~$", "\n".join(cm.output))

    def test_empty_or_missing_folder(self):
        self.assertEqual(snd.pick_archive(self.archive_dir).reason, snd.REASON_NO_CSV)
        self.assertEqual(snd.pick_archive(self.tmp / "gone").reason, snd.REASON_NO_FOLDER)
        self._csv("20261123090000", self._today_only(synthetic_rows()), age=100)
        self.assertEqual(snd.pick_archive(self.archive_dir).reason, snd.REASON_NO_FULL_CSV)
        result = snd.send_now(self.settings)
        self.assertEqual((result.level, result.headline),
                         (LEVEL_ERROR, "No full data file was found in the TMS archive folder, so nothing was sent."))
        self.assertEqual(snd.plan_for_export_page(self.settings).problem, snd.MSG_PLAN_NO_DATA)

    def test_plan_for_export_page_matches_what_export_all_sends_and_writes_nothing(self):
        preview = snd.plan_for_export_page(self.settings, self.df)
        self.assertEqual(self._bases(preview), ["SNBR-197_20261122", "SNBR-196_20261121", "SNBR-195_20261120"])
        self.assertIsNone(preview.df)
        self.assertEqual((self._archive_files(), self._bundles()), ([], []))
        self.assertFalse(snd.home_dir().exists())
        refused = snd.send(preview, self.settings)
        self.assertEqual(refused.level, LEVEL_ERROR)
        self.assertEqual(self._bundles(), [])
        result = snd.export_all_send(self.df, self.settings, now=dt.datetime(2026, 11, 27, 9, 0, 0))
        self.assertEqual([s.visit.base for s in result.sent], self._bases(preview))
        self.assertEqual(snd.plan_for_export_page(self.settings, self.df).summary, "Nothing new to send")
        # without a frame, like Export All: nothing to send (not a preview of the archive folder)
        self.assertEqual(snd.plan_for_export_page(self.settings).summary, "There is no data to send.")


class ResendTests(SenderTestCase):
    def setUp(self):
        super().setUp()
        write_archive(self.archive_dir / "df_20261127090000.csv", synthetic_rows())

    def test_resend_gives_a_new_version_regardless_of_the_start_date(self):
        self.settings.start_date = dt.date(2026, 11, 25)                    # after every visit
        self.assertEqual(snd.send_now(self.settings).sent, [])
        first = snd.resend_visit(self.settings, "SNBR-195", dt.date(2026, 10, 10))   # before it, too
        self.assertEqual([s.bundle for s in first.sent], ["SNBR-195_20261010"])
        self.assertEqual(first.headline, "Sent 1 visit. It reaches the fellow app in about 15 minutes.")
        second = snd.resend_visit(self.settings, "AA-SNBR-195", "2026-10-10")
        self.assertEqual([s.bundle for s in second.sent], ["SNBR-195_20261010_v2"])
        (self.receipts / "SNBR-195_20261010_v2.json").write_text("{}")
        shutil.rmtree(self.outbox / "SNBR-195_20261010_v2")
        third = snd.resend_visit(self.settings, "195", dt.date(2026, 10, 10))
        self.assertEqual([s.bundle for s in third.sent], ["SNBR-195_20261010_v3"])

    def test_resend_of_an_already_sent_visit_and_the_state_knows_it(self):
        self.assertEqual(len(snd.send_now(self.settings).sent), 3)
        result = snd.resend_visit(self.settings, "SNBR-196", dt.date(2026, 11, 21))
        self.assertEqual([s.bundle for s in result.sent], ["SNBR-196_20261121_v2"])
        self.assertEqual(snd.send_now(self.settings).sent, [], "the next send does not repeat it")

    def test_resend_problems_are_plain_and_never_echo_what_was_typed(self):
        bad = snd.resend_visit(self.settings, "Jane Doe", dt.date(2026, 11, 20))
        self.assertEqual((bad.level, bad.headline, bad.what_to_do),
                         (LEVEL_ERROR, "That is not a study ID, so nothing was sent.",
                          "Type the study ID like SNBR-195 or AA-CNP-012, and the visit date."))
        self.assertNotIn("Jane", snd.log_path().read_text(encoding="utf-8"))
        missing = snd.resend_visit(self.settings, "SNBR-195", dt.date(2026, 1, 1))
        self.assertEqual((missing.headline, missing.what_to_do),
                         ("SNBR-195 (1 Jan 2026) is not in the saved data, so nothing was sent.",
                          "Check the study ID and the visit date, then try again."))
        self.assertEqual(self._bundles(), [])


class MessageTests(unittest.TestCase):
    def test_every_message_is_a_constant_and_names_the_contact(self):
        names = [n for n in dir(snd) if n.startswith(("MSG_", "TODO_", "REASON_", "PROGRESS_"))]
        self.assertGreaterEqual(len(names), 25)
        for n in names:
            self.assertIsInstance(getattr(snd, n), str, n)
        for n in ("TODO_NOT_SET_UP", "TODO_ARCHIVE", "TODO_VISIT_FAILED", "TODO_VISIT_GAVE_UP", "TODO_SUPPORT"):
            self.assertIn(tms_send.CONTACT_NAME, getattr(snd, n), n)
        self.assertEqual(snd.sent_headline(2), "Sent 2 visits. They reach the fellow app in about 15 minutes.")
        self.assertEqual(snd.sent_headline(1), "Sent 1 visit. It reaches the fellow app in about 15 minutes.")
        self.assertEqual(snd.partial_headline(3), "This data has only 3 participants, so it was not sent.")
        self.assertEqual(SendPlan(problem="x").summary, "x")


if __name__ == "__main__":
    unittest.main()
