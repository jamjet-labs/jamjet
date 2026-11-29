"""Interop: public Agent Skills, copied unchanged from github.com/anthropics/skills, work in a JamJet agent.

The folders under fixtures/public are byte-for-byte the upstream ones (SOURCE.md names the commit).
`UPSTREAM` pins each folder's bundle hash as computed from that upstream checkout, so a local edit to a
fixture fails here instead of passing as "unchanged".
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from jamjet.agents.agent import Agent
from jamjet.agentskills import parse_skill
from jamjet.agentskills.bundle import bundle_of
from jamjet.cli.main import app

PUBLIC = Path(__file__).parent / "fixtures" / "public"

UPSTREAM = {
    "pdf": "sha256:ab5df9d0da97358997e10df875652bfd206062dca95e0fb1a1b5902a897d5b23",
    "internal-comms": "sha256:0e8e5b541e7bb1458327caabee90bd3f1c3c79f4243f1779784f1ef614fd93f7",
    "webapp-testing": "sha256:a0adc500bc368f6cc0b966031dfcc73ee2ab9f3da3575de35553dc22bc5b1039",
}

POLICY: dict[str, Any] = {"skills": {"pdf": {"scripts": True}, "webapp-testing": {"scripts": True}}}

OVERLAP = {
    "form_fields": [
        {
            "page_number": 1,
            "description": "Last name",
            "label_bounding_box": [30, 125, 95, 142],
            "entry_bounding_box": [90, 125, 260, 142],
        }
    ]
}
CLEAN = {
    "form_fields": [
        {
            "page_number": 1,
            "description": "Last name",
            "label_bounding_box": [30, 125, 95, 142],
            "entry_bounding_box": [100, 125, 280, 142],
        }
    ]
}

runner = CliRunner()


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """A project folder holding copies of the public skills under skills/, with no lock yet."""
    for name in UPSTREAM:
        shutil.copytree(PUBLIC / name, tmp_path / "skills" / name)
    return tmp_path


def folders(project: Path) -> list[Path]:
    return [project / "skills" / name for name in UPSTREAM]


def lock(project: Path) -> Path:
    lock_path = project / "skills.lock"
    result = runner.invoke(app, ["skills", "lock", *map(str, folders(project)), "--lock", str(lock_path)])
    assert result.exit_code == 0, result.output
    return lock_path


def test_fixtures_are_the_upstream_bytes() -> None:
    assert {name: bundle_of(PUBLIC / name).hash for name in UPSTREAM} == UPSTREAM
    assert sorted(p.name for p in PUBLIC.iterdir() if p.is_dir()) == sorted(UPSTREAM)


def test_public_skills_parse_and_lock_unchanged(project: Path) -> None:
    for folder in folders(project):
        skill = parse_skill(folder)
        assert skill.name == folder.name
        assert skill.description

    lock_path = lock(project)
    locked = json.loads(lock_path.read_text())["skills"]
    assert {name: entry["hash"] for name, entry in locked.items()} == UPSTREAM

    verify = runner.invoke(app, ["skills", "verify", "--lock", str(lock_path)])
    assert verify.exit_code == 0, verify.output
    assert "all 3 skills match" in verify.output

    agent = Agent(
        "forms",
        model="scripted/unused.yaml",
        tools=[],
        strategy="react",
        instructions="You help with documents.",
        skills=folders(project),
        skills_lock=lock_path,
        policy=POLICY,
    )
    for name in UPSTREAM:
        assert f"\n- {name}: " in agent.instructions
    assert "skill__pdf__check_bounding_boxes" in agent.tool_names
    assert "skill__webapp-testing__with_server" in agent.tool_names
    assert not any(t.startswith("skill__internal-comms__") for t in agent.tool_names)

    # Locking and building wrote nothing into the skill folders.
    assert {name: bundle_of(project / "skills" / name).hash for name in UPSTREAM} == UPSTREAM


def test_one_public_skill_runs_end_to_end(project: Path) -> None:
    """The pdf skill says `python scripts/check_bounding_boxes.py fields.json`; the model calls the mapped tool."""
    lock_path = lock(project)
    script = project / "forms.yaml"
    check = "skill__pdf__check_bounding_boxes"
    script.write_text(
        yaml.safe_dump(
            {
                "turns": [
                    {"tool_calls": [{"name": "load_skill", "arguments": {"name": "pdf"}}]},
                    {"tool_calls": [{"name": "read_skill_file", "arguments": {"name": "pdf", "path": "FORMS.md"}}]},
                    {
                        "tool_calls": [
                            {"name": check, "arguments": {"args": ["/dev/stdin"], "stdin": json.dumps(OVERLAP)}},
                            {"name": check, "arguments": {"args": ["/dev/stdin"], "stdin": json.dumps(CLEAN)}},
                        ]
                    },
                    {"content": "Moved the entry box right; the boxes are valid now."},
                ]
            }
        )
    )
    agent = Agent(
        "forms",
        model=f"scripted/{script}",
        tools=[],
        strategy="react",
        instructions="You help with documents.",
        skills=folders(project),
        skills_lock=lock_path,
        policy=POLICY,
    )

    result = agent.run_sync("Check my form field boxes.")

    assert result.output == "Moved the entry box right; the boxes are valid now."
    assert [c["tool"] for c in result.tool_calls] == ["load_skill", "read_skill_file", check, check]
    load, read, bad, good = result.tool_calls
    assert load["output"].startswith(f"[skill pdf@{UPSTREAM['pdf']} loaded]\n")
    assert "check_bounding_boxes.py" in read["output"]
    assert bad["output"].startswith("script: scripts/check_bounding_boxes.py\nexit_code: 0\n")
    assert "Read 1 fields" in bad["output"]
    assert "FAILURE: intersection between label and entry bounding boxes for `Last name`" in bad["output"]
    assert "SUCCESS" not in bad["output"]
    assert "SUCCESS: All bounding boxes are valid" in good["output"]
    assert "FAILURE" not in good["output"]
    assert [e["type"] for e in bad["skill_events"]] == ["skill_script"]
    assert bad["active_skills"] == [f"pdf@{UPSTREAM['pdf']}"]
    assert result.skill_outputs == []

    # Running the script left the skill folder as it was (no __pycache__, nothing written).
    assert bundle_of(project / "skills" / "pdf").hash == UPSTREAM["pdf"]
