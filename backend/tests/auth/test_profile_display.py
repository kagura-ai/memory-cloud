"""The name the pages, notices and challenges of a host profile show (#3412, #3427)."""

from __future__ import annotations

from dataclasses import replace

import pytest

from auth.profile_display import challenge_realm, profile_display_name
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


# --- the realm of a challenge (#3427) -------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "realm"),
    [
        ("", "second.example.org"),
        ("Second Notes", "Second Notes"),
        ("Second's Notes", "Second's Notes"),
        ("Zweite Übersicht", "second.example.org"),
        ("第二のノート", "second.example.org"),
        ('The "second" one', "second.example.org"),
        ("Second\\", "second.example.org"),
    ],
)
def test_the_realm_is_a_name_a_header_can_hold(monkeypatch, name: str, realm: str) -> None:
    use_profiles(monkeypatch, replace(SECOND, display_name=name))
    assert challenge_realm("second") == realm


@pytest.mark.parametrize("host_profile", ["default", "listed", "no-such-profile", ""])
def test_no_realm_without_an_enabled_entry(monkeypatch, host_profile: str) -> None:
    use_profiles(monkeypatch, SECOND, replace(LISTED, display_name="Listed"))
    assert challenge_realm(host_profile) is None
