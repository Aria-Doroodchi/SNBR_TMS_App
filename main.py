"""Entry point for the SNBR TMS App."""

import sys
from pathlib import Path

# Ensure the SNBR_TMS_App package is importable when running directly.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from gui import macos_tk  # noqa: E402

# Must run before anything imports matplotlib (see gui/macos_tk.py).
macos_tk.use_persistent_mpl_cache("SNBR_TMS_App")

from gui.app import TMSApp  # noqa: E402


def main():
    app = TMSApp()
    app.mainloop()


if __name__ == "__main__":
    main()
