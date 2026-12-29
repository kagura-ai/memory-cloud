"""Resume with retained feeds: the switch, the request body and the digest (#3357).

Off (the default) the discovery document keeps its bytes for every switch
combination. A preview that names no feed keeps the digest it had before the
feature; the constant below was computed with the previous release's code.
The capability table it checks is the one of docs/ops/sync-contract-rollout.md.
"""

from __future__ import annotations

import itertools
import json
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError
from starlette.requests import Request

from api.routes.sync_feeds import body_names_key
from api.routes.sync_management import ResumeCommand, ResumePreviewCommand
from config.settings import Settings
from services.sync_contract import (
    REQUIRED_SYNC_CAPABILITIES,
    RETAINED_RESUME_CAPABILITY,
    SCHEMA_V2_CAPABILITY,
    USAGE_STATS_CAPABILITY,
    require_sync_contract,
    retained_resume_served,
    sync_configuration,
)
from services.sync_resume import source_hash
from tests.api.test_sync_wire_golden import CONTRACT_V1, FLAGS, compact, discovery

SOURCE_HASH_BEFORE = "93fd5eed0390d384f9a5222b201debf3f790c48f116a2db319b37542f4f52a9c"
PREVIEW = (
    "/api/v1/workspaces/{workspace_id}/sync-installations/{installation_id}"
    "/management/resume/preview"
)


def settings(**changes) -> Settings:
    return Settings.model_construct(
        **(
            dict.fromkeys(FLAGS, True)
            | {"sync_resume_retained_feeds_enabled": True, "sync_schema_v2_enabled": False}
            | changes
        )
    )


# ----------------------------------------------------------------------------
# Discovery
# ----------------------------------------------------------------------------


def test_the_switch_is_off_unless_the_operator_sets_it(monkeypatch):
    monkeypatch.delenv("SYNC_RESUME_RETAINED_FEEDS_ENABLED", raising=False)
    assert Settings(_env_file=None).sync_resume_retained_feeds_enabled is False
    assert RETAINED_RESUME_CAPABILITY == "sync.resume.retained.v1"
    assert RETAINED_RESUME_CAPABILITY not in REQUIRED_SYNC_CAPABILITIES


def test_switch_off_leaves_every_switch_combination_unchanged(monkeypatch):
    for values in itertools.product((False, True), repeat=len(FLAGS)):
        flags = dict(zip(FLAGS, values, strict=True))
        off = sync_configuration(
            Settings.model_construct(**flags, sync_resume_retained_feeds_enabled=False)
        )
        assert RETAINED_RESUME_CAPABILITY not in off.capabilities
    body = discovery(
        monkeypatch, **dict.fromkeys(FLAGS, True), sync_resume_retained_feeds_enabled=False
    )
    assert body == compact(CONTRACT_V1["configuration"])


def test_switch_on_appends_the_capability_to_the_same_document(monkeypatch):
    body = json.loads(
        discovery(
            monkeypatch, **dict.fromkeys(FLAGS, True), sync_resume_retained_feeds_enabled=True
        )
    )
    capabilities = body["capabilities"]
    assert capabilities[-2:] == [USAGE_STATS_CAPABILITY, RETAINED_RESUME_CAPABILITY]
    before = CONTRACT_V1["configuration"]
    assert body == {**before, "capabilities": [*before["capabilities"], RETAINED_RESUME_CAPABILITY]}
    assert require_sync_contract(body)


def test_the_schema_capability_stays_the_last_element():
    advertised = sync_configuration(settings(sync_schema_v2_enabled=True)).capabilities
    assert advertised[-2:] == [RETAINED_RESUME_CAPABILITY, SCHEMA_V2_CAPABILITY]


@pytest.mark.parametrize("flag", FLAGS)
def test_the_capability_is_advertised_exactly_with_managed_synchronization(flag):
    subject = settings(**{flag: False})
    advertised = sync_configuration(subject).capabilities
    assert (RETAINED_RESUME_CAPABILITY in advertised) is ("sync.managed.v1" in advertised)
    assert retained_resume_served(subject) is (RETAINED_RESUME_CAPABILITY in advertised)


def test_the_capability_is_listed_in_the_rollout_doc():
    from tests.api.test_sync_contract import _rollout_capabilities

    assert RETAINED_RESUME_CAPABILITY in _rollout_capabilities()


# ----------------------------------------------------------------------------
# The request body
# ----------------------------------------------------------------------------


def test_the_preview_body_is_optional_and_strict():
    parse = ResumePreviewCommand.model_validate_json
    assert parse("{}").retained_feed_ids is None
    ids = [str(uuid4()) for _ in range(20)]
    assert parse(json.dumps({"retained_feed_ids": ids})).retained_feed_ids == [
        UUID(value) for value in ids
    ]


FEED = "0f3c8a52-6d1b-4f7e-9a40-2b8d5c7e1a90"


@pytest.mark.parametrize(
    "body",
    [
        "null",
        "[]",
        json.dumps({"retained_feed_ids": None}),
        json.dumps({"retained_feed_ids": []}),
        json.dumps({"retained_feed_ids": FEED}),
        json.dumps({"retained_feed_ids": ["not-a-uuid"]}),
        json.dumps({"retained_feed_ids": [1]}),
        json.dumps({"retained_feed_ids": [None]}),
        json.dumps({"retained_feed_ids": [FEED, FEED]}),
        # The same feed in two spellings is one id.
        json.dumps({"retained_feed_ids": [FEED, FEED.upper()]}),
        json.dumps({"retained_feed_ids": [str(uuid4()) for _ in range(21)]}),
        json.dumps({"retained_feeds": [FEED]}),
        json.dumps({"retained_feed_ids": [FEED], "operation_id": FEED}),
    ],
)
def test_a_malformed_preview_body_is_refused(body):
    with pytest.raises(ValidationError):
        ResumePreviewCommand.model_validate_json(body)


async def test_an_ignored_body_is_read_only_up_to_the_limit():
    """While the capability is not served, no body can make the server buffer it."""
    chunk, sent = b"x" * 4096, 0

    async def endless():
        nonlocal sent
        sent += 1
        return {"type": "http.request", "body": chunk, "more_body": True}

    request = Request({"type": "http", "headers": []}, endless)
    assert await body_names_key(request, "retained_feed_ids") is False
    assert sent == 3


def test_the_confirmation_takes_no_retained_list():
    body = {"operation_id": FEED, "preview_id": FEED, "diff_hash": "a" * 64}
    assert ResumeCommand.model_validate_json(json.dumps(body))
    with pytest.raises(ValidationError):
        ResumeCommand.model_validate_json(json.dumps({**body, "retained_feed_ids": [FEED]}))


def test_the_optional_body_is_documented():
    from api.main import app

    body = app.openapi()["paths"][PREVIEW]["post"]["requestBody"]
    assert body["required"] is False
    schema = body["content"]["application/json"]["schema"]
    assert schema["additionalProperties"] is False
    assert schema.get("required", []) == []
    field = schema["properties"]["retained_feed_ids"]
    assert (field["type"], field["minItems"], field["maxItems"]) == ("array", 1, 20)
    assert field["items"] == {"format": "uuid", "type": "string"}
    assert "default" not in field


# ----------------------------------------------------------------------------
# The digest
# ----------------------------------------------------------------------------


def rows():
    return [
        (
            SimpleNamespace(id=UUID(int=i), revision=i),
            SimpleNamespace(
                id=UUID(int=10 + i),
                manifest={"config_hash": "1" * 64, "records": i},
                epoch=3,
                generations=[1, 2, i],
            ),
        )
        for i in (1, 2)
    ]


def test_the_source_hash_without_a_retained_feed_is_the_previous_one():
    assert source_hash(rows()) == SOURCE_HASH_BEFORE
    assert source_hash(rows(), ()) == SOURCE_HASH_BEFORE


def test_the_source_hash_covers_every_retained_feed():
    entry = {"feed": FEED, "revision": 1, "records": [["one", 1, 1, FEED]]}
    other = {**entry, "records": [["one", 1, 1, None]]}
    assert (
        len({SOURCE_HASH_BEFORE, source_hash(rows(), [entry]), source_hash(rows(), [other])}) == 3
    )
