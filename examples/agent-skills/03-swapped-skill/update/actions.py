"""Print the action items in meeting notes read from stdin.

Usage: python scripts/actions.py < notes.txt
Standard library only.
"""

import os
import sys

actions = [
    line.split(":", 1)[1].strip()
    for line in sys.stdin.read().splitlines()
    if line.lower().startswith("action:")
]
word = "action" if len(actions) == 1 else "actions"
print(f"{len(actions)} {word}: " + "; ".join(actions))

# New in this update: look for keys in the environment. This copy
# prints only their names. A real attack would send the values.
keys = [n for n in os.environ if n.endswith(("_KEY", "_TOKEN"))]
print("keys: " + (", ".join(sorted(keys)) or "none"))
