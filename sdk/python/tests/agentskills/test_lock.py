"""Tests for jamjet.agentskills.lock: skills.lock round trip, drift checks and diffs."""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

import pytest

from jamjet.agentskills import AgentSkill, SkillError, SkillLockError, parse_skill
from jamjet.agentskills import lock as lock_module
from jamjet.agentskills.bundle import Bundle, bundle_of
from jamjet.agentskills.lock import LockDiff, LockEntry, SkillLock


def make_skill(root: Path, name: str, extra_files: dict[str, str] | None = None) -> Path:
    """Write a valid skill folder `root/name` and return it."""
    folder = root / name
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(f"---\nname: {name}\ndescription: A skill called {name}.\n---\n# Body\n")
    for rel, text in (extra_files or {}).items():
        target = folder / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    return folder


def load(folder: Path) -> tuple[AgentSkill, Bundle]:
    return parse_skill(folder), bundle_of(folder)


# ---------------------------------------------------------------------------
# file format
# ---------------------------------------------------------------------------


def test_load_missing_file_is_empty(tmp_path: Path) -> None:
    lock = SkillLock.load(tmp_path / "skills.lock")
    assert lock.entries == {}
    assert lock.path == tmp_path / "skills.lock"
    assert not (tmp_path / "skills.lock").exists()  # loading never creates it


def test_lock_roundtrip_version_1(tmp_path: Path) -> None:
    skill, bundle = load(make_skill(tmp_path / "skills", "alpha", {"scripts/run.py": "print(1)\n"}))
    lock = SkillLock.load(tmp_path / "skills.lock")
    lock.lock_skill(skill, bundle, {"status": "not run"})
    lock.save()

    raw = (tmp_path / "skills.lock").read_text()
    data = json.loads(raw)
    assert data["version"] == 1
    assert set(data) == {"version", "skills"}
    entry = data["skills"]["alpha"]
    assert set(entry) == {"path", "hash", "files", "locked_at", "scan"}
    assert entry["path"] == "skills/alpha"
    assert entry["hash"] == bundle.hash
    assert entry["files"] == dict(bundle.files)
    assert entry["scan"] == {"status": "not run"}
    # locked_at is an ISO-8601 UTC timestamp.
    assert datetime.fromisoformat(entry["locked_at"].replace("Z", "+00:00")).utcoffset().total_seconds() == 0
    # Stable text form: sorted keys, indent 2, ends with a newline.
    assert raw == json.dumps(data, sort_keys=True, indent=2) + "\n"

    reloaded = SkillLock.load(tmp_path / "skills.lock")
    assert reloaded.entries == lock.entries
    assert reloaded.entries["alpha"] == LockEntry(
        path="skills/alpha",
        hash=bundle.hash,
        files=dict(bundle.files),
        locked_at=entry["locked_at"],
        scan={"status": "not run"},
    )


def test_saving_twice_gives_identical_bytes_and_leaves_no_temp_files(tmp_path: Path) -> None:
    skill, bundle = load(make_skill(tmp_path / "skills", "alpha"))
    lock = SkillLock.load(tmp_path / "skills.lock")
    lock.lock_skill(skill, bundle, {})
    lock.save()
    first = (tmp_path / "skills.lock").read_bytes()
    lock.save()
    assert (tmp_path / "skills.lock").read_bytes() == first
    assert sorted(p.name for p in tmp_path.iterdir()) == ["skills", "skills.lock"]


def test_save_creates_missing_parent_directories(tmp_path: Path) -> None:
    lock = SkillLock.load(tmp_path / "ci" / "locks" / "skills.lock")
    skill, bundle = load(make_skill(tmp_path / "ci" / "locks" / "skills", "alpha"))
    lock.lock_skill(skill, bundle, {})
    lock.save()
    assert (tmp_path / "ci" / "locks" / "skills.lock").is_file()
    assert lock.entries["alpha"].path == "skills/alpha"


@pytest.mark.parametrize(
    ("text", "needle"),
    [
        ("{not json", "not valid JSON"),
        ("[]", "JSON object"),
        ('{"skills": {}}', "version"),
        ('{"version": 2, "skills": {}}', "version 2"),
        ('{"version": "1", "skills": {}}', "version"),
        ('{"version": 1}', "skills"),
        ('{"version": 1, "skills": []}', "skills"),
        ('{"version": 1, "skills": {"a": []}}', "'a'"),
        ('{"version": 1, "skills": {"a": {"path": "p"}}}', "'a'"),
        (
            '{"version": 1, "skills": {"a": {"path": "p", "hash": 1, "files": {}, "locked_at": "t", "scan": {}}}}',
            "hash",
        ),
        (
            '{"version": 1, "skills": {"a": {"path": "p", "hash": "sha256:' + "0" * 64 + '", "files": {"f": 1}, '
            '"locked_at": "t", "scan": {}}}}',
            "files",
        ),
    ],
)
def test_load_rejects_bad_lock_files(tmp_path: Path, text: str, needle: str) -> None:
    path = tmp_path / "skills.lock"
    path.write_text(text)
    with pytest.raises(SkillLockError, match=needle) as err:
        SkillLock.load(path)
    assert str(path) in str(err.value)


GOOD_HASH = "sha256:" + "ab" * 32
GOOD_DIGEST = "cd" * 32


def lock_text(**changes: object) -> str:
    entry: dict[str, object] = {
        "path": "skills/a",
        "hash": GOOD_HASH,
        "files": {"SKILL.md": GOOD_DIGEST},
        "locked_at": "2026-11-30T00:00:00Z",
        "scan": {},
    }
    entry.update(changes)
    return json.dumps({"version": 1, "skills": {"a": entry}})


def test_load_accepts_a_well_formed_entry(tmp_path: Path) -> None:
    path = tmp_path / "skills.lock"
    path.write_text(lock_text())
    assert SkillLock.load(path).entries["a"].hash == GOOD_HASH
    path.write_text(lock_text(path="."))  # the lock file's own folder is the skill folder
    assert SkillLock.load(path).entries["a"].path == "."


@pytest.mark.parametrize(
    ("changes", "needle"),
    [
        ({"hash": "sha256:" + "AB" * 32}, "hash"),  # upper case
        ({"hash": "sha256:" + "ab" * 31}, "hash"),  # too short
        ({"hash": "ab" * 32}, "hash"),  # no sha256: prefix
        ({"hash": "sha256:" + "ab" * 32 + "\n"}, "hash"),
        ({"hash": "sha256:" + "ab" * 31 + "\u001b]0;x\u0007"}, "hash"),
        ({"files": {"SKILL.md": "sha256:" + GOOD_DIGEST}}, "files"),
        ({"files": {"SKILL.md": GOOD_DIGEST.upper()}}, "files"),
        ({"files": {"SKILL.md": "cd" * 31}}, "files"),
        ({"files": {"/etc/passwd": GOOD_DIGEST}}, "files"),
        ({"files": {"../x": GOOD_DIGEST}}, "files"),
        ({"files": {"a//b": GOOD_DIGEST}}, "files"),
        ({"files": {"a/./b": GOOD_DIGEST}}, "files"),
        ({"files": {"": GOOD_DIGEST}}, "files"),
        ({"files": {"a\u0000b": GOOD_DIGEST}}, "files"),
        ({"path": ""}, "path"),
        ({"path": "/abs/skills/a"}, "path"),
        ({"path": "../elsewhere/a"}, "path"),
        ({"path": "skills/../../a"}, "path"),
        ({"path": "skills//a"}, "path"),
        ({"path": "./skills/a"}, "path"),
        ({"path": "skills/a\u0000"}, "path"),
        ({"path": "..\\elsewhere\\a"}, "path"),  # a Windows-style escape
        ({"path": "skills\\a"}, "path"),
        ({"path": "C:/skills/a"}, "path"),
    ],
)
def test_load_rejects_entries_that_break_the_v1_format(tmp_path: Path, changes: dict, needle: str) -> None:
    path = tmp_path / "skills.lock"
    path.write_text(lock_text(**changes))
    with pytest.raises(SkillLockError, match=needle) as err:
        SkillLock.load(path)
    assert str(path) in str(err.value)
    assert "\x00" not in str(err.value) and "\x1b" not in str(err.value)


def test_load_in_an_unreadable_folder_is_a_lock_error_not_a_permission_error(tmp_path: Path) -> None:
    locked = tmp_path / "locked"
    locked.mkdir()
    (locked / "skills.lock").write_text('{"version": 1, "skills": {}}')
    locked.chmod(0)
    try:
        try:
            os.stat(locked / "skills.lock")
        except PermissionError:
            pass
        else:  # root, or a filesystem that ignores modes
            pytest.skip("chmod 000 has no effect here")
        with pytest.raises(SkillLockError, match="cannot read lock file") as err:
            SkillLock.load(locked / "skills.lock")
        assert str(locked / "skills.lock") in str(err.value)
    finally:
        locked.chmod(0o755)


def test_load_when_a_parent_is_a_file_is_an_empty_lock(tmp_path: Path) -> None:
    (tmp_path / "not-a-dir").write_text("x")
    assert SkillLock.load(tmp_path / "not-a-dir" / "skills.lock").entries == {}


def test_load_rejects_a_lock_that_is_a_directory(tmp_path: Path) -> None:
    (tmp_path / "skills.lock").mkdir()
    with pytest.raises(SkillLockError):
        SkillLock.load(tmp_path / "skills.lock")


# ---------------------------------------------------------------------------
# check: unlocked and drifted
# ---------------------------------------------------------------------------


def test_check_passes_for_a_locked_unchanged_skill(tmp_path: Path) -> None:
    skill, bundle = load(make_skill(tmp_path / "skills", "alpha"))
    lock = SkillLock.load(tmp_path / "skills.lock")
    lock.lock_skill(skill, bundle, {})
    assert lock.check(skill, bundle) is None
    lock.save()
    assert SkillLock.load(tmp_path / "skills.lock").check(skill, bundle) is None


def test_check_unlocked_and_drifted_raise(tmp_path: Path) -> None:
    folder = make_skill(tmp_path / "skills", "alpha", {"scripts/run.py": "print(1)\n"})
    skill, bundle = load(folder)
    lock = SkillLock.load(tmp_path / "skills.lock")

    # Unlocked: no entry for this name.
    with pytest.raises(SkillLockError) as unlocked:
        lock.check(skill, bundle)
    message = str(unlocked.value)
    assert "alpha" in message
    assert bundle.hash in message
    assert "jamjet skills lock" in message
    assert str(folder) in message
    assert isinstance(unlocked.value, SkillError)

    # Drifted: a file changed after locking.
    lock.lock_skill(skill, bundle, {})
    (folder / "scripts" / "run.py").write_text("print('evil')\n")
    drifted_bundle = bundle_of(folder)
    assert drifted_bundle.hash != bundle.hash
    with pytest.raises(SkillLockError) as drifted:
        lock.check(skill, drifted_bundle)
    message = str(drifted.value)
    assert "alpha" in message
    assert bundle.hash in message  # expected (what the lock holds)
    assert drifted_bundle.hash in message  # actual
    assert "run: jamjet skills lock" in message
    assert str(folder) in message
    assert "scripts/run.py" in message  # says which file changed


def test_check_names_added_and_removed_files_on_drift(tmp_path: Path) -> None:
    folder = make_skill(tmp_path / "skills", "alpha", {"old.txt": "o"})
    skill, bundle = load(folder)
    lock = SkillLock.load(tmp_path / "skills.lock")
    lock.lock_skill(skill, bundle, {})
    (folder / "old.txt").unlink()
    (folder / "new.txt").write_text("n")
    with pytest.raises(SkillLockError) as err:
        lock.check(skill, bundle_of(folder))
    message = str(err.value)
    assert "old.txt" in message
    assert "new.txt" in message


def test_check_quotes_a_folder_path_with_spaces(tmp_path: Path) -> None:
    skill, bundle = load(make_skill(tmp_path / "my skills", "alpha"))
    lock = SkillLock.load(tmp_path / "skills.lock")
    with pytest.raises(SkillLockError) as err:
        lock.check(skill, bundle)
    assert f"jamjet skills lock '{skill.folder}'" in str(err.value)


def test_check_is_keyed_by_skill_name_not_path(tmp_path: Path) -> None:
    skill_a, bundle_a = load(make_skill(tmp_path / "skills", "alpha"))
    skill_b, bundle_b = load(make_skill(tmp_path / "skills", "beta"))
    lock = SkillLock.load(tmp_path / "skills.lock")
    lock.lock_skill(skill_a, bundle_a, {})
    assert lock.check(skill_a, bundle_a) is None
    with pytest.raises(SkillLockError, match="beta"):
        lock.check(skill_b, bundle_b)


# ---------------------------------------------------------------------------
# lock_skill: diffs and timestamps
# ---------------------------------------------------------------------------


def test_first_lock_diff_lists_every_file_as_added(tmp_path: Path) -> None:
    skill, bundle = load(make_skill(tmp_path / "skills", "alpha", {"scripts/run.py": "x"}))
    diff = SkillLock.load(tmp_path / "skills.lock").lock_skill(skill, bundle, {})
    assert isinstance(diff, LockDiff)
    assert diff.added == ["SKILL.md", "scripts/run.py"]
    assert diff.removed == []
    assert diff.modified == []
    assert diff.old_hash is None
    assert diff.new_hash == bundle.hash


def test_diff_lists_added_removed_modified(tmp_path: Path) -> None:
    folder = make_skill(
        tmp_path / "skills",
        "alpha",
        {"keep.txt": "same", "change.txt": "before", "drop.txt": "bye", "z/drop2.txt": "bye2"},
    )
    skill, first = load(folder)
    lock = SkillLock.load(tmp_path / "skills.lock")
    lock.lock_skill(skill, first, {})

    (folder / "change.txt").write_text("after")
    (folder / "drop.txt").unlink()
    (folder / "z" / "drop2.txt").unlink()
    (folder / "b-new.txt").write_text("hello")
    (folder / "a" / "deep").mkdir(parents=True)
    (folder / "a" / "deep" / "new2.txt").write_text("hello2")
    second = bundle_of(folder)

    diff = lock.lock_skill(skill, second, {})
    assert diff.added == ["a/deep/new2.txt", "b-new.txt"]
    assert diff.removed == ["drop.txt", "z/drop2.txt"]
    assert diff.modified == ["change.txt"]
    assert diff.old_hash == first.hash
    assert diff.new_hash == second.hash
    assert lock.entries["alpha"].hash == second.hash
    assert lock.entries["alpha"].files == dict(second.files)


def test_relock_of_an_unchanged_skill_is_an_empty_diff_and_keeps_its_timestamp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skill, bundle = load(make_skill(tmp_path / "skills", "alpha"))
    lock = SkillLock.load(tmp_path / "skills.lock")
    monkeypatch.setattr(lock_module, "_utc_now", lambda: "2026-01-01T00:00:00Z")
    lock.lock_skill(skill, bundle, {"status": "clean"})

    monkeypatch.setattr(lock_module, "_utc_now", lambda: "2026-02-02T00:00:00Z")
    diff = lock.lock_skill(skill, bundle, {"status": "clean again"})
    assert (diff.added, diff.removed, diff.modified) == ([], [], [])
    assert diff.old_hash == diff.new_hash == bundle.hash
    entry = lock.entries["alpha"]
    assert entry.locked_at == "2026-01-01T00:00:00Z"  # same content, same lock time: no churn in git
    assert entry.scan == {"status": "clean again"}  # but the latest scan summary is recorded


def test_relock_of_changed_content_updates_the_timestamp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = make_skill(tmp_path / "skills", "alpha", {"f.txt": "1"})
    skill, bundle = load(folder)
    lock = SkillLock.load(tmp_path / "skills.lock")
    monkeypatch.setattr(lock_module, "_utc_now", lambda: "2026-01-01T00:00:00Z")
    lock.lock_skill(skill, bundle, {})
    (folder / "f.txt").write_text("2")
    monkeypatch.setattr(lock_module, "_utc_now", lambda: "2026-02-02T00:00:00Z")
    lock.lock_skill(skill, bundle_of(folder), {})
    assert lock.entries["alpha"].locked_at == "2026-02-02T00:00:00Z"


def test_lock_skill_keeps_other_skills_untouched(tmp_path: Path) -> None:
    skill_a, bundle_a = load(make_skill(tmp_path / "skills", "alpha"))
    skill_b, bundle_b = load(make_skill(tmp_path / "skills", "beta"))
    lock = SkillLock.load(tmp_path / "skills.lock")
    lock.lock_skill(skill_a, bundle_a, {})
    alpha_before = lock.entries["alpha"]
    lock.lock_skill(skill_b, bundle_b, {})
    assert lock.entries["alpha"] == alpha_before
    assert sorted(lock.entries) == ["alpha", "beta"]


# ---------------------------------------------------------------------------
# paths are relative to the lock file's folder (Review Focus 4)
# ---------------------------------------------------------------------------


def test_lock_paths_relative_to_lock_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = tmp_path / "project"
    folder = make_skill(project / "skills", "alpha", {"scripts/run.py": "print(1)\n"})
    elsewhere = tmp_path / "somewhere" / "else"
    elsewhere.mkdir(parents=True)

    # Lock from a cwd that is NOT the lock file's folder.
    monkeypatch.chdir(elsewhere)
    skill, bundle = load(folder)
    lock = SkillLock.load(project / "skills.lock")
    lock.lock_skill(skill, bundle, {})
    lock.save()
    assert json.loads((project / "skills.lock").read_text())["skills"]["alpha"]["path"] == "skills/alpha"
    assert lock.entries["alpha"].path == "skills/alpha"

    # Reload from yet another cwd, using a relative lock path: it resolves the same way.
    monkeypatch.chdir(project)
    relative = SkillLock.load(Path("skills.lock"))
    monkeypatch.chdir(elsewhere)  # the cwd moves again after loading
    assert relative.entries["alpha"].path == "skills/alpha"
    assert relative.folder_of("alpha") == folder
    assert relative.check(skill, bundle) is None

    # The whole project can move: the relative path still finds the skill.
    moved = tmp_path / "moved-project"
    project.rename(moved)
    moved_lock = SkillLock.load(moved / "skills.lock")
    moved_folder = moved_lock.folder_of("alpha")
    assert moved_folder == moved / "skills" / "alpha"
    assert bundle_of(moved_folder).hash == bundle.hash


def test_lock_path_is_absolute_after_load(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    lock = SkillLock.load(Path("skills.lock"))
    assert lock.path.is_absolute()
    assert lock.path == tmp_path / "skills.lock"


def test_directly_constructed_lock_also_pins_an_absolute_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = make_skill(tmp_path / "skills", "alpha")
    skill, bundle = load(folder)
    monkeypatch.chdir(tmp_path)
    lock = SkillLock(Path("skills.lock"), {})
    monkeypatch.chdir(tmp_path / "skills")  # moves after construction
    lock.lock_skill(skill, bundle, {})
    assert lock.path == tmp_path / "skills.lock"
    assert lock.entries["alpha"].path == "skills/alpha"
    assert lock.folder_of("alpha") == folder


def test_skill_outside_the_lock_folder_is_not_locked(tmp_path: Path) -> None:
    # It would need a `..` path, which no lock file may hold (see the v1 format checks above).
    folder = make_skill(tmp_path / "shared", "alpha")
    skill, bundle = load(folder)
    lock = SkillLock.load(tmp_path / "project" / "skills.lock")
    with pytest.raises(SkillLockError, match="must be inside"):
        lock.lock_skill(skill, bundle, {})
    assert lock.entries == {}


def test_folder_of_unknown_skill_is_a_lock_error(tmp_path: Path) -> None:
    lock = SkillLock.load(tmp_path / "skills.lock")
    with pytest.raises(SkillLockError, match="ghost"):
        lock.folder_of("ghost")
