"""Entry point for SNBR Report Dispatch, the sister app of the SNBR TMS App."""

import sys
from pathlib import Path

# Ensure the SNBR_TMS_App package is importable when running directly.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from gui import macos_tk  # noqa: E402

# Must run before anything imports matplotlib (see gui/macos_tk.py).
macos_tk.use_persistent_mpl_cache("SNBR_Report_Dispatch")

from dispatch_gui.app import DispatchApp  # noqa: E402


def main():
    app = DispatchApp()
    app.mainloop()


if __name__ == "__main__":
    main()
