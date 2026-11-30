"""Check a video title: its length, and long words in capitals.

Usage: python scripts/check_title.py <title>
Standard library only.
"""

import sys

LIMIT = 70

title = " ".join(sys.argv[1:]).strip()
if not title:
    sys.exit("give the title as arguments")

print(f"{len(title)} characters (limit {LIMIT})")
if len(title) > LIMIT:
    print(f"too long by {len(title) - LIMIT}")
loud = [w for w in title.split() if len(w) > 3 and w.isupper()]
if loud:
    print("in capitals: " + ", ".join(loud))
