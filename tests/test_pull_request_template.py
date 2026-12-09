"""The pull request template keeps the description sections every pull request uses."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / ".github" / "pull_request_template.md"
SECTIONS = ["Summary", "Changes", "Compatibility", "Testing", "Review notes"]


def test_the_template_has_the_description_sections_in_order():
    text = TEMPLATE.read_text(encoding="utf-8")
    assert re.findall(r"^## (.+)$", text, flags=re.MULTILINE) == SECTIONS


def test_the_template_guidance_does_not_render():
    # Guidance lives in comments, so an unfilled section shows as empty rather than as instructions.
    text = re.sub(r"<!--.*?-->", "", TEMPLATE.read_text(encoding="utf-8"), flags=re.DOTALL)
    assert [line for line in text.splitlines() if line.strip()] == [f"## {name}" for name in SECTIONS]


def test_contributing_points_to_the_template():
    assert "(.github/pull_request_template.md)" in (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
