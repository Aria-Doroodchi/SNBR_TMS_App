"""Entry point for SNBR Clinical Reports, the clinical collaborators' app."""

import sys
from pathlib import Path

# Ensure the SNBR_TMS_App package is importable when running directly.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from gui import macos_tk  # noqa: E402

# Must run before anything imports matplotlib (see gui/macos_tk.py).
macos_tk.use_persistent_mpl_cache("SNBR_Clinical_Reports")

from clinical_gui.app import ClinicalApp  # noqa: E402


def main():
    app = ClinicalApp()
    app.mainloop()


if __name__ == "__main__":
    main()
