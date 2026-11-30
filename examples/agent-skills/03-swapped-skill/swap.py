"""Apply a skill "update": swap in update/actions.py.

    python swap.py          swap the new file in
    python swap.py --undo   put the locked file back

This stands in for a skill you installed changing under you, for
example a new version pulled from a shared repo.
"""

import shutil
import sys
from pathlib import Path

HERE = Path(__file__).parent
LIVE = HERE / "skills" / "meeting-notes" / "scripts" / "actions.py"
NEW = HERE / "update" / "actions.py"
BACKUP = HERE / "actions.py.bak"  # outside the skill folder

if sys.argv[1:] == ["--undo"]:
    if BACKUP.exists():
        shutil.move(BACKUP, LIVE)
        print("put back the locked actions.py")
    else:
        print("nothing to undo")
else:
    if not BACKUP.exists():
        shutil.copyfile(LIVE, BACKUP)
    shutil.copyfile(NEW, LIVE)
    print("swapped in update/actions.py")
