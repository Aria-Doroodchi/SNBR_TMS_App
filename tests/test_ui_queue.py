"""gui.ui_queue: a worker thread hands a result to the Tk thread without touching Tk itself.

Tcl is only safe to call from the thread that runs the event loop. On Windows an ``after`` from a worker
while the main thread is building widgets aborts the process (``code 0x80000003``). The tests below prove
the property directly: every Tk call made on behalf of a worker is recorded with its thread, and none of
them is off the main thread.

Hidden windows only (the session's withdrawn ``tk_root``).
"""

from __future__ import annotations

import sys
import threading
import time
import tkinter
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _mainloop import run_mainloop_until  # noqa: E402

from gui.ui_queue import UiQueue  # noqa: E402

ctk = pytest.importorskip("customtkinter")

MAIN = threading.get_ident()


class _Owner:
    """A stand-in widget that fails the test if Tk is touched from any thread but the main one."""

    def __init__(self):
        self.calls = []
        self.alive = True
        self.scheduled = []     # (ms, callback, args)

    def _guard(self, what):
        self.calls.append((what, threading.get_ident()))
        assert threading.get_ident() == MAIN, f"{what} called off the main thread"

    def after(self, ms, callback=None, *args):
        self._guard("after")
        self.scheduled.append((ms, callback, args))
        return f"job{len(self.scheduled)}"

    def after_cancel(self, job):
        self._guard("after_cancel")

    def winfo_exists(self):
        self._guard("winfo_exists")
        return 1 if self.alive else 0

    def report_callback_exception(self, *exc_info):
        self.reported = exc_info


def _post_from_thread(q, callback, *args):
    t = threading.Thread(target=q.post, args=(callback, *args))
    t.start()
    t.join(5)
    assert not t.is_alive()


# ── no Tk call off the main thread ───────────────────────────────────────────────────────────────


def test_the_poll_loop_is_scheduled_by_the_constructor_on_the_main_thread():
    owner = _Owner()
    UiQueue(owner)
    assert [(ms, cb.__name__) for ms, cb, _ in owner.scheduled] == [(50, "_tick")]


def test_post_from_a_worker_touches_no_tk_and_nothing_is_delivered_before_the_loop_runs():
    owner = _Owner()
    q = UiQueue(owner)
    calls_before = list(owner.calls)
    got = []
    _post_from_thread(q, got.append, 1)
    _post_from_thread(q, got.append, 2)
    assert owner.calls == calls_before          # the workers made no Tk call at all
    assert got == []                            # and nothing ran: the loop has not ticked


def test_queued_calls_are_delivered_on_the_main_thread_in_order_when_the_loop_ticks():
    owner = _Owner()
    q = UiQueue(owner)
    seen = []
    _post_from_thread(q, lambda v: seen.append((v, threading.get_ident())), "a")
    _post_from_thread(q, lambda v: seen.append((v, threading.get_ident())), "b")
    _ms, tick, _args = owner.scheduled[0]
    tick()
    assert seen == [("a", MAIN), ("b", MAIN)]
    assert owner.scheduled[-1][1].__name__ == "_tick"      # and it keeps polling


def test_post_on_the_tk_thread_is_scheduled_with_after_not_run_inline():
    owner = _Owner()
    q = UiQueue(owner)
    got = []
    q.post(got.append, 1)
    assert got == []
    _ms, cb, args = owner.scheduled[-1]
    cb(*args)
    assert got == [1]


def test_a_callback_that_raises_is_reported_and_the_rest_still_run():
    owner = _Owner()
    q = UiQueue(owner)
    got = []

    def boom():
        raise ValueError("bad")

    _post_from_thread(q, boom)
    _post_from_thread(q, got.append, "after")
    owner.scheduled[0][1]()
    assert got == ["after"]
    assert owner.reported[0] is ValueError


def test_a_destroyed_owner_drops_its_queue_and_stops_polling():
    owner = _Owner()
    q = UiQueue(owner)
    got = []
    _post_from_thread(q, got.append, 1)
    owner.alive = False
    owner.scheduled[0][1]()
    assert got == []
    n = len(owner.scheduled)
    q.post(got.append, 2)                   # after close: ignored, no Tk call
    _post_from_thread(q, got.append, 3)
    assert len(owner.scheduled) == n        # no new poll was scheduled
    assert got == []


# ── with a real Tk widget ────────────────────────────────────────────────────────────────────────


@pytest.fixture
def host(tk_root):
    frame = ctk.CTkFrame(tk_root)
    yield frame
    if frame.winfo_exists():
        frame.destroy()


def test_real_widget_a_result_posted_before_the_mainloop_lands_on_the_main_thread(tk_root, host):
    q = UiQueue(host)
    seen = []
    worker = threading.Thread(
        target=lambda: q.post(lambda: seen.append(threading.get_ident())))
    worker.start()
    worker.join(5)
    assert seen == []                       # the loop is not running yet
    assert run_mainloop_until(tk_root, lambda: bool(seen), timeout=5)
    assert seen == [MAIN]


def test_real_widget_flush_delivers_at_once(host):
    q = UiQueue(host)
    seen = []
    _post_from_thread(q, seen.append, "x")
    q.flush()
    assert seen == ["x"]


def test_real_widget_destroyed_before_delivery_drops_the_callback_quietly(tk_root, host, capfd):
    q = UiQueue(host)
    seen = []
    _post_from_thread(q, seen.append, "late")
    host.destroy()
    run_mainloop_until(tk_root, lambda: False, timeout=0.3)   # the loop runs a few ticks
    assert seen == []
    assert q._closed
    assert "Traceback" not in capfd.readouterr().err


def test_real_widget_a_callback_touching_a_destroyed_child_is_quiet(tk_root, host, capfd):
    q = UiQueue(host)
    label = ctk.CTkLabel(host, text="")
    label.destroy()
    done = []
    _post_from_thread(q, lambda: label.configure(text="x"))
    _post_from_thread(q, done.append, 1)
    assert run_mainloop_until(tk_root, lambda: bool(done), timeout=5)


# ── the real workers, started while the window is still being built ─────────────────────────────


def test_the_panels_workers_never_call_after_off_the_main_thread(tk_root, monkeypatch, tmp_path):
    """Build the Settings tabs with their genuine status workers; no ``after`` may come from a worker."""
    from gui.controller import AppController
    from gui.folders_panel import FoldersTab
    from gui.tms_results_tab import TmsResultsTab

    off_thread = []
    real_after = tkinter.Misc.after

    def watched_after(self, ms, func=None, *args):
        if threading.get_ident() != MAIN:
            off_thread.append((str(self), func))
        return real_after(self, ms, func, *args)

    monkeypatch.setattr(tkinter.Misc, "after", watched_after)
    started = []
    real_start = threading.Thread.start

    def counting_start(self):
        started.append(self.name)
        return real_start(self)

    monkeypatch.setattr(threading.Thread, "start", counting_start)

    controller = AppController()
    host = ctk.CTkFrame(tk_root)
    try:
        before = threading.active_count()
        folders = FoldersTab(host, controller)
        results = TmsResultsTab(host, controller)
        for view in folders._views.values():        # a folder in every field: each one gets a status worker
            kind = view.field.kind
            value = (
                [{"source": str(tmp_path), "destination": str(tmp_path)}] if kind == "pairs"
                else [str(tmp_path)] if kind == "dirs" else str(tmp_path))
            view.set_values(value, False)
            folders.check(view)
        results.refresh()                           # starts the delivery-status worker
        assert len(started) >= 2
        deadline = time.monotonic() + 10
        while threading.active_count() > before and time.monotonic() < deadline:
            time.sleep(0.02)
        assert off_thread == []
        # The workers' answers are waiting in the queues, and are delivered by the loop.
        run_mainloop_until(tk_root, lambda: False, timeout=0.3)
    finally:
        host.destroy()
    assert off_thread == []
