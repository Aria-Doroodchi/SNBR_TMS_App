"""Send TMS results to the clinic from inside SNBR_TMS_App (Settings -> TMS Results, Export page row).

Replaces the separate SNBR_TMS_Export.exe of the outreach repo (``tms_export/``). Pure Python: no Tk
imports anywhere in this package, so every module is unit-testable without a display.

Modules (the contract; see each module's docstring):

* ``model``    - the shared data types (``TmsSettings``, ``Visit``, ``SendPlan``, ``SendResult``,
                 ``CheckItem``, ``DeliveryStatus``, ...). Owned by the lead; change only by agreement.
* ``exporter`` - bundle building + de-identification, ported unchanged from ``tms_export/exporter.py``.
* ``sender``   - state, archive choice, partial-data guard, ``plan_send`` / ``send`` / ``resend_visit``,
                 outbox clean-up, log.
* ``settings`` - the ``tms_*`` keys in ``core/user_settings.py``: defaults, load/save, start date.
* ``checks``   - "Check setup": a list of ``CheckItem``.
* ``exclusions`` - the app's outlier bounds and manual exclusions as the bundles use them.
* ``status``   - delivery status from the outbox, the receipts folder and the state file.

Fixed values (not settings) live here so every module and the tech guide use the same numbers and the
same contact name.

Python 3.10 compatible.
"""

from __future__ import annotations

__version__ = "1.0.0"

#: The person every "what to do" message names. One constant, easy to change later.
CONTACT_NAME = "Ali Doroodchi"

RETENTION_DAYS = 30               # unreceipted bundles are deleted from the outbox after this
MIN_ARCHIVE_PARTICIPANTS = 20     # a full archive has at least this many participants ...
ARCHIVE_SHARE = 0.8               # ... and at least 80% of the last accepted archive's participants
MAX_ATTEMPTS = 3                  # per visit and data hash; then wait for the data to change
MAX_BUNDLES_PER_SEND = 25         # per click; the rest go on the next send
WAITING_WARN_DAYS = 2             # a bundle waiting longer than this needs attention
MIN_FREE_BYTES = 1024 ** 3        # < 1 GB free on the outbox drive -> warning
DEFAULT_STUDIES = ("SNBR", "CNP")

OUTBOX_FOLDER_NAME = "SNBR_TMS_Outbox"       # inside OneDrive; the bridge bat uses the same names
RECEIPTS_FOLDER_NAME = "SNBR_TMS_Receipts"
ARCHIVE_FILE_PREFIX = "df_"                  # archive CSVs the app saves: df_<YYYYMMDDHHMMSS>.csv

#: Typical time from the outbox to the fellow app (shown in the green result).
DELIVERY_MINUTES = 15
