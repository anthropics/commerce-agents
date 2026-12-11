# Copyright 2026 Anthropic PBC
# SPDX-License-Identifier: Apache-2.0

import pytest

from commerce_common.skills import SkillLoadError, SkillRegistry, load_skill_dir, parse_skill_md

SKILL_MD = """---
name: search-discovery
description: Finding and choosing products across multi-constraint requests.
---

# Search & discovery

Ground every pick in search results.
"""


def test_parse_skill_md_extracts_frontmatter_and_body():
    skill = parse_skill_md(SKILL_MD)
    assert skill.name == "search-discovery"
    assert skill.description.startswith("Finding and choosing")
    assert skill.body.startswith("# Search & discovery")


def test_parse_skill_md_requires_frontmatter():
    with pytest.raises(SkillLoadError):
        parse_skill_md("# no frontmatter here")
    with pytest.raises(SkillLoadError):
        parse_skill_md("---\nname: only-name\n---\nbody")
    with pytest.raises(SkillLoadError):
        parse_skill_md("---\nname: exchanges\ndescription: left open\nbody\n")
    with pytest.raises(SkillLoadError):
        parse_skill_md("---\njust words\n---\nbody")
    with pytest.raises(SkillLoadError):
        parse_skill_md("---\nname: {unbalanced\n---\nbody")


def test_only_a_line_of_three_dashes_closes_the_frontmatter():
    skill = parse_skill_md(
        '---\nname: exchanges\ndescription: "Returns -- and --- exchanges"\n---\n'
        "# Exchanges\n\nSizing\n---\nMeasure before reordering.\n"
    )
    assert skill.description == "Returns -- and --- exchanges"
    assert skill.body == "# Exchanges\n\nSizing\n---\nMeasure before reordering."
    crlf = parse_skill_md(
        '---\r\nname: exchanges\r\ndescription: "One -- or two"\r\n---\r\nBody\r\n'
    )
    assert (crlf.name, crlf.description, crlf.body) == ("exchanges", "One -- or two", "Body")


def test_load_skill_dir_serves_the_body_through_the_registry(tmp_path):
    skill_dir = tmp_path / "gift-finding"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        "---\nname: gift-finding\ndescription: Finding gifts for a recipient.\n---\nBody here."
    )
    registry = SkillRegistry([load_skill_dir(skill_dir)])
    assert registry.get_instructions("gift-finding") == "Body here."


def test_registry_index_is_sorted_and_stable(skills):
    index_a = skills.index_block()
    index_b = skills.index_block()
    assert index_a == index_b
    assert index_a.index("planning-goals") < index_a.index("search-discovery")
    assert skills.get_instructions("nope") is None
