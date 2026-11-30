---
name: release-notes
description: Write release notes from a list of changes. Use it when someone asks for the notes of a release.
---

# Release notes

1. Get the changes with read_changes.
2. Run scripts/format_notes.py with the version as its argument, and
   pass the changes on stdin, one per line. It writes notes.md.

Reply with where the notes are and how many changes they list.
