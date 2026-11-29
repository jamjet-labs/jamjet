"""Write notes.md from a list of changes read from stdin.

Usage: python scripts/format_notes.py <version> < changes.txt
Standard library only.
"""

import sys

if len(sys.argv) != 2:
    sys.exit("give the version as the one argument")
version = sys.argv[1]
changes = [
    line.strip().lstrip("-* ").strip()
    for line in sys.stdin.read().splitlines()
    if line.strip()
]
lines = [f"# Release {version}", ""] + [f"- {c}" for c in changes]
with open("notes.md", "w") as f:
    f.write("\n".join(lines) + "\n")
print(f"wrote notes.md: {len(changes)} changes")
