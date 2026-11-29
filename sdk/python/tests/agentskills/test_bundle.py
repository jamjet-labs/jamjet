"""Tests for jamjet.agentskills.bundle: the canonical hash of a skill folder and per-file verification."""

from __future__ import annotations

import hashlib
import os
import random
from pathlib import Path

import pytest

from jamjet.agentskills import SkillError, SkillLockError, SkillSpecError
from jamjet.agentskills import bundle as bundle_module
from jamjet.agentskills.bundle import (
    MAX_FILE_BYTES,
    MAX_SKILL_BYTES,
    Bundle,
    bundle_of,
    canonical_hash,
    verify_file,
)

MB = 1024 * 1024


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_files(folder: Path, files: dict[str, bytes | str]) -> Path:
    """Write `files` under `folder` (relative posix path -> content), in dict order."""
    for rel, content in files.items():
        target = folder / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content.encode() if isinstance(content, str) else content)
    return folder


def symlink(link: Path, target: str) -> None:
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):  # pragma: no cover - platforms without symlink rights
        pytest.skip("cannot create symlinks here")


# ---------------------------------------------------------------------------
# hash
# ---------------------------------------------------------------------------


def test_constants_are_one_and_ten_mebibytes() -> None:
    assert MAX_FILE_BYTES == 1024 * 1024
    assert MAX_SKILL_BYTES == 10 * 1024 * 1024


def test_hash_stable_across_listing_order(tmp_path: Path) -> None:
    files: dict[str, bytes | str] = {
        "SKILL.md": "---\nname: x\n---\n",
        "scripts/run.py": "print('hi')\n",
        "scripts/lib/util.py": "X = 1\n",
        "references/a.md": "alpha",
        ".hidden": "dot",
        "a.txt": "dot txt",
        "a/b": "slash",
        "a-b/x": "dash",
    }
    forward = write_files(tmp_path / "one", dict(files))
    backward = write_files(tmp_path / "two", dict(reversed(list(files.items()))))
    shuffled_items = list(files.items())
    random.Random(7).shuffle(shuffled_items)
    shuffled = write_files(tmp_path / "three", dict(shuffled_items))

    first = bundle_of(forward)
    assert bundle_of(backward) == first
    assert bundle_of(shuffled) == first
    assert first.hash.startswith("sha256:")
    assert len(first.hash) == len("sha256:") + 64


def test_canonical_hash_ignores_input_order_and_sorts_by_posix_string() -> None:
    records = [
        ("a/x", 1, sha(b"1")),
        ("a-b/x", 2, sha(b"22")),
        ("a.txt", 3, sha(b"333")),
        ("b", 0, sha(b"")),
    ]
    reference = canonical_hash(records)
    for seed in range(5):
        shuffled = list(records)
        random.Random(seed).shuffle(shuffled)
        assert canonical_hash(shuffled) == reference
    # Pins the form: sorted by the posix path as a string ("a-b/x" < "a.txt" < "a/x"),
    # NOT by Path parts (which would put "a/x" before "a-b/x").
    expected_lines = b"".join(
        f"{path}\0{size}\0{digest}\n".encode() for path, size, digest in sorted(records, key=lambda r: r[0])
    )
    assert [r[0] for r in sorted(records, key=lambda r: r[0])] == ["a-b/x", "a.txt", "a/x", "b"]
    assert reference == "sha256:" + hashlib.sha256(expected_lines).hexdigest()


def test_bundle_hash_matches_independent_canonical_form(tmp_path: Path) -> None:
    folder = write_files(
        tmp_path / "skill",
        {"SKILL.md": b"hello\n", "a/x": b"1", "a-b/x": b"22", "a.txt": b"333", ".dot": b""},
    )
    bundle = bundle_of(folder)
    lines = b"".join(
        f"{rel}\0{len(data)}\0{sha(data)}\n".encode()
        for rel, data in sorted(
            {
                "SKILL.md": b"hello\n",
                "a/x": b"1",
                "a-b/x": b"22",
                "a.txt": b"333",
                ".dot": b"",
            }.items()
        )
    )
    assert bundle.hash == "sha256:" + hashlib.sha256(lines).hexdigest()
    assert dict(bundle.files) == {
        "SKILL.md": sha(b"hello\n"),
        "a/x": sha(b"1"),
        "a-b/x": sha(b"22"),
        "a.txt": sha(b"333"),
        ".dot": sha(b""),
    }
    # Plain hex for per-file values, the prefixed form only for the bundle hash.
    assert all(len(value) == 64 and ":" not in value for value in bundle.files.values())


def test_hash_covers_path_and_bytes(tmp_path: Path) -> None:
    base = bundle_of(write_files(tmp_path / "base", {"SKILL.md": "x", "notes.md": "same bytes"}))

    renamed = bundle_of(write_files(tmp_path / "renamed", {"SKILL.md": "x", "other.md": "same bytes"}))
    assert renamed.hash != base.hash

    edited = bundle_of(write_files(tmp_path / "edited", {"SKILL.md": "x", "notes.md": "same byteS"}))
    assert edited.hash != base.hash

    # Swapping the bytes between two paths changes the hash: path and bytes are bound together.
    first = bundle_of(write_files(tmp_path / "first", {"a.md": "AAA", "b.md": "BBB"}))
    swapped = bundle_of(write_files(tmp_path / "swapped", {"a.md": "BBB", "b.md": "AAA"}))
    assert first.hash != swapped.hash

    # The folder's own name and location are not part of the hash.
    copy = bundle_of(write_files(tmp_path / "elsewhere" / "deep" / "copy", {"SKILL.md": "x", "notes.md": "same bytes"}))
    assert copy == base


def test_hash_covers_dotfiles_and_nested_files_and_empty_files(tmp_path: Path) -> None:
    base = write_files(tmp_path / "base", {"SKILL.md": "x"})
    before = bundle_of(base)
    (base / ".env").write_bytes(b"")
    with_dotfile = bundle_of(base)
    assert with_dotfile.hash != before.hash
    assert ".env" in with_dotfile.files
    (base / "deep" / "er").mkdir(parents=True)
    (base / "deep" / "er" / "f.txt").write_bytes(b"1")
    nested = bundle_of(base)
    assert nested.hash != with_dotfile.hash
    assert "deep/er/f.txt" in nested.files


def test_empty_directories_are_not_hashed(tmp_path: Path) -> None:
    base = write_files(tmp_path / "base", {"SKILL.md": "x"})
    before = bundle_of(base)
    (base / "empty-dir").mkdir()
    assert bundle_of(base) == before


def test_bundle_is_frozen(tmp_path: Path) -> None:
    bundle = bundle_of(write_files(tmp_path / "s", {"SKILL.md": "x"}))
    assert isinstance(bundle, Bundle)
    with pytest.raises(AttributeError):
        bundle.hash = "sha256:00"  # type: ignore[misc]


def test_relative_folder_hashes_like_absolute(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_files(tmp_path / "skill", {"SKILL.md": "x", "r/a.md": "y"})
    absolute = bundle_of(tmp_path / "skill")
    monkeypatch.chdir(tmp_path)
    assert bundle_of(Path("skill")) == absolute


def test_missing_or_non_directory_folder_is_refused(tmp_path: Path) -> None:
    with pytest.raises(SkillError, match="not found"):
        bundle_of(tmp_path / "nope")
    (tmp_path / "file").write_text("x")
    with pytest.raises(SkillError, match="not found"):
        bundle_of(tmp_path / "file")


# ---------------------------------------------------------------------------
# refusals: symlinks, special files, size caps
# ---------------------------------------------------------------------------


def test_symlink_refused(tmp_path: Path) -> None:
    folder = write_files(tmp_path / "skill", {"SKILL.md": "x", "real.txt": "r"})
    symlink(folder / "link.txt", "real.txt")
    with pytest.raises(SkillLockError, match=r"link\.txt") as err:
        bundle_of(folder)
    assert "symlink" in str(err.value)


def test_symlinked_directory_refused_and_names_relative_path(tmp_path: Path) -> None:
    outside = write_files(tmp_path / "outside", {"secret.txt": "s"})
    folder = write_files(tmp_path / "skill", {"SKILL.md": "x"})
    (folder / "scripts").mkdir()
    symlink(folder / "scripts" / "linked-dir", str(outside))
    with pytest.raises(SkillLockError, match=r"scripts/linked-dir") as err:
        bundle_of(folder)
    assert "symlink" in str(err.value)


def test_dangling_symlink_refused(tmp_path: Path) -> None:
    folder = write_files(tmp_path / "skill", {"SKILL.md": "x"})
    symlink(folder / "dangling", "does-not-exist")
    with pytest.raises(SkillLockError, match="dangling"):
        bundle_of(folder)


def test_symlink_inside_hidden_directory_refused(tmp_path: Path) -> None:
    folder = write_files(tmp_path / "skill", {"SKILL.md": "x", ".cache/real": "r"})
    symlink(folder / ".cache" / "alias", "real")
    with pytest.raises(SkillLockError, match=r"\.cache/alias"):
        bundle_of(folder)


def test_skill_folder_that_is_itself_a_symlink_is_allowed(tmp_path: Path) -> None:
    real = write_files(tmp_path / "real-skill", {"SKILL.md": "x"})
    link = tmp_path / "linked-skill"
    symlink(link, str(real))
    assert bundle_of(link) == bundle_of(real)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs os.mkfifo")
def test_special_file_refused_without_opening_it(tmp_path: Path) -> None:
    folder = write_files(tmp_path / "skill", {"SKILL.md": "x"})
    os.mkfifo(folder / "pipe")  # opening this for reading would block forever
    with pytest.raises(SkillLockError, match="pipe"):
        bundle_of(folder)


def test_file_name_that_is_not_utf8_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """APFS cannot hold such a name, so the listing is faked: a surrogate-escaped name from a Linux disk."""
    folder = write_files(tmp_path / "skill", {"SKILL.md": "x"})

    class Listing:
        def __init__(self) -> None:
            self.entries = [type("Entry", (), {"name": os.fsdecode(b"bad-\xff-name"), "path": str(folder / "x")})()]

        def __enter__(self) -> list[object]:
            return self.entries

        def __exit__(self, *_exc: object) -> None:
            return None

    monkeypatch.setattr(bundle_module.os, "scandir", lambda _path: Listing())
    with pytest.raises(SkillLockError, match="UTF-8"):
        bundle_of(folder)


def test_file_over_1mb_refused(tmp_path: Path) -> None:
    folder = write_files(tmp_path / "skill", {"SKILL.md": "x"})
    (folder / "ok.bin").write_bytes(b"\0" * MAX_FILE_BYTES)  # exactly at the cap is fine
    bundle_of(folder)

    (folder / "big.bin").write_bytes(b"\0" * (MAX_FILE_BYTES + 1))
    with pytest.raises(SkillLockError, match=r"big\.bin") as err:
        bundle_of(folder)
    assert "1 MB" in str(err.value)


def test_skill_over_10mb_refused(tmp_path: Path) -> None:
    folder = tmp_path / "skill"
    folder.mkdir()
    for i in range(10):
        (folder / f"part{i:02d}.bin").write_bytes(b"\0" * MB)
    # 10 files of 1 MB each is exactly the 10 MB cap: fine.
    assert len(bundle_of(folder).files) == 10

    (folder / "one-more.bin").write_bytes(b"\0")
    with pytest.raises(SkillLockError, match="10 MB") as err:
        bundle_of(folder)
    # Every file is under the per-file cap, so it is the total cap that fired.
    assert "1 MB per-file" not in str(err.value)


def test_total_cap_refused_from_sizes_before_any_file_is_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = tmp_path / "skill"
    folder.mkdir()
    for i in range(11):
        (folder / f"part{i:02d}.bin").write_bytes(b"\0" * MB)

    def must_not_read(*_args: object, **_kwargs: object) -> bytes:
        raise AssertionError("a file was read before the total cap was checked")

    monkeypatch.setattr(bundle_module, "_read_capped", must_not_read)
    with pytest.raises(SkillLockError, match="10 MB"):
        bundle_of(folder)


def test_cap_refusal_happens_before_reading_the_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = write_files(tmp_path / "skill", {"SKILL.md": "x"})
    sparse = folder / "huge.bin"
    with sparse.open("wb") as fh:
        fh.truncate(2 * 1024 * MB)  # 2 GB sparse file: must be refused from its size alone

    def must_not_read(*_args: object, **_kwargs: object) -> bytes:
        raise AssertionError("a file was read before the per-file cap was checked")

    monkeypatch.setattr(bundle_module, "_read_capped", must_not_read)
    with pytest.raises(SkillLockError, match=r"huge\.bin: \d+ bytes is over the 1 MB per-file cap"):
        bundle_of(folder)


def test_oserror_while_reading_becomes_lock_error(tmp_path: Path) -> None:
    if os.geteuid() == 0:  # pragma: no cover - root ignores file modes
        pytest.skip("root can read anything")
    folder = write_files(tmp_path / "skill", {"SKILL.md": "x", "locked.txt": "l"})
    (folder / "locked.txt").chmod(0)
    try:
        with pytest.raises(SkillLockError, match=r"locked\.txt"):
            bundle_of(folder)
    finally:
        (folder / "locked.txt").chmod(0o644)


def test_unreadable_parent_folder_is_a_skill_error_not_a_permission_error(tmp_path: Path) -> None:
    locked = tmp_path / "locked"
    write_files(locked, {"skill/SKILL.md": "x"})
    locked.chmod(0)
    try:
        try:
            os.stat(locked / "skill")
        except PermissionError:
            pass
        else:  # root, or a filesystem that ignores modes
            pytest.skip("chmod 000 has no effect here")
        with pytest.raises(SkillError, match="cannot read skill folder") as err:
            bundle_of(locked / "skill")
        assert not isinstance(err.value, PermissionError)
        assert str(locked / "skill") in str(err.value)
    finally:
        locked.chmod(0o755)


def test_bundle_errors_are_skill_errors(tmp_path: Path) -> None:
    folder = write_files(tmp_path / "skill", {"SKILL.md": "x"})
    (folder / "big.bin").write_bytes(b"\0" * (MAX_FILE_BYTES + 1))
    with pytest.raises(SkillError):
        bundle_of(folder)


# ---------------------------------------------------------------------------
# verify_file
# ---------------------------------------------------------------------------


def test_verify_file_returns_the_bytes_when_they_match(tmp_path: Path) -> None:
    folder = write_files(tmp_path / "skill", {"SKILL.md": "x", "scripts/run.py": b"print(1)\n"})
    bundle = bundle_of(folder)
    assert verify_file(folder, "scripts/run.py", bundle.files["scripts/run.py"]) == b"print(1)\n"


def test_verify_file_rejects_changed_bytes(tmp_path: Path) -> None:
    folder = write_files(tmp_path / "skill", {"SKILL.md": "x", "scripts/run.py": b"print(1)\n"})
    bundle = bundle_of(folder)
    (folder / "scripts" / "run.py").write_bytes(b"print(2)\n")
    with pytest.raises(SkillLockError, match=r"scripts/run\.py") as err:
        verify_file(folder, "scripts/run.py", bundle.files["scripts/run.py"])
    message = str(err.value)
    assert bundle.files["scripts/run.py"] in message  # expected
    assert sha(b"print(2)\n") in message  # actual
    assert "jamjet skills lock" in message


def test_verify_file_missing_file_is_a_lock_error(tmp_path: Path) -> None:
    folder = write_files(tmp_path / "skill", {"SKILL.md": "x"})
    with pytest.raises(SkillLockError, match="missing"):
        verify_file(folder, "gone.txt", sha(b""))
    with pytest.raises(SkillLockError):
        verify_file(folder, "a/b/c.txt", sha(b""))
    (folder / "adir").mkdir()
    with pytest.raises(SkillLockError, match="regular file"):
        verify_file(folder, "adir", sha(b""))


@pytest.mark.parametrize(
    "rel",
    ["/etc/passwd", "../outside.txt", "scripts/../../outside.txt", "a//b", "./SKILL.md", "", "scripts/", "with\0nul"],
)
def test_verify_file_rejects_unsafe_relative_paths(tmp_path: Path, rel: str) -> None:
    (tmp_path / "outside.txt").write_text("secret")
    folder = write_files(tmp_path / "skill", {"SKILL.md": "x", "scripts/run.py": "p"})
    with pytest.raises(SkillLockError):
        verify_file(folder, rel, sha(b"secret"))


def test_verify_file_refuses_a_symlinked_file_even_with_matching_bytes(tmp_path: Path) -> None:
    (tmp_path / "outside.txt").write_bytes(b"secret")
    folder = write_files(tmp_path / "skill", {"SKILL.md": "x"})
    symlink(folder / "alias.txt", str(tmp_path / "outside.txt"))
    with pytest.raises(SkillLockError, match=r"alias\.txt"):
        verify_file(folder, "alias.txt", sha(b"secret"))


def test_verify_file_refuses_a_symlinked_parent_directory(tmp_path: Path) -> None:
    outside = write_files(tmp_path / "outside", {"f.txt": "secret"})
    folder = write_files(tmp_path / "skill", {"SKILL.md": "x"})
    symlink(folder / "linkdir", str(outside))
    with pytest.raises(SkillLockError, match="linkdir"):
        verify_file(folder, "linkdir/f.txt", sha(b"secret"))


def test_verify_file_refuses_a_file_over_the_cap(tmp_path: Path) -> None:
    folder = write_files(tmp_path / "skill", {"SKILL.md": "x"})
    big = b"\0" * (MAX_FILE_BYTES + 1)
    (folder / "big.bin").write_bytes(big)
    with pytest.raises(SkillLockError, match="1 MB"):
        verify_file(folder, "big.bin", sha(big))


def test_verify_file_spec_error_is_not_used_for_lock_problems(tmp_path: Path) -> None:
    folder = write_files(tmp_path / "skill", {"SKILL.md": "x"})
    with pytest.raises(SkillLockError) as err:
        verify_file(folder, "SKILL.md", sha(b"different"))
    assert not isinstance(err.value, SkillSpecError)
