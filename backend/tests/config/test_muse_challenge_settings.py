"""Muse challenge tokens (#3335): one plain URL path segment each."""

import pytest
from pydantic import ValidationError

from config.muse_challenge import parse_challenge_tokens
from config.settings import Settings

TOKENS_ENV = "MUSE_CHALLENGE_TOKENS"
TOKEN = "0123456789abcdef" * 4


def test_default_is_empty(monkeypatch):
    monkeypatch.delenv(TOKENS_ENV, raising=False)
    assert Settings(_env_file=None).muse_challenge_token_list == ()


def test_tokens_are_parsed_in_order(monkeypatch):
    monkeypatch.setenv(TOKENS_ENV, f" {TOKEN} , second-token_2.~,")
    assert Settings(_env_file=None).muse_challenge_token_list == (TOKEN, "second-token_2.~")


@pytest.mark.parametrize(
    "raw",
    [
        "token one",
        "tok\x07en",
        "a/b",
        "a%2Fb",
        "a?b",
        "a#b",
        ".",
        "..",
        "x" * 257,
        "dup,dup",
    ],
)
def test_bad_tokens_refuse_startup(monkeypatch, raw):
    monkeypatch.setenv(TOKENS_ENV, raw)
    with pytest.raises(ValidationError, match="muse_challenge_tokens"):
        Settings(_env_file=None)


def test_the_error_names_the_position_not_the_value():
    with pytest.raises(ValueError) as excinfo:
        parse_challenge_tokens("good-token,bad token value")
    assert "entry 2" in str(excinfo.value)
    assert "bad token value" not in str(excinfo.value)
