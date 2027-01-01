"""The name the pages and notices of a host profile show (#3412)."""

from __future__ import annotations

from dataclasses import replace

import pytest

from auth.profile_display import profile_display_name
from tests.auth._host_profiles import LISTED, SECOND, use_profiles


@pytest.mark.parametrize("host_profile", ["default", "listed", "no-such-profile", ""])
def test_no_name_without_an_enabled_entry(monkeypatch, host_profile: str) -> None:
    use_profiles(monkeypatch, SECOND, replace(LISTED, display_name="Listed"))
    assert profile_display_name(host_profile) is None


def test_the_host_of_the_base_url_when_the_entry_names_none(monkeypatch) -> None:
    use_profiles(monkeypatch, SECOND)
    assert profile_display_name("second") == "second.example.org"
    use_profiles(monkeypatch, replace(SECOND, base_url="https://www.second.example.org:8443"))
    assert profile_display_name("second") == "www.second.example.org"


def test_the_name_of_the_entry(monkeypatch) -> None:
    use_profiles(monkeypatch, replace(SECOND, display_name="Second Notes"))
    assert profile_display_name("second") == "Second Notes"
