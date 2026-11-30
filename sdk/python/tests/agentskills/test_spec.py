"""Tests for jamjet.agentskills.spec: parsing a SKILL.md folder per the Agent Skills spec."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from jamjet.agentskills import SkillCapError, SkillError, SkillLockError, SkillSpecError
from jamjet.agentskills.spec import AgentSkill, parse_skill

FULL_FRONTMATTER = """\
name: invoice-pdf
description: Fill and render invoice PDFs from a template.
license: Apache-2.0
compatibility: Needs python3 and network access to the template host.
metadata:
  author: example-org
  version: "1.0"
allowed-tools: Read Write script_run
"""


def make_skill(
    root: Path,
    name: str,
    frontmatter: str,
    body: str = "# Body\n\nDo the thing.\n",
    scripts: tuple[str, ...] = (),
    newline: str = "\n",
    bom: bool = False,
) -> Path:
    """Write a skill folder `root/name` and return it."""
    folder = root / name
    folder.mkdir(parents=True)
    text = f"---\n{frontmatter}---\n{body}"
    if newline != "\n":
        text = text.replace("\n", newline)
    data = text.encode("utf-8")
    if bom:
        data = b"\xef\xbb\xbf" + data
    (folder / "SKILL.md").write_bytes(data)
    for rel in scripts:
        target = folder / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("print('hi')\n")
    return folder


def test_error_classes_share_a_base() -> None:
    assert issubclass(SkillError, ValueError)
    for cls in (SkillSpecError, SkillLockError, SkillCapError):
        assert issubclass(cls, SkillError)


def test_parses_required_and_optional_fields(tmp_path: Path) -> None:
    folder = make_skill(tmp_path, "invoice-pdf", FULL_FRONTMATTER)

    skill = parse_skill(folder)

    assert isinstance(skill, AgentSkill)
    assert skill.name == "invoice-pdf"
    assert skill.description == "Fill and render invoice PDFs from a template."
    assert skill.folder == folder
    assert skill.body == "# Body\n\nDo the thing.\n"
    assert skill.license == "Apache-2.0"
    assert skill.compatibility == "Needs python3 and network access to the template host."
    assert dict(skill.metadata) == {"author": "example-org", "version": "1.0"}
    assert skill.allowed_tools == ("Read", "Write", "script_run")
    assert dict(skill.extra) == {}
    assert skill.scripts == ()


def test_required_fields_only(tmp_path: Path) -> None:
    folder = make_skill(tmp_path, "min", "name: min\ndescription: Minimal.\n")

    skill = parse_skill(folder)

    assert (skill.license, skill.compatibility) == (None, None)
    assert dict(skill.metadata) == {}
    assert skill.allowed_tools == ()
    assert skill.scripts == ()


def test_name_must_match_folder(tmp_path: Path) -> None:
    folder = make_skill(tmp_path, "other-name", "name: invoice-pdf\ndescription: Mismatch.\n")

    with pytest.raises(SkillSpecError, match="folder"):
        parse_skill(folder)


@pytest.mark.parametrize("name", ["Bad", "-a", "a-", "a--b", "a" * 65])
def test_name_rules(tmp_path: Path, name: str) -> None:
    # The folder carries the same name, so only the name rules can reject it.
    folder = make_skill(tmp_path, name, f"name: {name}\ndescription: Bad name.\n")

    with pytest.raises(SkillSpecError, match="name"):
        parse_skill(folder)


@pytest.mark.parametrize("name", ["a", "a1", "0a", "a-b", "a-b-c", "a" * 64])
def test_valid_names_accepted(tmp_path: Path, name: str) -> None:
    folder = make_skill(tmp_path, name, f"name: {name}\ndescription: Fine.\n")

    assert parse_skill(folder).name == name


def test_missing_name_raises(tmp_path: Path) -> None:
    folder = make_skill(tmp_path, "nameless", "description: No name here.\n")

    with pytest.raises(SkillSpecError, match="name"):
        parse_skill(folder)


def test_missing_description_raises(tmp_path: Path) -> None:
    folder = make_skill(tmp_path, "no-desc", "name: no-desc\n")

    with pytest.raises(SkillSpecError, match="description"):
        parse_skill(folder)


@pytest.mark.parametrize("description", ['""', "'   '", "x" * 1025])
def test_description_must_be_1_to_1024_chars(tmp_path: Path, description: str) -> None:
    folder = make_skill(tmp_path, "desc", f"name: desc\ndescription: {description}\n")

    with pytest.raises(SkillSpecError, match="description"):
        parse_skill(folder)


def test_description_at_limit_is_accepted(tmp_path: Path) -> None:
    folder = make_skill(tmp_path, "desc", f"name: desc\ndescription: {'x' * 1024}\n")

    assert len(parse_skill(folder).description) == 1024


def test_folded_description_loses_trailing_newline(tmp_path: Path) -> None:
    fm = "name: folded\ndescription: >\n  First line\n  second line.\n"
    folder = make_skill(tmp_path, "folded", fm)

    assert parse_skill(folder).description == "First line second line."


def test_compatibility_over_500_chars_raises(tmp_path: Path) -> None:
    folder = make_skill(tmp_path, "compat", f"name: compat\ndescription: d\ncompatibility: {'x' * 501}\n")

    with pytest.raises(SkillSpecError, match="compatibility"):
        parse_skill(folder)


def test_unknown_keys_kept_in_extra(tmp_path: Path) -> None:
    fm = "name: extras\ndescription: Has extras.\nversion: 3\ntags:\n  - a\n  - b\nuser-invocable: true\n"
    folder = make_skill(tmp_path, "extras", fm)

    skill = parse_skill(folder)

    assert dict(skill.extra) == {"version": 3, "tags": ["a", "b"], "user-invocable": True}


def test_allowed_tools_space_separated(tmp_path: Path) -> None:
    fm = 'name: tools\ndescription: Tools.\nallowed-tools: "Read   Grep\\tscript_run"\n'
    folder = make_skill(tmp_path, "tools", fm)

    assert parse_skill(folder).allowed_tools == ("Read", "Grep", "script_run")


def test_allowed_tools_accepts_a_yaml_list(tmp_path: Path) -> None:
    fm = "name: tools\ndescription: Tools.\nallowed-tools:\n  - Read\n  - Grep\n"
    folder = make_skill(tmp_path, "tools", fm)

    assert parse_skill(folder).allowed_tools == ("Read", "Grep")


def test_metadata_scalars_coerced_to_strings(tmp_path: Path) -> None:
    fm = "name: meta\ndescription: Meta.\nmetadata:\n  version: 1.5\n  count: 3\n  beta: true\n  author: me\n"
    folder = make_skill(tmp_path, "meta", fm)

    assert dict(parse_skill(folder).metadata) == {"version": "1.5", "count": "3", "beta": "true", "author": "me"}


@pytest.mark.parametrize(
    "extra_fm",
    [
        "metadata: just-a-string\n",
        "metadata:\n  nested:\n    a: b\n",
        "license: [a, b]\n",
        "compatibility: 12\n",
        "allowed-tools: [[a]]\n",
        "allowed-tools: 5\n",
    ],
)
def test_wrongly_typed_known_fields_raise(tmp_path: Path, extra_fm: str) -> None:
    folder = make_skill(tmp_path, "typed", f"name: typed\ndescription: d\n{extra_fm}")

    with pytest.raises(SkillSpecError):
        parse_skill(folder)


@pytest.mark.parametrize("fm", ["name: 123\ndescription: d\n", "name: typed\ndescription: 7\n"])
def test_non_string_required_fields_raise(tmp_path: Path, fm: str) -> None:
    folder = make_skill(tmp_path, "typed", fm)

    with pytest.raises(SkillSpecError, match="string"):
        parse_skill(folder)


@pytest.mark.parametrize("variant", ["lf", "crlf", "bom-lf", "bom-crlf"])
def test_bom_and_crlf_parse_like_lf(tmp_path: Path, variant: str) -> None:
    reference = parse_skill(make_skill(tmp_path / "ref", "invoice-pdf", FULL_FRONTMATTER))

    newline = "\r\n" if "crlf" in variant else "\n"
    folder = make_skill(
        tmp_path / variant, "invoice-pdf", FULL_FRONTMATTER, newline=newline, bom=variant.startswith("bom")
    )
    skill = parse_skill(folder)

    for field in ("name", "description", "body", "license", "compatibility", "allowed_tools", "extra", "scripts"):
        assert getattr(skill, field) == getattr(reference, field), field
    assert dict(skill.metadata) == dict(reference.metadata)


def test_scripts_listed_sorted(tmp_path: Path) -> None:
    folder = make_skill(
        tmp_path,
        "scripted",
        "name: scripted\ndescription: Has scripts.\n",
        scripts=("scripts/render.py", "scripts/b/deep.sh", "scripts/a.sh", "references/not-a-script.md"),
    )

    skill = parse_skill(folder)

    assert skill.scripts == ("scripts/a.sh", "scripts/b/deep.sh", "scripts/render.py")


def test_scripts_folder_absent_or_a_file_gives_no_scripts(tmp_path: Path) -> None:
    folder = make_skill(tmp_path, "plain", "name: plain\ndescription: d\n")
    assert parse_skill(folder).scripts == ()

    (folder / "scripts").write_text("not a folder")
    assert parse_skill(folder).scripts == ()


def test_relative_and_dot_folders_resolve_the_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = make_skill(tmp_path, "rel-skill", "name: rel-skill\ndescription: d\n")
    monkeypatch.chdir(folder)

    skill = parse_skill(Path("."))

    assert skill.name == "rel-skill"
    assert skill.folder.is_absolute()
    assert skill.folder.name == "rel-skill"


def test_missing_folder_or_skill_md_raises(tmp_path: Path) -> None:
    with pytest.raises(SkillSpecError, match="not found"):
        parse_skill(tmp_path / "nope")

    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(SkillSpecError, match="SKILL.md"):
        parse_skill(empty)


def test_skill_md_must_be_named_exactly(tmp_path: Path) -> None:
    # On a case-insensitive disk `SKILL.md` opens `skill.md`; the folder lists the name it was written with.
    folder = tmp_path / "invoice-pdf"
    folder.mkdir()
    (folder / "skill.md").write_text("---\nname: invoice-pdf\ndescription: Fill invoices.\n---\n# Body\n")
    assert "skill.md" in os.listdir(folder)

    with pytest.raises(SkillSpecError, match="named exactly SKILL.md"):
        parse_skill(folder)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "no frontmatter at all\n",
        "---\nname: bad\ndescription: never closed\n",
        "---\nname: [unclosed\n---\nbody\n",
        "---\n- just\n- a list\n---\nbody\n",
        "---\n---\nbody\n",
    ],
)
def test_malformed_frontmatter_raises(tmp_path: Path, text: str) -> None:
    folder = tmp_path / "bad"
    folder.mkdir()
    (folder / "SKILL.md").write_text(text)

    with pytest.raises(SkillSpecError):
        parse_skill(folder)


def test_invalid_utf8_raises(tmp_path: Path) -> None:
    folder = tmp_path / "latin"
    folder.mkdir()
    (folder / "SKILL.md").write_bytes(b"---\nname: latin\ndescription: caf\xe9\n---\n")

    with pytest.raises(SkillSpecError, match="UTF-8"):
        parse_skill(folder)


def test_body_may_contain_horizontal_rules(tmp_path: Path) -> None:
    body = "intro\n\n---\n\nafter the rule\n"
    folder = make_skill(tmp_path, "rules", "name: rules\ndescription: d\n", body=body)

    assert parse_skill(folder).body == body


def test_blank_lines_before_body_are_dropped(tmp_path: Path) -> None:
    folder = make_skill(tmp_path, "gap", "name: gap\ndescription: d\n", body="\n\n# Title\n")

    assert parse_skill(folder).body == "# Title\n"


def test_agent_skill_is_frozen(tmp_path: Path) -> None:
    skill = parse_skill(make_skill(tmp_path, "frozen", "name: frozen\ndescription: d\n"))

    with pytest.raises(AttributeError):
        skill.name = "other"  # type: ignore[misc]
