# Source of these skills

The three folders here are copied unchanged from the public Anthropic skills repository. No file was
edited, added or removed. This note sits outside the skill folders so their bundle hashes stay the
upstream ones; `tests/agentskills/test_interop.py` pins those hashes.

- Repository: https://github.com/anthropics/skills
- Commit: e4bb5d960d87126ff3b3a8af1a104b7db67560ba (2026-11-16)
- Fetched: 2026-11-30, shallow clone of the default branch

| Folder here | Upstream path | License | Bundle hash (jamjet) |
|-------------|---------------|---------|----------------------|
| `pdf/` | `skills/pdf` | Apache-2.0 (`pdf/LICENSE.txt`) | `sha256:ab5df9d0da97358997e10df875652bfd206062dca95e0fb1a1b5902a897d5b23` |
| `internal-comms/` | `skills/internal-comms` | Apache-2.0 (`internal-comms/LICENSE.txt`) | `sha256:0e8e5b541e7bb1458327caabee90bd3f1c3c79f4243f1779784f1ef614fd93f7` |
| `webapp-testing/` | `skills/webapp-testing` | Apache-2.0 (`webapp-testing/LICENSE.txt`) | `sha256:a0adc500bc368f6cc0b966031dfcc73ee2ab9f3da3575de35553dc22bc5b1039` |

Each SKILL.md says `license: Complete terms in LICENSE.txt`. Each LICENSE.txt is the Apache License 2.0
text. The one in `pdf/` leaves the appendix copyright line as the template placeholder; the other two
say "Copyright 2026 Anthropic, PBC.".

Why these three: all are small and Apache-2.0. `pdf` has scripts, and `scripts/check_bounding_boxes.py`
uses only the Python standard library, so the interop test runs it end to end through the tool
`skill__pdf__check_bounding_boxes`. Its other scripts need pip packages (pypdf, pdfplumber, Pillow,
pdf2image) and are not run. `internal-comms` has no scripts, only reference files under `examples/`.
`webapp-testing` has one executable script, `scripts/with_server.py`, and examples that need
Playwright; none of them run in the tests.

The scripts are excluded from ruff (see `pyproject.toml`) so they stay byte-identical to upstream.
