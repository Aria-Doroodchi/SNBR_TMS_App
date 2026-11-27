"""Regression tests for the safety review (S1-S17) and code review (V*) of tms_send.

One test (or a few) per finding; the finding is named in each docstring. Synthetic data only, temporary
folders, matplotlib on Agg; nothing here imports ``gui`` or creates a Tk root. The synthetic archive and
the test case bases come from ``test_tms_send_export`` (imported as a module, so its tests are not
collected twice).
"""

import datetime as dt
import json
import logging
import os
import shutil
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot  # noqa: E402

import pandas as pd  # noqa: E402
import pytest  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_tms_send_export as base  # noqa: E402

from tms_send import exporter as ex  # noqa: E402
from tms_send import sender as snd  # noqa: E402
from tms_send import status  # noqa: E402
from tms_send.model import LEVEL_ERROR, LEVEL_INFO, LEVEL_OK, REASON_CHANGED, TmsSettings  # noqa: E402

V2H = base.V2H
NAME, MRN = base.NAME, base.MRN
D195 = dt.date(2026, 11, 20)


@pytest.fixture(autouse=True)
def _isolate_home(tmp_path, monkeypatch):
    monkeypatch.setenv(snd.HOME_ENV, str(tmp_path / "tms_send_home"))
    yield
    matplotlib.pyplot.close("all")
    lg = logging.getLogger(snd.LOGGER_NAME)
    for h in [h for h in lg.handlers if getattr(h, "_tms_send", False)]:
        lg.removeHandler(h)
        h.close()


def _visit_rows(rows, pid=195, study="SNBR", date="20/11/2026"):
    return [r for r in rows if r["ID"] == pid and r["Study"] == study and r["Date"] == date]


# ----------------------------------------------------------------------------- S1 / S15: study matching

class StudyMatchingTests(base.TmsExportTestCase):
    def test_study_matches_is_exact_apart_from_the_aa_prefix(self):
        """S15: no ``endswith`` matching; only the study itself, "AA<study>" or "AA-<study>"."""
        for cell in ("SNBR", "snbr", " SNBR ", "AASNBR", "AA-SNBR", "aa snbr", "", None, float("nan")):
            self.assertTrue(ex.study_matches(cell, "SNBR"), cell)
        for cell in ("XSNBR", "NIALSSNBR", "SNBRX", "NIALS", "CNP", "BBSNBR"):
            self.assertFalse(ex.study_matches(cell, "SNBR"), cell)
        for cell in ("CNP", "AACNP", "AA-CNP", "AA_CNP"):
            self.assertTrue(ex.study_matches(cell, "CNP"), cell)
        for cell in ("XCNP", "", "SNBR"):
            self.assertFalse(ex.study_matches(cell, "CNP"), cell)

    def test_rows_never_fall_back_to_the_number_alone(self):
        """S1: the archive has SNBR-195 and NIALS-195 only; CNP-195 has no rows, so nothing is drawn."""
        self.assertTrue(ex.participant_rows(self.df, "CNP", 195).empty)
        self.assertEqual(ex.visit_data_hash(self.df, "CNP", 195, D195), "")
        with self.assertRaises(ex.VisitNotFound):
            ex.build_slides(self.df, "CNP-195", "2026-11-20", v2=V2H)
        prepared = ex.prepare_frame(V2H, self.df, "CNP", 195)
        self.assertTrue(prepared[pd.to_numeric(prepared["ID"]) == 195].empty,
                        "other studies' participant 195 is dropped, not relabelled")
        self.assertEqual(set(ex.participant_rows(self.df, "SNBR", 195)["Study"]), {"SNBR"})

    def test_blank_study_cells_are_the_default_study_everywhere(self):
        """S1: a blank Study cell is SNBR for listing, row selection and hashing (explicitly)."""
        rows = base.synthetic_rows() + [base._row(Study="", ID=300, Date="23/11/2026", Muscle="FDI",
                                                  Recorded_side="Right", source_file="x.MEM",
                                                  **base._tsici_values(103))]
        df = V2H.load_existing_csv(base.write_archive(self.tmp / "blank.csv", rows))
        visits = snd.list_visits(df, ["SNBR", "CNP"], base.START)
        self.assertIn(("SNBR", 300), [(v.study, v.number) for v in visits])
        self.assertNotIn(("CNP", 300), [(v.study, v.number) for v in visits])
        self.assertFalse(ex.visit_rows(df, "SNBR", 300, dt.date(2026, 11, 23)).empty)
        self.assertTrue(ex.visit_rows(df, "CNP", 300, dt.date(2026, 11, 23)).empty)
        self.assertTrue(ex.visit_data_hash(df, "SNBR", 300, dt.date(2026, 11, 23)))


class ResendStudyTests(base.SenderTestCase):
    def test_resend_of_another_study_with_the_same_number_is_not_found(self):
        """S1: Resend CNP-195 with only SNBR-195 / NIALS-195 in the archive sends nothing."""
        base.write_archive(self.archive_dir / "df_20261127090000.csv", base.synthetic_rows())
        result = snd.resend_visit(self.settings, "AA-CNP-195", D195)
        self.assertEqual((result.level, result.headline),
                         (LEVEL_ERROR, snd.MSG_RESEND_NOT_FOUND.format(label="CNP-195 (20 Nov 2026)")))
        self.assertEqual(self._bundles(), [])


# ----------------------------------------------------------------------------- S2: free text

def _texts_of_bundle(res, path):
    texts = [t for s in res.slides for t in s.texts] + [s.caption for s in res.slides]
    return "\n".join(texts), (path / "manifest.json").read_text(encoding="utf-8"), base.pdf_text(path / "report.pdf")


class FreeTextTests(base.TmsExportTestCase):
    def test_allow_lists(self):
        self.assertEqual(ex.safe_muscle("FDI"), "FDI")
        self.assertEqual(ex.safe_muscle("r fdi"), "R FDI")
        self.assertEqual(ex.safe_muscle("Quimby"), ex.OTHER)
        self.assertEqual(ex.safe_muscle("FDI Zelda"), ex.OTHER)
        self.assertEqual(ex.safe_muscle(""), "")
        for side in ("L", "R", "Left", "right", "Bilateral"):
            self.assertEqual(ex.safe_side(side), side)
        for bad in ("Zelda", "L Zelda", "L->R"):
            self.assertEqual(ex.safe_side(bad), ex.OTHER, bad)
        for site in ("L Ulnar - FDI / Wrist", "Left Ulnar", "Median", "R Peroneal / Fibular head",
                     "Ulnar / Below elbow", "Tibial / Ankle"):
            self.assertEqual(ex.safe_nerve_site(site), site, site)
        for bad in ("Ulnar Smith / Wrist", f"{NAME}", "L Ulnar 7654321"):
            self.assertEqual(ex.safe_nerve_site(bad), ex.OTHER, bad)

    def test_a_name_planted_in_every_free_text_field_never_reaches_the_bundle(self):
        """S2: Muscle header, the cortex before '->', the recorded side and the CMAP table's nerve/site
        and muscle cells, for the visit and for cohort rows. No forbidden terms are passed: the
        allow-lists alone keep the name out of the drawn labels, captions, PDF and manifest."""
        base._need_pypdf(self)
        cmap = json.dumps([
            {"nerve_site": "L Ulnar Quimby / Wrist", "muscle": "FDI", "latency_ms": 2.5, "amplitude_mv": 15.1},
            {"nerve_site": "R Ulnar - FDI / Wrist", "muscle": "ZELDA", "latency_ms": 2.8, "amplitude_mv": 17.9},
        ])
        rows = base.synthetic_rows(extra_source=("SNBR-195-A.MEM", "SNBR-195-B.MEM"), cmap=cmap)
        for k, r in enumerate(_visit_rows(rows)):
            r["Muscle"] = "QUIMBY" if k == 0 else "FDI"
            r["Stimulated_cortex"] = "Zelda" if k == 0 else "L"
            r[ex.CMAP_BP_COLUMN] = "6.6" if k == 0 else "7.0"
        for r in rows:
            if r["ID"] in (10, 40):
                r["Muscle"], r["Stimulated_cortex"] = "QUIMBY", "Zelda Quimby"
        df = V2H.load_existing_csv(base.write_archive(self.tmp / "planted.csv", rows))
        self.assertIn("QUIMBY", set(df["Muscle"].dropna()), "guard: the loader keeps the header text")
        res = ex.export_bundle_result(df, "SNBR-195", "2026-11-20", self.outbox, v2=V2H)
        drawn, manifest, pdf = _texts_of_bundle(res, res.path)
        for where, text in (("slides", drawn), ("manifest", manifest), ("pdf", pdf)):
            for needle in ("zelda", "quimby"):
                self.assertNotIn(needle, text.lower(), (where, needle))
        self.assertIn("Other", drawn)                                         # the CMAP cells
        self.assertIn("other 6.6 mv", json.loads(manifest)["cmap_baseline_peak"].lower())

    def test_prepared_frame_holds_only_allowed_values(self):
        rows = base.synthetic_rows()
        for r in rows:
            r["Muscle"], r["Stimulated_cortex"], r["Recorded_side"] = "Quimby", "Zelda", "Quimby"
        df = V2H.load_existing_csv(base.write_archive(self.tmp / "p.csv", rows))
        prepared = ex.prepare_frame(V2H, df, "SNBR", 195)
        for col in ("Muscle", "Stimulated_cortex", "Recorded_side"):
            self.assertEqual(set(prepared[col].dropna()), {ex.OTHER}, col)

    def test_sender_docstring_names_every_free_text_field(self):
        for word in ("source_file", "Muscle", "Stimulated_cortex", "nerve_site"):
            self.assertIn(word, snd.__doc__)
        self.assertNotIn("only free text per row is ``source_file``", snd.__doc__)


# ----------------------------------------------------------------------------- S14: audit

class AuditTests(base.TmsExportTestCase):
    def test_grouped_and_keyword_identifiers_are_blocked(self):
        """S14"""
        for bad in ("MRN.1234567", "Smith,1234567", "12345-6789", "123 456 789", "ABCD 1234 5678",
                    "MRN 123456", "mrn:12", "OHIP 1234", "HCN#55", "card 1234-567-890", "12345678"):
            self.assertTrue(ex.looks_like_identifier(bad), bad)
            with self.assertRaises(ex.IdentityLeak):
                ex.audit_text([bad])

    def test_legitimate_text_passes(self):
        good = ["Visit date: 2026-11-20", "20/11/2026", "12.345", "12.3456789", "108.80 +/- 8.70", "n=115",
                "AA-SNBR-195 | TMS results", "SNBR-195 | 20/11/2026 | T-SICI", "Patient: 1 101.20",
                '{"visit_date": "2026-11-20", "generated_at": "2026-11-27T10:15:00+01:00", "version": 2}',
                "CMAP: 2 nerve/site recording(s) this visit.", "1.0 1.5 2.0 2.5 3.0", "Right FDI 6.6 mV",
                "Visit date: 20-11-2026"]
        for text in good:
            self.assertFalse(ex.looks_like_identifier(text), text)
        ex.audit_text(good)
        # a real bundle (dates, values, IDs) passes the audit
        ex.export_bundle(self.df, "SNBR-195", "2026-11-20", self.outbox, v2=V2H)

    def test_a_participant_number_over_four_digits_never_becomes_a_bundle(self):
        """S14: refused (ExportError), skipped when planning, and Resend refuses it as a bad ID."""
        with self.assertRaises(ex.ExportError):
            ex.bundle_base_name("SNBR", 1234567, D195)
        self.assertEqual(ex.bundle_base_name("SNBR", 9999, D195), "SNBR-9999_20261120")
        rows = base.synthetic_rows() + [base._row(Study="SNBR", ID=int(MRN), Date="23/11/2026", Muscle="FDI",
                                                  source_file="x.MEM", **base._tsici_values(103))]
        df = V2H.load_existing_csv(base.write_archive(self.tmp / "long.csv", rows))
        visits, refused = snd._list_visits(df, ["SNBR"], base.START)
        self.assertEqual(refused, 1)
        self.assertNotIn(int(MRN), [v.number for v in visits])
        with self.assertRaises(ex.ExportError):
            ex.export_bundle(df, f"SNBR-{MRN}", "2026-11-23", self.outbox, v2=V2H)
        self.assertEqual(list(self.outbox.iterdir()), [])


class LongNumberSenderTests(base.SenderTestCase):
    def test_planning_counts_it_as_unreadable_and_resend_refuses_it(self):
        rows = base.synthetic_rows() + [base._row(Study="SNBR", ID=int(MRN), Date="23/11/2026", Muscle="FDI",
                                                  source_file="x.MEM", **base._tsici_values(103))]
        self._rewrite(rows)
        plan = self._plan()
        self.assertEqual(plan.unreadable, 1)
        result = snd.send(plan, self.settings)
        self.assertTrue(result.headline.endswith(" 1 visit could not be read."), result.headline)
        self.assertNotIn(MRN, "".join(self._bundles()))
        self.assertNotIn(MRN, snd.log_path().read_text(encoding="utf-8"))
        base.write_archive(self.archive_dir / "df_20261127090000.csv", rows)
        bad = snd.resend_visit(self.settings, f"SNBR-{MRN}", dt.date(2026, 11, 23))
        self.assertEqual(bad.headline, snd.MSG_RESEND_BAD_ID)


class GeneratorTests(base.SenderTestCase):
    def test_archive_named_only_when_this_send_saved_it(self):
        """S14: Export All names its own df_<timestamp>.csv; Send now (a file it did not write) does not."""
        result = snd.export_all_send(self.df, self.settings, now=dt.datetime(2026, 11, 27, 10, 15, 0))
        m = json.loads((self.outbox / "SNBR-195_20261120" / "manifest.json").read_text())
        self.assertTrue(m["generator"].endswith("/ archive df_20261127101500.csv"), m["generator"])
        self.assertEqual(result.level, LEVEL_OK)
        snd.resend_visit(self.settings, "SNBR-195", D195)
        m2 = json.loads((self.outbox / "SNBR-195_20261120_v2" / "manifest.json").read_text())
        self.assertTrue(m2["generator"].endswith("/ archive (other file)"), m2["generator"])


# ----------------------------------------------------------------------------- S3: the data hash

class HashTests(base.SenderTestCase):
    def test_hash_covers_only_what_a_bundle_uses(self):
        """S3: unused columns, file names and number formatting do not change the hash."""
        h = ex.visit_data_hash(self.df, "SNBR", 195, D195)
        other = self.df.copy()
        mine = pd.to_numeric(other["ID"]) == 195
        other.loc[mine, "source_file"] = "renamed.MEM"
        other.loc[mine, "Age"] = 99
        other["Brand_new_column"] = "x"
        self.assertEqual(ex.visit_data_hash(other, "SNBR", 195, D195), h)
        rows = base.synthetic_rows()
        for r in _visit_rows(rows):
            r["T_SICI_1.0ms"] = f"{float(r['T_SICI_1.0ms']):.4f}"            # 101.0 written as 101.0000
            r["Study"] = "AASNBR"
        reloaded = V2H.load_existing_csv(base.write_archive(self.tmp / "fmt.csv", rows))
        self.assertEqual(ex.visit_data_hash(reloaded, "SNBR", 195, D195), h)
        changed = self.df.copy()
        changed.loc[mine & (changed["Date"] == "20/11/2026"), "T_SICI_1.0ms"] = 150.0
        self.assertNotEqual(ex.visit_data_hash(changed, "SNBR", 195, D195), h)
        self.assertEqual(ex.HASH_SPEC, 2)
        self.assertNotIn("source_file", ex.HASH_COLUMNS[ex.HASH_SPEC])

    def test_a_state_with_old_hashes_is_migrated_without_resending(self):
        """S3: spec-1 hashes that match the current data are replaced, not re-sent; a visit whose data
        really changed is re-sent."""
        self._send()
        state = self._state()
        for base_name, entry in state["visits"].items():
            v = snd.Visit(base_name.split("-")[0], int(base_name.split("-")[1].split("_")[0]),
                          dt.datetime.strptime(base_name.split("_")[1], "%Y%m%d").date())
            entry["hash"] = ex.visit_data_hash(self.df, v.study, v.number, v.day, spec=1)
        del state["hash_spec"]
        (snd.home_dir() / snd.STATE_NAME).write_text(json.dumps(state), encoding="utf-8")
        self.assertEqual(snd.State().hash_spec, 1)
        rows = base.synthetic_rows()
        for r in _visit_rows(rows, 196, date="21/11/2026"):
            r["T_SICI_1.0ms"] = 150.0
        self._rewrite(rows)
        plan = self._plan()
        self.assertEqual([(p.visit.base, p.reason) for p in plan.visits], [("SNBR-196_20261121", REASON_CHANGED)])
        result = snd.send(plan, self.settings)
        self.assertEqual([s.bundle for s in result.sent], ["SNBR-196_20261121_v2"])
        after = self._state()
        self.assertEqual(after["hash_spec"], ex.HASH_SPEC)
        self.assertEqual(after["visits"]["SNBR-195_20261120"]["hash"],
                         ex.visit_data_hash(self.df, "SNBR", 195, D195))
        self.assertEqual(self._plan().visits, [])


# ----------------------------------------------------------------------------- S4: expiry

class ExpiryTests(base.SenderTestCase):
    def test_a_bundle_removed_unreceipted_is_remembered_and_reported(self):
        self.settings.start_date = dt.date(2026, 11, 22)
        self._send()
        manifest = self.outbox / "SNBR-197_20261122" / "manifest.json"
        old = time.time() - 31 * 86400
        os.utime(manifest, (old, old))
        result = self._send()
        self.assertEqual(result.removed, ["SNBR-197_20261122"])
        entry = self._state()["visits"]["SNBR-197_20261122"]
        self.assertEqual(entry["expired_undelivered"], dt.date.today().isoformat())
        st = status.delivery_status(self.settings)
        self.assertEqual(st.expired, ["SNBR-197 (22 Nov 2026)"])
        line = status.attention_line(self.settings)
        self.assertIn("TMS results: 1 visit was never delivered, see Settings → TMS Results", line)
        self.assertEqual(self._plan().visits, [], "not re-queued by itself")
        base.write_archive(self.archive_dir / "df_20261127090000.csv", base.synthetic_rows())
        again = snd.resend_visit(self.settings, "SNBR-197", dt.date(2026, 11, 22))
        self.assertEqual([s.bundle for s in again.sent], ["SNBR-197_20261122_v2"])
        self.assertNotIn("expired_undelivered", self._state()["visits"]["SNBR-197_20261122"])
        self.assertEqual(status.delivery_status(self.settings).expired, [])


# ----------------------------------------------------------------------------- S6: one send at a time

class LockTests(base.SenderTestCase):
    def _hold(self, pid, age=0.0):
        path = snd.lock_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"pid": pid, "at": time.time() - age}), encoding="utf-8")
        return path

    def test_another_window_sending_gets_a_plain_busy_result_and_nothing_is_written(self):
        lock = self._hold(os.getppid())                                        # a live process
        for result in (self._send(), snd.export_all_send(self.df, self.settings), snd.send_now(self.settings),
                       snd.resend_visit(self.settings, "SNBR-195", D195),
                       snd.accept_archive(self.df, self.settings)):
            self.assertEqual((result.level, result.headline, result.what_to_do),
                             (LEVEL_INFO, "TMS results are being sent from another window. Try again in a minute.",
                              ""))
        self.assertEqual((self._bundles(), self._archive_files()), ([], []))
        self.assertTrue(lock.is_file(), "another window's lock is never removed while it is fresh")

    def test_a_stale_lock_is_taken_over_and_ours_is_released(self):
        self._hold(os.getppid(), age=snd.LOCK_STALE_SECONDS + 60)
        self.assertEqual(len(self._send().sent), 3)
        self.assertFalse(snd.lock_path().exists())

    @unittest.skipIf(os.name == "nt", "Windows judges a lock by its age only")
    def test_a_lock_of_a_dead_process_is_stale(self):
        import subprocess

        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait()
        self._hold(proc.pid)
        self.assertTrue(snd._lock_is_stale(snd.lock_path()))
        self.assertEqual(len(self._send().sent), 3)

    def test_nested_calls_in_one_thread_share_the_lock(self):
        with snd.exclusive():
            self.assertTrue(snd.lock_path().is_file())
            self.assertEqual(len(self._send().sent), 3)
            self.assertTrue(snd.lock_path().is_file())
        self.assertFalse(snd.lock_path().exists())

    def test_build_folders_carry_the_pid_and_clean_up_still_ages_them(self):
        self.assertEqual(ex.partial_name("SNBR-195_20261120", 4242), ".SNBR-195_20261120.4242.partial")
        self.assertEqual(ex.partial_name("SNBR-195_20261120"), ".SNBR-195_20261120.%d.partial" % os.getpid())
        stale = self.outbox / ".SNBR-195_20261120.4242.partial"
        fresh = self.outbox / ".SNBR-196_20261121.4343.partial"
        interrupted = self.outbox / ".SNBR-197_20261122.4242.deleting.partial"
        for p in (stale, fresh, interrupted):
            p.mkdir()
        old = time.time() - 7200
        os.utime(stale, (old, old))
        removed = snd.cleanup_outbox(self.outbox, self.receipts)
        self.assertEqual(sorted(removed), sorted([stale.name, interrupted.name]))
        self.assertTrue(fresh.is_dir())

    def test_state_is_read_again_under_the_lock(self):
        """Another window sent SNBR-196 after this window made its plan: it is not built twice."""
        plan = self._plan()
        h196 = [p.data_hash for p in plan.visits if p.visit.number == 196][0]
        st = snd.State()
        st.record("SNBR-196_20261121", h196, 1, "SNBR-196_20261121", ex.BUNDLE_FORMAT)
        st.save()
        result = snd.send(plan, self.settings)
        self.assertEqual([s.bundle for s in result.sent], ["SNBR-197_20261122", "SNBR-195_20261120"])


# ----------------------------------------------------------------------------- S7 / S11: state file

class StateFileTests(base.SenderTestCase):
    def test_a_state_that_cannot_be_saved_stops_the_send_before_anything_is_built(self):
        with mock.patch.object(snd.State, "save", side_effect=PermissionError("locked")):
            result = self._send()
        self.assertEqual((result.level, result.headline, result.what_to_do),
                         (LEVEL_ERROR, snd.MSG_STATE_UNSAVED, snd.TODO_SUPPORT))
        self.assertEqual(self._bundles(), [])

    def test_a_save_failing_part_way_stops_the_loop(self):
        real, calls = snd.State.save, []

        def flaky(self_):
            calls.append(1)
            if len(calls) >= 3:                     # probe, pre-loop, then the first visit's record
                raise OSError("disk full")
            return real(self_)

        with mock.patch.object(snd.State, "save", flaky):
            result = self._send()
        self.assertEqual(result.level, LEVEL_ERROR)
        self.assertEqual(result.headline, snd.MSG_STATE_UNSAVED_SOME + " The other 1 visit was sent.")
        self.assertEqual(len(self._bundles()), 1, "stopped after the visit whose record could not be saved")

    def test_a_damaged_state_falls_back_to_its_previous_copy(self):
        self._send()
        self._send()                                # the second save keeps a .bak of the first
        path = snd.home_dir() / snd.STATE_NAME
        self.assertTrue(path.with_name("state.json.bak").is_file())
        path.write_text("{ damaged", encoding="utf-8")
        state = snd.State()
        self.assertTrue(state.recovered)
        self.assertEqual(len(state.visits), 3)
        self.assertEqual(self._plan().visits, [], "nothing is re-sent")
        self.assertEqual(status.delivery_status(self.settings).last_send_at is not None, True)

    def test_adoption_only_when_the_bundle_was_made_from_the_same_data(self):
        """S11: a lost state adopts outbox bundles, except one whose manifest data_hash differs."""
        self._send()
        snd.close_logging()    # an open log file cannot be deleted on Windows
        shutil.rmtree(snd.home_dir())
        rows = base.synthetic_rows()
        for r in _visit_rows(rows, 196, date="21/11/2026"):
            r["T_SICI_1.0ms"] = 150.0
        self._rewrite(rows)
        plan = self._plan()
        self.assertEqual(sorted(a[0] for a in plan.adopt), ["SNBR-195_20261120", "SNBR-197_20261122"])
        self.assertEqual([(p.visit.base, p.reason) for p in plan.visits], [("SNBR-196_20261121", REASON_CHANGED)])
        result = snd.send(plan, self.settings)
        self.assertEqual([s.bundle for s in result.sent], ["SNBR-196_20261121_v2"])

    def test_bundles_without_a_data_hash_are_adopted_as_before(self):
        self._send()
        for folder in self.outbox.iterdir():
            m = json.loads((folder / "manifest.json").read_text())
            del m["data_hash"]
            (folder / "manifest.json").write_text(json.dumps(m))
        snd.close_logging()    # an open log file cannot be deleted on Windows
        shutil.rmtree(snd.home_dir())
        rows = base.synthetic_rows()
        for r in _visit_rows(rows, 196, date="21/11/2026"):
            r["T_SICI_1.0ms"] = 150.0
        self._rewrite(rows)
        self.assertEqual(len(self._plan().adopt), 3)


# ----------------------------------------------------------------------------- S8: partial-data guard

class GuardTests(base.SenderTestCase):
    def test_participants_are_counted_with_the_study_as_matching_reads_it(self):
        rows = base.synthetic_rows()
        extra = [dict(r, Study=s) for r in rows if r["ID"] in (10, 11) for s in ("AASNBR", "", "AA-SNBR")]
        df = V2H.load_existing_csv(base.write_archive(self.tmp / "dup.csv", rows + extra))
        self.assertEqual(snd.count_participants(df), 28)

    def _older(self):
        return self.df[~self.df["Date"].isin(["21/11/2026", "22/11/2026"])]

    def test_older_data_is_refused_until_accepted(self):
        snd.export_all_send(self.df, self.settings, now=dt.datetime(2026, 11, 27, 9, 0, 0))
        older = self._older()
        self.assertGreaterEqual(snd.count_participants(older), snd.required_participants(28))
        result = snd.export_all_send(older, self.settings, now=dt.datetime(2026, 11, 27, 10, 0, 0))
        self.assertEqual((result.level, result.headline, result.what_to_do),
                         (LEVEL_ERROR, "This data ends on 20 Nov 2026, before the newest visit already used "
                                       "(22 Nov 2026), so it was not sent.", snd.TODO_OLDER))
        self.assertEqual(self._archive_files(), ["df_20261127090000.csv"])
        self.assertEqual(snd.plan_for_export_page(self.settings, older).problem,
                         "This data ends on 20 Nov 2026, before the newest visit already used (22 Nov 2026), "
                         "so it will not be sent.")
        accepted = snd.accept_archive(older, self.settings)
        self.assertEqual(accepted.level, LEVEL_OK)
        self.assertEqual(accepted.headline, "This data (26 participants, newest visit 20 Nov 2026) is now the "
                                            "accepted data. Nothing was sent yet.")
        self.assertEqual(self._bundles(), ["SNBR-195_20261120", "SNBR-196_20261121", "SNBR-197_20261122"])
        self.assertEqual(snd.State().archive["newest"], "2026-11-20")
        again = snd.export_all_send(older, self.settings, now=dt.datetime(2026, 11, 27, 11, 0, 0))
        self.assertEqual(again.headline, snd.MSG_NOTHING_NEW)

    def test_pick_archive_skips_a_newer_file_with_older_data(self):
        base.write_archive(self.archive_dir / "df_20261126090000.csv", base.synthetic_rows())
        self.assertEqual(len(snd.send_now(self.settings).sent), 3)
        rows = [r for r in base.synthetic_rows() if r["Date"] not in ("21/11/2026", "22/11/2026")]
        base.write_archive(self.archive_dir / "df_20261127090000.csv", rows)
        self.assertEqual(snd.pick_archive(self.archive_dir).path.name, "df_20261126090000.csv")

    def test_accept_archive_from_a_file_and_its_refusals(self):
        path = base.write_archive(self.archive_dir / "df_20261127090000.csv", base.synthetic_rows())
        self.assertEqual(snd.accept_archive(path, self.settings).level, LEVEL_OK)
        self.assertEqual(snd.State().archive["participants"], 28)
        few = V2H.load_existing_csv(base.write_archive(
            self.tmp / "few.csv", [r for r in base.synthetic_rows() if r["ID"] in (195, 196)]))
        self.assertEqual(snd.accept_archive(few, self.settings).headline,
                         "This data has only 3 participants, so it was not accepted.")
        self.assertEqual(snd.accept_archive(self.tmp / "missing.csv", self.settings).headline,
                         snd.MSG_ACCEPT_UNREADABLE)
        self.assertEqual(snd.accept_archive(self.df, TmsSettings()).headline, snd.MSG_NOT_SET_UP)
        self.assertEqual(snd.State().archive["participants"], 28, "refusals change nothing")


# ----------------------------------------------------------------------------- S9: environment failures

class EnvironmentFailureTests(base.SenderTestCase):
    def test_folder_errors_are_not_counted_as_tries(self):
        real = ex.export_bundle_result

        def locked(df, pid, day, *a, **kw):
            if str(pid).endswith("196"):
                raise PermissionError("OneDrive holds the folder")
            return real(df, pid, day, *a, **kw)

        with mock.patch.object(ex, "export_bundle_result", locked):
            for _ in range(tms_send_max() + 1):
                result = self._send()
        self.assertEqual(result.failed[0].attempts, 0)
        self.assertEqual(result.failed[0].message,
                         "SNBR-196 (21 Nov 2026) could not be sent; it will be tried again on the next send.")
        self.assertEqual(snd.State().gave_up(), [])
        self.assertEqual(len(self._send().sent), 1, "tried again once the folder works")

    def test_an_outbox_that_disappears_stops_the_send(self):
        real, gone = ex.export_bundle_result, self.tmp / "away"

        def vanish(df, pid, day, *a, **kw):
            if str(pid).endswith("197"):
                return real(df, pid, day, *a, **kw)
            self.outbox.rename(gone)
            raise FileNotFoundError("outbox")

        with mock.patch.object(ex, "export_bundle_result", vanish):
            result = self._send()
        self.assertEqual((result.level, result.headline, result.what_to_do),
                         (LEVEL_ERROR, snd.MSG_OUTBOX_LOST + " The other 1 visit was sent.", snd.TODO_OUTBOX))
        self.assertEqual(len(result.failed), 1, "stopped: SNBR-195 was not attempted")

    def test_visits_that_gave_up_stay_visible(self):
        real = ex.export_bundle_result

        def broken(df, pid, day, *a, **kw):
            if str(pid).endswith("196"):
                raise RuntimeError("boom")
            return real(df, pid, day, *a, **kw)

        with mock.patch.object(ex, "export_bundle_result", broken):
            for _ in range(tms_send_max()):
                self._send()
        later = self._send()
        self.assertEqual(later.level, LEVEL_INFO)
        self.assertEqual(later.headline, "Nothing new to send. 1 earlier visit could not be sent, see Settings → "
                                         "TMS Results.")
        self.assertEqual(later.what_to_do, snd.TODO_VISIT_GAVE_UP)
        self.assertIn("TMS results: 1 visit could not be sent, see Settings → TMS Results",
                      status.attention_line(self.settings))
        saved = snd.export_all_send(self.df, self.settings, now=dt.datetime(2026, 11, 27, 9, 0, 0))
        self.assertTrue(saved.headline.startswith(snd.MSG_NOTHING_NEW + " 1 earlier visit"), saved.headline)

    def test_outbox_writability_is_probed_with_a_file(self):
        with mock.patch.object(snd.os, "access", return_value=False):
            self.assertEqual(snd._outbox_problem(self.outbox), "")
        with mock.patch.object(snd, "is_writable", return_value=False):
            self.assertEqual(snd._outbox_problem(self.outbox), snd.MSG_OUTBOX_UNWRITABLE)


def tms_send_max():
    import tms_send

    return tms_send.MAX_ATTEMPTS


# ----------------------------------------------------------------------------- S10: re-plan

class ReplanTests(base.SenderTestCase):
    def test_a_newer_archive_saved_after_the_plan_is_used(self):
        rows = base.synthetic_rows()
        first = base.write_archive(self.archive_dir / "df_20261126090000.csv",
                                   [r for r in rows if not (r["ID"] == 197)])
        plan = snd.plan_send(first, self.settings)
        self.assertNotIn("SNBR-197_20261122", self._bases(plan))
        newer = base.write_archive(self.archive_dir / "df_20261127090000.csv", rows)
        result = snd.send(plan, self.settings)
        self.assertEqual(result.archive_csv, newer)
        self.assertIn("SNBR-197_20261122", [s.bundle for s in result.sent])


# ----------------------------------------------------------------------------- S13: receipts and deletes

class ReceiptAndDeleteTests(base.SenderTestCase):
    def _one(self):
        self.settings.start_date = dt.date(2026, 11, 22)
        self._send()
        return self.outbox / "SNBR-197_20261122"

    def test_only_a_matching_receipt_deletes_a_bundle(self):
        folder = self._one()
        receipt = self.receipts / f"{folder.name}.json"
        for body in ("{}", "[]", "not json",
                     json.dumps({"manifest_sha256": base.sha256(folder / "manifest.json")}),
                     json.dumps({"bundle": "SNBR-197_20261122_v2",
                                 "manifest_sha256": base.sha256(folder / "manifest.json")})):
            receipt.write_text(body, encoding="utf-8")
            self.assertEqual(snd.cleanup_outbox(self.outbox, self.receipts), [], body)
            self.assertTrue(folder.is_dir())
        base.write_receipt(self.receipts, folder)
        self.assertEqual(snd.cleanup_outbox(self.outbox, self.receipts), [folder.name])
        self.assertFalse(folder.exists())

    def test_a_half_deleted_bundle_is_finished_next_time_and_never_reported_early(self):
        folder = self._one()
        base.write_receipt(self.receipts, folder)
        with mock.patch.object(snd.os, "rename", side_effect=PermissionError("held")):
            self.assertEqual(snd.cleanup_outbox(self.outbox, self.receipts), [])
        self.assertTrue((folder / "manifest.json").is_file(), "a locked bundle stays complete")
        real_rmtree = shutil.rmtree
        with mock.patch.object(snd.shutil, "rmtree",
                               side_effect=lambda p, ignore_errors=False: (Path(p) / "manifest.json").unlink()):
            removed = snd.cleanup_outbox(self.outbox, self.receipts)
        self.assertEqual(removed, [], "not reported before it is really gone")
        self.assertFalse(folder.exists(), "no longer a bundle the bridge or the status sees")
        leftovers = [p.name for p in self.outbox.iterdir()]
        self.assertEqual(leftovers, [f".{folder.name}.{os.getpid()}.deleting.partial"])
        self.assertTrue(leftovers[0].startswith(".") and leftovers[0].endswith(".partial"),
                        "the bridge (/XD .*.partial) never copies it")
        self.assertIs(shutil.rmtree, real_rmtree)
        self.assertEqual(snd.cleanup_outbox(self.outbox, self.receipts), leftovers)
        self.assertEqual(list(self.outbox.iterdir()), [])


# ----------------------------------------------------------------------------- S15: unreadable visits

class UnreadableVisitTests(base.SenderTestCase):
    def test_one_unreadable_visit_does_not_block_the_others(self):
        real = ex.visit_data_hash

        def broken(df, study, number, day, spec=ex.HASH_SPEC):
            if number == 196:
                raise ValueError("cell value Zelda")
            return real(df, study, number, day, spec)

        snd.setup_logging()
        with mock.patch.object(ex, "visit_data_hash", broken):
            plan = self._plan()
            self.assertEqual(self._bases(plan), ["SNBR-197_20261122", "SNBR-195_20261120"])
            self.assertEqual(plan.unreadable, 1)
            result = snd.send(plan, self.settings)
        self.assertEqual(result.level, LEVEL_INFO)
        self.assertEqual(result.headline, "Sent 2 visits. They reach the fellow app in about 15 minutes. "
                                          "1 visit could not be read.")
        self.assertEqual(result.what_to_do, snd.TODO_SUPPORT)
        log_text = snd.log_path().read_text(encoding="utf-8")
        self.assertIn("ValueError at", log_text)
        self.assertNotIn("Zelda", log_text)


# ----------------------------------------------------------------------------- S16: logs

class LogTests(base.SenderTestCase):
    def test_other_archive_names_and_exception_messages_never_reach_the_log(self):
        named = base.write_archive(self.tmp / f"{NAME.replace(' ', '_')}_{MRN}.csv", base.synthetic_rows())
        with mock.patch.object(V2H, "build_cmap_table_figure", side_effect=RuntimeError(f"cell {NAME}")):
            result = self._send(csv_path=named)
        self.assertEqual(result.sent[-1].slide_errors, ["cmap_table: RuntimeError"])
        text = snd.log_path().read_text(encoding="utf-8")
        for needle in ("Zelda", "Quimby", MRN, "Traceback"):
            self.assertNotIn(needle, text)
        self.assertIn("(other file)", text)
        self.assertIn("Slide cmap_table for SNBR-195 failed: RuntimeError at", text)


# ----------------------------------------------------------------------------- S17: slide retry

class SlideRetryTests(base.SenderTestCase):
    def test_a_visit_with_failed_slides_is_tried_once_more(self):
        self.settings.start_date = dt.date(2026, 11, 20)
        with mock.patch.object(V2H, "build_cmap_table_figure", side_effect=RuntimeError("x")):
            first = self._send()
            self.assertEqual([s.bundle for s in first.sent if s.slide_errors], ["SNBR-195_20261120"])
            entry = self._state()["visits"]["SNBR-195_20261120"]
            self.assertEqual((entry["slide_errors"], entry["slide_retries"]), (True, 0))
            plan = self._plan()
            self.assertEqual([(p.visit.base, p.reason) for p in plan.visits],
                             [("SNBR-195_20261120", snd.REASON_SLIDE_RETRY)])
            second = snd.send(plan, self.settings)
            self.assertEqual([s.bundle for s in second.sent], ["SNBR-195_20261120_v2"])
            self.assertEqual(self._state()["visits"]["SNBR-195_20261120"]["slide_retries"], 1)
            self.assertEqual(self._plan().visits, [], "once only")

    def test_a_successful_retry_clears_the_flag(self):
        self.settings.start_date = dt.date(2026, 11, 20)
        with mock.patch.object(V2H, "build_cmap_table_figure", side_effect=RuntimeError("x")):
            self._send()
        self.assertEqual([s.bundle for s in self._send().sent], ["SNBR-195_20261120_v2"])
        self.assertNotIn("slide_errors", self._state()["visits"]["SNBR-195_20261120"])
        self.assertEqual(self._plan().visits, [])


# ----------------------------------------------------------------------------- V7 / V13

class ArchiveFileTests(base.SenderTestCase):
    def test_a_file_that_could_not_be_loaded_is_tried_again(self):
        """V7: "could not be loaded" is not cached (OneDrive may have held the file for a moment)."""
        path = base.write_archive(self.archive_dir / "df_20261127090000.csv", base.synthetic_rows())
        real = V2H.load_existing_csv
        with mock.patch.object(V2H, "load_existing_csv", side_effect=PermissionError("held")):
            self.assertIsNone(snd.pick_archive(self.archive_dir).path)
        with mock.patch.object(V2H, "load_existing_csv", side_effect=real):
            self.assertEqual(snd.pick_archive(self.archive_dir).path, path)

    def test_saving_the_archive_retries_a_held_file(self):
        """V13"""
        real, calls = os.replace, []

        def held_once(src, dst):
            calls.append(dst)
            if len(calls) == 1:
                raise PermissionError("antivirus")
            return real(src, dst)

        with mock.patch.object(snd.os, "replace", held_once), mock.patch.object(snd.time, "sleep"):
            saved = snd.save_archive(self.df, self.settings, now=dt.datetime(2026, 11, 27, 9, 0, 0))
        self.assertEqual(saved.path.name, "df_20261127090000.csv")
        self.assertEqual(len(calls), 2)
        self.assertEqual(self._archive_files(), ["df_20261127090000.csv"])


# ----------------------------------------------------------------------------- V15: the Export page line

class ExportPageLineTests(base.SenderTestCase):
    def test_problems_are_worded_before_anything_is_attempted(self):
        partial = self.df[pd.to_numeric(self.df["ID"]).isin([195, 196, 197])]
        plan = snd.plan_for_export_page(self.settings, partial)
        self.assertEqual(plan.problem, "This data has only 4 participants, so it will not be sent.")
        self.assertNotIn("was not sent", plan.problem)
        self.assertEqual(snd.plan_for_export_page(self.settings, None).problem, "There is no data to send.")
        self.assertEqual(snd.plan_for_export_page(TmsSettings(), self.df).problem,
                         "TMS results are not set up yet, so nothing will be sent.")
        for name in dir(snd):
            if name.startswith("MSG_PLAN_"):
                self.assertNotIn("was not sent", getattr(snd, name), name)


if __name__ == "__main__":
    unittest.main()
