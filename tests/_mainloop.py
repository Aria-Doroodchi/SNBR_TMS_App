"""Run a Tk root's real ``mainloop`` until a condition holds.

The GUI tests normally swap a window's worker for a synchronous stand-in, so
no thread ever calls ``after`` while nothing runs ``mainloop``. That
stand-in also hides whatever the *real* worker does with the result, which
is where a window can wedge itself busy for good. A test that has to cover
that path runs the genuine thread and lets the loop deliver its callback.
"""

from __future__ import annotations

import time


def run_mainloop_until(root, done, timeout: float = 20.0, poll_ms: int = 25) -> bool:
    """Run *root*'s mainloop until ``done()`` is true or *timeout* passes.

    Returns ``done()`` at exit, so a callback that never lands reads as
    ``False`` rather than as a hung test run.
    """
    deadline = time.monotonic() + timeout
    over = [False]

    def check():
        if over[0]:
            return                      # a leftover poll from an earlier loop must not stop a later one
        if done() or time.monotonic() > deadline:
            # Quit on every poll until the loop really returns: on Windows the very first mainloop of a
            # customtkinter root runs the window's own start-up callbacks, and a ``quit`` that lands
            # inside one of them is lost (the loop then spins until the test run is killed).
            root.quit()
        root.after(poll_ms, check)

    root.after(poll_ms, check)
    try:
        root.mainloop()
    finally:
        over[0] = True
    return bool(done())
