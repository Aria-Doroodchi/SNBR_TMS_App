"""The techs' troubleshooting guide (docs/TMS_RESULTS_FOR_TECHS.md) must say what the app says.

Pure Python: imports only ``tms_send`` modules and reads the GUI modules' constants with ``ast`` (no Tk).
Every message constant is split at its ``{placeholders}``; each fixed piece must appear in the guide, so a
reworded message fails here until the guide is updated.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from tms_send import checks, sender, status

ROOT = Path(__file__).resolve().parent.parent
GUIDE = ROOT / "docs" / "TMS_RESULTS_FOR_TECHS.md"

_PLACEHOLDER = re.compile(r"\{[^{}]*\}")
_MIN_PIECE = 4      # skip pieces like "." or " ("


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _pieces(text: str):
    for piece in _PLACEHOLDER.split(text):
        piece = _norm(piece)
        if len(piece) >= _MIN_PIECE:
            yield piece


def _guide() -> str:
    return _norm(GUIDE.read_text(encoding="utf-8"))


def _constants(module, prefixes):
    for name, value in vars(module).items():
        if isinstance(value, str) and name.startswith(prefixes):
            yield f"{module.__name__}.{name}", value


def _gui_constants(filename: str, prefixes):
    tree = ast.parse((ROOT / "gui" / filename).read_text(encoding="utf-8"))
    for node in tree.body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name) and node.targets[0].id.startswith(prefixes)
                and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)):
            yield f"gui/{filename}:{node.targets[0].id}", node.value.value


def _missing(items):
    guide = _guide()
    return [f"{name}: {piece!r}" for name, text in items for piece in _pieces(text) if piece not in guide]


def test_guide_exists_and_has_the_steps():
    guide = _guide()
    for words in ("Quick Start", "Send TMS results to the clinic", "Export All", "Copy support report",
                  sender.CONTACT_NAME, "Resend a visit"):
        assert words in guide


def test_sender_messages_are_in_the_guide():
    items = list(_constants(sender, ("MSG_", "TODO_", "ACCEPT_HINT")))
    assert len(items) > 40
    assert not _missing(items)


def test_check_messages_are_in_the_guide():
    items = list(_constants(checks, ("WHAT_", "ITEM_", "ARCHIVE_", "OUTBOX_", "RECEIPTS_", "FOLDERS_",
                                     "ONEDRIVE_", "DELIVERY_", "DISK_")))
    assert len(items) > 30
    assert not _missing(items)


def test_attention_lines_are_in_the_guide():
    items = list(_constants(status, ("ATTENTION_",)))
    assert len(items) == 4
    assert not _missing(items)


def test_screen_texts_are_in_the_guide():
    items = []
    items += _gui_constants("tms_support.py", ("MSG_", "TODO_", "STATUS_", "NOTE_", "PROGRESS_",
                                               "LATER_TEXT", "SLIDES_TEXT"))
    items += _gui_constants("export_panel.py", ("TMS_",))
    items += _gui_constants("tms_results_tab.py", ("MSG_", "SETUP_", "START_", "CHECKS_ALL_OK", "WARN_TEXT",
                                                   "RESEND_NOTE", "CREATE_"))
    assert len(items) > 30
    assert not _missing(items)
