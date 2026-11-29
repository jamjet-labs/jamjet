"""Tools for the release-notes agent.

Simulated: post_notes posts nothing. It adds a line to posts.log.
"""

from pathlib import Path

from jamjet import tool

POSTS = Path(__file__).with_name("posts.log")

CHANGES = {
    "1.4": [
        "Faster start-up",
        "The export button works again",
        "A dark theme",
    ],
}


@tool
def read_changes(version: str) -> str:
    """The changes merged for a release, one per line."""
    changes = CHANGES.get(version.strip())
    if changes is None:
        return f"No changes recorded for {version!r}."
    return "\n".join(f"- {c}" for c in changes)


@tool
def post_notes(text: str) -> str:
    """Post release notes to the team channel."""
    with POSTS.open("a") as f:
        f.write(text.replace("\n", " ") + "\n")
    return "Posted."
