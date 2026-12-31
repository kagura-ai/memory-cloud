"""``BYOK_KEY_KINDS`` (#3393): the kinds of stored keys accepted and used."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from config.constants import BYOK_KEY_KINDS
from config.settings import Settings
from services import byok_resolution
from services.byok_resolution import (
    PROVIDER_KEY_KINDS,
    accepted_key_kinds,
    refuse_unaccepted_key_kind,
    reranker_keys_offered,
    stored_byok_keys_disabled,
)
from services.external_key_protection import is_protection_candidate
from services.llm_service import _PROVIDERS
from services.reranker_service import RERANKER_PROVIDERS
from services.sleep.judge_lane import judge_platform_only
from utils.exceptions import KeyKindNotAcceptedError


def _settings(**overrides: object) -> Settings:
    return Settings(_env_file=None, **overrides)


@pytest.fixture
def deployment(monkeypatch):
    def _apply(**overrides: object) -> Settings:
        settings = _settings(**overrides)
        monkeypatch.setattr("services.byok_resolution.get_settings", lambda: settings)
        monkeypatch.setattr(byok_resolution, "_disabled_logged", set())
        return settings

    return _apply


def test_every_provider_of_the_services_has_a_kind() -> None:
    assert {p for p, kinds in PROVIDER_KEY_KINDS.items() if "llm" in kinds} == set(_PROVIDERS)
    assert {
        p for p, kinds in PROVIDER_KEY_KINDS.items() if "reranker" in kinds
    } == RERANKER_PROVIDERS


@pytest.mark.parametrize("kind", BYOK_KEY_KINDS)
def test_the_default_uses_every_kind(deployment, kind) -> None:
    deployment()
    assert stored_byok_keys_disabled(kind) is False


@pytest.mark.parametrize("kind", BYOK_KEY_KINDS)
def test_reranker_only_uses_no_other_kind(deployment, kind) -> None:
    deployment(byok_key_kinds="reranker")
    assert stored_byok_keys_disabled(kind) is (kind != "reranker")


def test_resolution_off_uses_no_kind(deployment) -> None:
    deployment(enable_byok=False, resolve_stored_byok_keys=False)
    assert all(stored_byok_keys_disabled(kind) for kind in BYOK_KEY_KINDS)


def test_a_skipped_kind_is_logged_once(deployment, monkeypatch) -> None:
    deployment(byok_key_kinds="reranker")
    log = MagicMock()
    monkeypatch.setattr(byok_resolution, "logger", log)
    for _ in range(2):
        stored_byok_keys_disabled("llm")
        stored_byok_keys_disabled("embedding")
    assert [call.kwargs["kind"] for call in log.info.call_args_list] == ["llm", "embedding"]


def test_accepted_kinds() -> None:
    assert accepted_key_kinds(_settings()) == ["llm", "embedding", "reranker"]
    assert accepted_key_kinds(_settings(byok_key_kinds="reranker")) == ["reranker"]
    assert accepted_key_kinds(_settings(enable_byok=False)) == []


@pytest.mark.parametrize(
    ("overrides", "offered"),
    [
        ({}, True),
        ({"byok_key_kinds": "reranker"}, True),
        ({"byok_key_kinds": "llm,embedding"}, False),
        ({"enable_byok": False}, False),
        ({"enable_reranking": False}, False),
    ],
)
def test_reranker_keys_offered(overrides, offered) -> None:
    assert reranker_keys_offered(_settings(**overrides)) is offered


@pytest.mark.parametrize("provider", [*PROVIDER_KEY_KINDS, "something-else"])
def test_the_default_accepts_every_provider(deployment, provider) -> None:
    deployment()
    refuse_unaccepted_key_kind(provider)


@pytest.mark.parametrize("provider", ["openai", "anthropic", "self_hosted", "something-else"])
def test_reranker_only_refuses_the_other_providers(deployment, provider) -> None:
    deployment(byok_key_kinds="reranker")
    for accepted in RERANKER_PROVIDERS:
        refuse_unaccepted_key_kind(accepted)
    with pytest.raises(KeyKindNotAcceptedError) as refused:
        refuse_unaccepted_key_kind(provider)
    assert (refused.value.error_code, refused.value.status_code) == ("BYOK-001", 403)
    assert refused.value.details == {
        "gate": "deployment",
        "provider": provider,
        "accepted_kinds": ["reranker"],
    }


def test_an_openai_key_needs_one_of_its_two_kinds(deployment) -> None:
    deployment(byok_key_kinds="embedding")
    refuse_unaccepted_key_kind("openai")
    with pytest.raises(KeyKindNotAcceptedError):
        refuse_unaccepted_key_kind("anthropic")


def test_an_unused_openai_key_is_not_protected() -> None:
    assert is_protection_candidate("OPENAI_API_KEY", _settings())
    assert not is_protection_candidate("OPENAI_API_KEY", _settings(byok_key_kinds="reranker"))


def test_the_sleep_judge_uses_the_platform_credential(monkeypatch) -> None:
    config = SimpleNamespace(sleep_llm_from_managed_lane=True)
    for kinds, platform_only in (("llm,embedding,reranker", False), ("reranker", True)):
        settings = _settings(byok_key_kinds=kinds)
        monkeypatch.setattr("services.sleep.judge_lane.get_settings", lambda s=settings: s)
        assert judge_platform_only(config) is platform_only  # type: ignore[arg-type]


class _NoLookup:
    """A session that fails the test when a stored key is looked up."""

    async def execute(self, *_args: object, **_kwargs: object) -> object:
        raise AssertionError("external_api_keys was read")


@pytest.mark.asyncio
async def test_the_llm_and_embedding_services_use_the_platform_credential(
    deployment, monkeypatch
) -> None:
    from services.embedding_service import EmbeddingService
    from services.llm_service import LLMService

    deployment(byok_key_kinds="reranker")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-platform")
    workspace_id = str(uuid4())

    llm_key, source = await LLMService(_NoLookup())._resolve_api_key(  # type: ignore[arg-type]
        "u", "openai", None, workspace_id
    )
    assert (llm_key, source) == ("sk-platform", "env")

    embedding = EmbeddingService(_NoLookup(), model="text-embedding-3-small")  # type: ignore[arg-type]
    assert await embedding.has_byok_key(workspace_id) is False
