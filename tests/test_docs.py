"""The README and docs name what exists: files, sections, options and actions."""

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
PAGES = [ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md"))]
STRINGS = json.loads(
    (ROOT / "custom_components/home_heating_optimisation/strings.json").read_text()
)


def anchors(page):
    headings = re.findall(r"^#+ (.+)$", page.read_text(), re.M)
    return {re.sub(r"[^\w\- ]", "", h.lower()).replace(" ", "-") for h in headings}


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_links_lead_somewhere(page):
    for link in re.findall(r"\]\(([^)\s]+)\)", page.read_text()):
        if link.startswith(("http://", "https://")):
            continue
        path, _, anchor = link.partition("#")
        target = page.parent / path if path else page
        assert target.exists(), link
        assert not anchor or anchor in anchors(target), link


def test_readme_names_every_option_and_action():
    readme = (ROOT / "README.md").read_text()
    for title in STRINGS["options"]["step"]["init"]["menu_options"].values():
        assert f"| {title.removesuffix(' (shadow)')} |" in readme, title
    for action in STRINGS["services"]:
        assert f"`{action}`" in readme, action
    mentioned = set(re.findall(r"`home_heating_optimisation\.(\w+)`", readme))
    assert mentioned <= set(STRINGS["services"])
