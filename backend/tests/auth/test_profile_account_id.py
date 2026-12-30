"""The account id an additional host profile answers (#3402)."""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

import pytest

import auth.profile_account_id as module
from auth.consent_csrf import consent_csrf_token
from auth.profile_account_id import (
    PROFILE_ACCOUNT_ID_LEN,
    answered_account_id,
    profile_account_id,
)
from config.settings import get_settings
from utils.hashing import hmac_sha256_hex

KEY = "test-key"


@pytest.fixture(autouse=True)
def _key(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "audit_hmac_key", KEY)


def test_known_answers(monkeypatch):
    assert profile_account_id("second", "u-1") == "0d8f94ec95c0b8a338d52d23ac02c1ed"
    assert profile_account_id("third", "u-1") == "172c6bcb080ba6e650fb3e0f75e5ff6a"
    assert profile_account_id("second", "u-2") == "5c6345b489cf78b9c63bd60fdb44d0aa"
    monkeypatch.setattr(get_settings(), "audit_hmac_key", "other-key")
    assert profile_account_id("second", "u-1") == "0136bf584847386735c5747d8c21b125"


def test_the_id_is_stable_and_has_one_shape():
    value = profile_account_id("second", "u-1")
    assert value == profile_account_id("second", "u-1")
    assert re.fullmatch(r"[0-9a-f]{32}", value)
    assert len(value) == PROFILE_ACCOUNT_ID_LEN


@pytest.mark.parametrize("account", ["u-1", "0123456789abcdef0123456789abcdef"])
def test_the_id_is_not_the_account_id_and_does_not_contain_it(account):
    assert account not in profile_account_id("second", account)


def test_the_id_has_a_domain_of_its_own():
    value = profile_account_id("second", "u-1")
    assert value != hmac_sha256_hex("second:u-1", KEY)[:PROFILE_ACCOUNT_ID_LEN]
    assert value != hmac_sha256_hex("u-1", KEY)[:PROFILE_ACCOUNT_ID_LEN]
    assert value != consent_csrf_token("second:u-1")[:PROFILE_ACCOUNT_ID_LEN]


@pytest.mark.parametrize("value", ["u-1", None, "", 7])
def test_an_answer_of_the_default_profile_carries_the_value_itself(value: Any):
    assert answered_account_id("default", value) is value


def test_an_answer_of_an_additional_profile_never_echoes_a_stored_value():
    assert answered_account_id("second", "u-1") == profile_account_id("second", "u-1")
    unusable: list[Any] = [None, "", 7, ["u-1"]]
    assert [answered_account_id("second", value) for value in unusable] == [None] * 4


def test_the_module_reads_settings_and_hashes_only():
    tree = ast.parse(Path(module.__file__).read_text())
    imported = {
        name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import | ast.ImportFrom)
        for name in (
            [alias.name for alias in node.names] if isinstance(node, ast.Import) else [node.module]
        )
    }
    assert imported == {
        "__future__",
        "config.host_profiles",
        "config.settings",
        "utils.hashing",
    }
