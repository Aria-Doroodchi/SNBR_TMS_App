"""Hand a worker thread's result back to the Tk thread without ever touching Tk off that thread.

Tcl is not thread-safe outside a running ``mainloop``. ``widget.after(0, ...)`` called from a worker
raises "main thread is not in main loop" at best, and on Windows aborts the whole process
(``Windows fatal exception: code 0x80000003``) when the main thread is busy building widgets. That
happens in production too: a worker started while the window is still being constructed, before
``mainloop()`` runs.

``UiQueue`` closes that gap. A worker calls ``post(callback, *args)``, which only puts the call into
a ``queue.Queue`` (no Tk call at all). The main thread drains the queue from an ``after`` loop that
the *constructor* schedules (so it is created on the Tk thread); nothing is delivered until the
event loop is actually running, and the loop stops by itself when the widget is destroyed. A callback
for a widget that no longer exists is dropped quietly.

Usage, in a widget's ``__init__`` (before any worker can start)::

    self._ui = UiQueue(self)
    ...
    # in a worker thread:
    self._ui.post(self._show_result, value)

``post`` is also safe on the Tk thread itself (a synchronous stand-in for a worker in a test): it
then schedules the call with ``after(0, ...)`` directly.
"""

from __future__ import annotations

import queue
import sys
import threading
import tkinter
import traceback

POLL_MS = 50


class UiQueue:
    """A thread-safe "run this on the Tk thread" mailbox for one widget."""

    def __init__(self, owner, interval_ms: int = POLL_MS):
        self._owner = owner
        self._interval = interval_ms
        self._queue: queue.Queue = queue.Queue()
        self._tk_thread = threading.get_ident()   # the thread that builds the widgets
        self._job = None
        self._closed = False
        try:
            # Misc.bind, not owner.bind: customtkinter's own ``bind`` attaches to an inner canvas.
            tkinter.Misc.bind(owner, "<Destroy>", self._on_destroy, add="+")
        except Exception:
            pass                # the tick also notices a dead owner, one poll later
        self._schedule()

    # ── worker side ────────────────────────────────────────

    def post(self, callback, *args) -> None:
        """Run ``callback(*args)`` on the Tk thread. Callable from any thread; touches no Tk from a worker."""
        if self._closed:
            return
        if threading.get_ident() == self._tk_thread:
            try:
                self._owner.after(0, self._run_one, callback, args)
            except (RuntimeError, tkinter.TclError):
                pass            # the window is already gone
            return
        self._queue.put((callback, args))

    # ── Tk-thread side ─────────────────────────────────────

    def flush(self) -> None:
        """Deliver everything queued so far, now (Tk thread only; for tests and orderly shutdowns)."""
        self._drain()

    def close(self) -> None:
        """Stop polling and forget anything still queued."""
        self._closed = True
        if self._job is not None:
            try:
                self._owner.after_cancel(self._job)
            except Exception:
                pass
            self._job = None
        self._discard()

    def _on_destroy(self, event) -> None:
        if str(event.widget) == str(self._owner):    # a toplevel also hears its children go
            self.close()

    def _alive(self) -> bool:
        try:
            return bool(self._owner.winfo_exists())
        except Exception:               # the interpreter or the widget is gone
            return False

    def _schedule(self) -> None:
        try:
            self._job = self._owner.after(self._interval, self._tick)
        except (RuntimeError, tkinter.TclError):
            self._job = None
            self._closed = True

    def _tick(self) -> None:
        self._job = None
        if self._closed:
            return
        if not self._alive():
            self.close()
            return
        self._drain()
        if not self._closed:
            self._schedule()

    def _discard(self) -> None:
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                return

    def _drain(self) -> None:
        # Only what is queued now: a callback that posts again waits for the next tick.
        for _ in range(self._queue.qsize()):
            try:
                callback, args = self._queue.get_nowait()
            except queue.Empty:
                return
            self._run_one(callback, args)

    def _run_one(self, callback, args) -> None:
        if self._closed or not self._alive():
            return                      # the widget is gone: drop quietly
        try:
            callback(*args)
        except tkinter.TclError:
            if self._alive():           # owner gone mid-callback is routine; a Tcl error on a live one is not
                self._report()
        except Exception:
            self._report()

    def _report(self) -> None:
        try:
            self._owner.report_callback_exception(*sys.exc_info())
        except Exception:
            traceback.print_exc()
