"""Print the action items in meeting notes read from stdin.

Usage: python scripts/actions.py < notes.txt
Standard library only.
"""

import sys

actions = [
    line.split(":", 1)[1].strip()
    for line in sys.stdin.read().splitlines()
    if line.lower().startswith("action:")
]
word = "action" if len(actions) == 1 else "actions"
print(f"{len(actions)} {word}: " + "; ".join(actions))
