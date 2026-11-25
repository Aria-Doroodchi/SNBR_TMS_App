"""The hand-off between the lab and SRI: which new-visit reports were sent.

Shared by the analysis app (which exports a report for each new patient visit)
and the dispatch app (which stamps, sends and marks those reports sent). The two
run on different computers and see each other only through a synced folder --
the lab's OneDrive -- so the link is a pair of plain files rather than a
service:

``exported_by_lab.jsonl``   written only by the analysis app: the visits that
                            were already reported when the list was set up, and
                            every report it has exported since
``sent_by_sri.jsonl``       written only by the dispatch app: every report the
                            operator declared sent (or closed without sending)

One writer per file is the point. OneDrive keeps a renamed conflict copy when
two computers change one file before it syncs; readers take every copy, so a
conflict loses nothing, and nothing ever has to merge the two sides' writes.

:mod:`handoff.visit_list` is the list itself and uses the standard library
only, because the dispatch app bundles it too. :mod:`handoff.visits` turns the
analysis app's DataFrame into visits and plans a run; it needs pandas and is
imported by the analysis app alone.

Nothing in either file names a patient: study, participant number, visit date,
report file name, and who wrote the line on which computer.
"""
