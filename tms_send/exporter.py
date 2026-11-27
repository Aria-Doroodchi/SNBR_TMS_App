"""Bundle building + de-identification (stub; agent A ports ``tms_export/exporter.py`` here unchanged).

Contract: the public names of outreach ``tms_export/exporter.py`` keep their names and behaviour
(``ExportError``, ``VisitNotFound``, ``IdentityLeak``, ``BUNDLE_FORMAT``, ``BUNDLE_NAME_RE``,
``MANIFEST_NAME``, ``bundle_base_name``, ``bundle_name``, ``visit_data_hash``, ``visit_rows``,
``prepare_frame``, ``cmap_baseline_peak``, ``existing_versions``, ``next_version``, ``audit_text``,
``export_bundle_result``, ``export_bundle``, ``ExportResult``, ...). The ``v2`` handle is
``tms_send._v2.V2`` built from the in-process modules (no path loading). The manifest's
``generator`` names SNBR_TMS_App (version + commit if known) and the archive CSV file name.
"""
