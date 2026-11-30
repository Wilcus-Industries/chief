"""Frontmatter: the shared YAML-head split behind skills, subagents, classifiers."""

import pytest

from chief.frontmatter import FrontmatterError, parse


def test_parse_splits_head_and_body() -> None:
    assert parse("---\nname: x\n---\nbody\n") == ({"name": "x"}, "\nbody\n")


def test_empty_frontmatter_is_an_empty_mapping() -> None:
    assert parse("---\n---\nbody") == ({}, "\nbody")


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("no head", "missing"),
        ("---\nname: x\n", "closing"),
        ("---\n[unclosed\n---\nbody", "valid yaml"),
        ("---\njust a string\n---\nbody", "mapping"),
    ],
)
def test_malformed_frontmatter_raises(text: str, message: str) -> None:
    with pytest.raises(FrontmatterError, match=message):
        parse(text)
