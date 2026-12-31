"""The text of the audience report with a listed host, written out (#3408)."""

from __future__ import annotations

from cli.oauth_audience_report import build_listed_report, build_report, render
from tests.auth._host_profiles import LISTED, use_profiles
from tests.cli.test_oauth_audience_report import (  # noqa: F401
    OTHER,
    _group,
    _published_resource,
)

TEXT = (
    "Live OAuth token rows per client class and audience class\n"
    "\n"
    "client_class    audience_class      tokens\n"
    "dcr_builtin     none                     3\n"
    "dcr_builtin     other_profile            2\n"
    "legacy_unowned  other                    5\n"
    "total                                   10\n"
    "\n"
    "Rows of audience class other whose audience names a host listed in HOST_PROFILES\n"
    "\n"
    "client_class                        tokens\n"
    "dcr_builtin                              2\n"
    "total                                    2"
)


def test_the_text_with_a_token_whose_audience_names_the_listed_host(monkeypatch) -> None:
    use_profiles(monkeypatch, LISTED)
    groups = [
        _group("c-1", "claude", "https://listed.example.org/aud", 2),
        _group("c-1", "claude", None, 3),
        _group("c-3", "custom", OTHER, 5),
    ]
    listed = build_listed_report(groups, frozenset({"listed.example.org"}))
    assert render(build_report(groups), listed) == TEXT
