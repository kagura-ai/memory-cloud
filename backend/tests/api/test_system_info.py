"""Tests for GET /api/v1/system/info feature flags (#1145).

``/system/info`` is a public endpoint; the web UI reads ``features.plan_page``
to decide whether to show the Plan page + sidebar entry. Verify the flag is
exposed and defaults OFF (OSS / self-hosted posture).
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from api.main import app
from config.settings import Settings

_RERANK_ENV = [
    "ENABLE_BYOK",
    "BYOK_KEY_KINDS",
    "ENABLE_RERANKING",
    "RERANK_BASE_URL",
    "RERANK_MODEL",
    "SELF_HOSTED_BASE_URL",
    "SELF_HOSTED_RERANK_MODEL",
    "DEFAULT_RERANKER_PROVIDER",
    "DEFAULT_USE_RERANK",
    "DEFAULT_RERANKER_MODEL",
    "DEFAULT_CONTENT_CHUNKS_ENABLED",
    "CONTENT_CHUNKS_REQUIRE_PLAN",
    "CHATGPT_APP_URL",
    "CLAUDE_DIRECTORY_URL",
    "CONNECT_HELP_URL",
    "REFERRAL_HELP_URL",
    "KAGURA_PUBLIC_RETURN_URL",
]


@pytest.fixture
def info_with(monkeypatch):
    """GET /system/info under a fresh Settings built from ``overrides`` only
    (env keys that would leak into the fields are removed first)."""
    for key in _RERANK_ENV:
        monkeypatch.delenv(key, raising=False)

    def _get(**overrides):
        settings = Settings(_env_file=None, **overrides)
        monkeypatch.setattr("config.settings.get_settings", lambda: settings)
        resp = TestClient(app).get("/api/v1/system/info")
        assert resp.status_code == 200
        return resp

    return _get


def test_system_info_exposes_plan_page_flag_default_off() -> None:
    client = TestClient(app)
    resp = client.get("/api/v1/system/info")
    assert resp.status_code == 200

    features = resp.json()["features"]
    assert "plan_page" in features, "plan_page flag must be exposed for the web UI"
    assert features["plan_page"] is False, "ENABLE_PLAN_PAGE must default OFF"


def test_system_info_exposes_managed_connectors_flag_default_off() -> None:
    """#1426: the connectors UI reads features.managed_connectors to hide the BYO
    form + drop the per-connector LLM requirement. Default OFF (OSS/self-host)."""
    client = TestClient(app)
    resp = client.get("/api/v1/system/info")
    assert resp.status_code == 200

    features = resp.json()["features"]
    assert "managed_connectors" in features, (
        "managed_connectors flag must be exposed for the web UI"
    )
    assert features["managed_connectors"] is False, "ENABLE_MANAGED_CONNECTORS must default OFF"


def test_system_info_exposes_managed_llm_flag_default_off(monkeypatch) -> None:
    """#1569: the analyses UI reads features.managed_llm to stop demanding a
    workspace OpenAI key. Default OFF (no MANAGED_LLM_PROVIDER); ON when set."""
    client = TestClient(app)
    features = client.get("/api/v1/system/info").json()["features"]
    assert features["managed_llm"] is False, "unset MANAGED_LLM_PROVIDER must read OFF"

    monkeypatch.setenv("MANAGED_LLM_PROVIDER", "openai")
    monkeypatch.setenv("MANAGED_LLM_MODEL", "gpt-5-nano")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-platform")
    monkeypatch.setattr("config.settings._settings", None)
    features = client.get("/api/v1/system/info").json()["features"]
    assert features["managed_llm"] is True


def test_system_info_exposes_cost_display_flag_default_on() -> None:
    """#1571: the web UI renders money (cost page + nav, analysis KPI / column /
    estimate) only when features.cost_display is true. Default ON (OSS)."""
    features = TestClient(app).get("/api/v1/system/info").json()["features"]
    assert "cost_display" in features, "cost_display flag must be exposed for the web UI"
    assert features["cost_display"] is True, "ENABLE_COST_DISPLAY must default ON"


def test_system_info_exposes_beta_invites_flag_default_off(info_with) -> None:
    """#1581: the web UI shows the invite card / menu entry / /join page only when
    features.beta_invites is true. Default OFF — the feature grants account
    creation, so it is an explicit opt-in."""
    assert info_with().json()["features"]["beta_invites"] is False
    assert info_with(enable_beta_invites=True).json()["features"]["beta_invites"] is True


# ---------------------------------------------------------------------------
# #1572: features.reranking + search_defaults
# ---------------------------------------------------------------------------


def test_system_info_reranking_on_and_todays_defaults_when_unset(info_with) -> None:
    """ENABLE_RERANKING defaults ON and the voyage default may have a BYOK key
    per workspace, so the feature reads available; search_defaults is the
    deployment default new contexts get (today's values when unset)."""
    body = info_with().json()
    assert body["features"]["reranking"] is True
    assert body["search_defaults"] == {
        "use_rerank": False,
        "reranker_provider": "voyage",
        "reranker_model": "rerank-3-lite",
        "content_chunks_enabled": False,
    }


def test_system_info_reranking_false_when_disabled_by_deployment(info_with) -> None:
    body = info_with(enable_reranking=False).json()
    assert body["features"]["reranking"] is False


def test_system_info_self_hosted_default_without_endpoint_is_not_available(info_with) -> None:
    """A self_hosted default that is OFF boots fine but has nowhere to rerank —
    the web UI must not present reranking as available, and new contexts get
    the key-based default."""
    body = info_with(default_reranker_provider="self_hosted").json()
    assert body["features"]["reranking"] is False
    assert body["search_defaults"]["reranker_provider"] == "voyage"


def test_system_info_self_hosted_default_with_endpoint_exposes_model_not_url(info_with) -> None:
    resp = info_with(
        rerank_base_url="http://gpu-rig.internal:8002",
        rerank_model="qwen3-reranker-4b",
        default_reranker_provider="self_hosted",
        default_use_rerank=True,
    )
    body = resp.json()
    assert body["features"]["reranking"] is True
    assert body["search_defaults"] == {
        "use_rerank": True,
        "reranker_provider": "self_hosted",
        "reranker_model": "qwen3-reranker-4b",
        "content_chunks_enabled": False,
    }
    # Public endpoint: provider/model names only, never the internal URL.
    assert "gpu-rig.internal" not in resp.text


@pytest.mark.parametrize(
    ("overrides", "platform", "keys", "kinds"),
    [
        ({}, False, True, ["llm", "embedding", "reranker"]),
        ({"rerank_base_url": "http://gpu:8002"}, True, True, ["llm", "embedding", "reranker"]),
        # The backend of the embeddings is not a reranker by itself.
        (
            {"self_hosted_base_url": "http://gpu:8000"},
            False,
            True,
            ["llm", "embedding", "reranker"],
        ),
        (
            {"self_hosted_base_url": "http://gpu:8000", "self_hosted_rerank_model": "rr-local"},
            True,
            True,
            ["llm", "embedding", "reranker"],
        ),
        (
            {
                "self_hosted_base_url": "http://gpu:8000",
                "default_reranker_provider": "self_hosted",
            },
            True,
            True,
            ["llm", "embedding", "reranker"],
        ),
        ({"byok_key_kinds": "reranker"}, False, True, ["reranker"]),
        # The default provider has no endpoint; an owner can still store a key.
        (
            {"byok_key_kinds": "reranker", "default_reranker_provider": "self_hosted"},
            False,
            True,
            ["reranker"],
        ),
        ({"byok_key_kinds": "llm"}, False, False, ["llm"]),
        ({"enable_byok": False}, False, False, []),
        (
            {"enable_reranking": False, "rerank_base_url": "http://gpu:8002"},
            False,
            False,
            ["llm", "embedding", "reranker"],
        ),
    ],
)
def test_system_info_tells_the_two_ways_to_rerank_apart(
    info_with, overrides, platform, keys, kinds
) -> None:
    """#3393: a deployment without its own reranker can offer key-based reranking."""
    features = info_with(embedding_provider="openai", **overrides).json()["features"]
    assert features["platform_reranker"] is platform
    assert features["reranker_keys"] is keys
    assert features["byok_key_kinds"] == kinds


def test_system_info_shows_the_content_chunks_default(info_with) -> None:
    """#2015 D8: what new contexts get from DEFAULT_CONTENT_CHUNKS_ENABLED."""
    body = info_with(default_content_chunks_enabled=True).json()
    assert body["search_defaults"]["content_chunks_enabled"] is True


def test_system_info_exposes_the_content_chunks_plan_gate_default_off(info_with) -> None:
    """#2103: the search settings UI reads whether content chunks are a plan
    feature here. Default OFF: self-hosted deployments keep every plan, no cap."""
    assert info_with().json()["features"]["content_chunks_require_plan"] is False
    gated = info_with(content_chunks_require_plan=True).json()
    assert gated["features"]["content_chunks_require_plan"] is True


def test_system_info_no_longer_names_the_llm_selector(info_with) -> None:
    """#3077: the recall LLM selector is removed, and with it its plan-gate key."""
    assert "llm_selector_require_plan" not in info_with().json()["features"]


def test_system_info_exposes_the_user_fact_mark_plan_gate_default_off(info_with) -> None:
    """#3076: whether the user-fact mark is a plan feature, by name only.
    Default OFF: self-hosted deployments judge every plan."""
    assert info_with().json()["features"]["user_fact_mark_require_plan"] is False
    gated = info_with(user_fact_mark_require_plan=True).json()
    assert gated["features"]["user_fact_mark_require_plan"] is True


def test_system_info_exposes_the_connector_channel_routing_flag_default_off(
    info_with, monkeypatch
) -> None:
    """#1759: the connector settings dialog offers per-channel destinations only
    when the deployment says the worker can honour them. Default OFF."""
    monkeypatch.delenv("CONNECTOR_CHANNEL_ROUTING_ENABLED", raising=False)
    assert info_with().json()["features"]["connector_channel_routing"] is False
    enabled = info_with(connector_channel_routing_enabled=True).json()
    assert enabled["features"]["connector_channel_routing"] is True


def test_system_info_exposes_the_experimental_sleep_jobs_switch_default_off(
    info_with, monkeypatch
) -> None:
    """#3245: the web UI offers a context's experimental Sleep job switches only
    where the deployment runs the jobs. Default OFF."""
    monkeypatch.delenv("SLEEP_EXPERIMENTAL_JOBS_ENABLED", raising=False)
    assert info_with().json()["features"]["sleep_experimental_jobs"] is False
    enabled = info_with(sleep_experimental_jobs_enabled=True).json()
    assert enabled["features"]["sleep_experimental_jobs"] is True


# ---------------------------------------------------------------------------
# #2760: chatgpt_app_url (CHATGPT_APP_URL), the deployment's ChatGPT app listing
# ---------------------------------------------------------------------------

_LISTING = "https://example.com/chatgpt-app"


def test_system_info_chatgpt_app_url_is_null_when_unset(info_with) -> None:
    """Unset (the default, self-hosted): null, and nothing else in the document
    moves — the field is the only addition."""
    body = info_with().json()
    assert body["chatgpt_app_url"] is None
    with_url = info_with(chatgpt_app_url=_LISTING).json()
    with_url.pop("chatgpt_app_url")
    body.pop("chatgpt_app_url")
    assert with_url == body


def test_system_info_returns_the_chatgpt_app_url_as_is(info_with) -> None:
    assert info_with(chatgpt_app_url=_LISTING).json()["chatgpt_app_url"] == _LISTING


def test_system_info_chatgpt_app_url_needs_no_auth(info_with) -> None:
    """The endpoint stays public: no cookie, no key, still 200 with the value."""
    resp = info_with(chatgpt_app_url=_LISTING)
    assert resp.json()["chatgpt_app_url"] == _LISTING


def test_chatgpt_app_url_is_trimmed_and_blank_means_unset(monkeypatch) -> None:
    monkeypatch.delenv("CHATGPT_APP_URL", raising=False)
    assert Settings(_env_file=None, chatgpt_app_url=f"  {_LISTING}\n").chatgpt_app_url == _LISTING
    assert Settings(_env_file=None, chatgpt_app_url="   ").chatgpt_app_url == ""
    assert Settings(_env_file=None).chatgpt_app_url == ""
    assert (
        Settings(_env_file=None, chatgpt_app_url="HTTPS://Example.com/x").chatgpt_app_url
        == "HTTPS://Example.com/x"
    )


@pytest.mark.parametrize(
    "value",
    [
        "http://example.com/chatgpt-app",
        "chatgpt-app",
        "javascript:alert(1)",
        "https://",
        "https:///chatgpt-app",
        "//example.com/chatgpt-app",
        # The browser's URL parser refuses these, so the UI would show no link
        # while startup passed: refuse them at startup instead.
        "https://example.com:70000/chatgpt-app",
        "https://example.com:abc/chatgpt-app",
        "https://exa<mple.com/chatgpt-app",
        "https://exa\x07mple.com/chatgpt-app",
        "https://example.com/chatgpt\x7fapp",
        # Userinfo: a link that reads like one host but opens another.
        "https://chatgpt.example@example.com/chatgpt-app",
        "https://user:pass@example.com/chatgpt-app",
    ],
)
def test_chatgpt_app_url_refuses_anything_but_an_https_url_with_a_host(
    value: str, monkeypatch
) -> None:
    """A value the UI could not safely link to fails startup instead."""
    monkeypatch.delenv("CHATGPT_APP_URL", raising=False)
    with pytest.raises(ValidationError, match="CHATGPT_APP_URL"):
        Settings(_env_file=None, chatgpt_app_url=value)


# ---------------------------------------------------------------------------
# #3256: claude_directory_url (CLAUDE_DIRECTORY_URL) and connect_help_url
# (CONNECT_HELP_URL), the Claude directory listing and the connection help page
# ---------------------------------------------------------------------------

_CLAUDE_LISTING = "https://example.com/claude-directory"
_HELP = "https://example.com/help/connect"
_DIRECTORY_FIELDS = [
    ("claude_directory_url", "CLAUDE_DIRECTORY_URL", _CLAUDE_LISTING),
    ("connect_help_url", "CONNECT_HELP_URL", _HELP),
    # #3310: the referral dialog's "Learn more" page, under the same rules.
    ("referral_help_url", "REFERRAL_HELP_URL", "https://example.com/help/referrals"),
]


@pytest.mark.parametrize(("field", "env", "url"), _DIRECTORY_FIELDS)
def test_system_info_directory_links_are_null_when_unset(info_with, field, env, url) -> None:
    """Unset (the default, self-hosted): null, and nothing else in the document
    moves — the field is the only change."""
    body = info_with().json()
    assert body[field] is None
    with_url = info_with(**{field: url}).json()
    assert with_url[field] == url
    del with_url[field]
    del body[field]
    assert with_url == body


def test_system_info_returns_both_directory_links_as_is(info_with) -> None:
    """The settings are independent of each other and of CHATGPT_APP_URL; the
    endpoint stays public (no cookie, no key)."""
    body = info_with(claude_directory_url=_CLAUDE_LISTING, connect_help_url=_HELP).json()
    assert body["claude_directory_url"] == _CLAUDE_LISTING
    assert body["connect_help_url"] == _HELP
    assert body["chatgpt_app_url"] is None


@pytest.mark.parametrize(("field", "env", "url"), _DIRECTORY_FIELDS)
def test_directory_links_are_trimmed_and_blank_means_unset(field, env, url, monkeypatch) -> None:
    monkeypatch.delenv(env, raising=False)
    assert getattr(Settings(_env_file=None, **{field: f"  {url}\n"}), field) == url
    assert getattr(Settings(_env_file=None, **{field: "   "}), field) == ""
    assert getattr(Settings(_env_file=None), field) == ""


_NOT_HTTPS_WITH_A_HOST = [
    "http://example.com/connect",
    "connect",
    "javascript:alert(1)",
    "https://",
    "https:///connect",
    "//example.com/connect",
    "https://example.com:70000/connect",
    "https://example.com:abc/connect",
    "https://exa<mple.com/connect",
    "https://exa\x07mple.com/connect",
    "https://example.com/con\x7fnect",
    "https://claude.example@example.com/connect",
    "https://user:pass@example.com/connect",
]


@pytest.mark.parametrize("value", _NOT_HTTPS_WITH_A_HOST)
@pytest.mark.parametrize(("field", "env", "url"), _DIRECTORY_FIELDS)
def test_directory_links_refuse_anything_but_an_https_url_with_a_host(
    field, env, url, value: str, monkeypatch
) -> None:
    """The CHATGPT_APP_URL rules: a value the UI could not safely link to fails
    startup, and the message names this setting."""
    monkeypatch.delenv(env, raising=False)
    with pytest.raises(ValidationError, match=env):
        Settings(_env_file=None, **{field: value})


# ---------------------------------------------------------------------------
# #2950: kagura_public_return_url (KAGURA_PUBLIC_RETURN_URL), the address the
# plan page links back to
# ---------------------------------------------------------------------------

_RETURN = "https://app.example.com/return"


def test_system_info_kagura_public_return_url_is_null_when_unset(info_with) -> None:
    """Unset (the default): null, and nothing else in the document moves."""
    body = info_with().json()
    assert body["kagura_public_return_url"] is None
    with_url = info_with(kagura_public_return_url=_RETURN).json()
    with_url.pop("kagura_public_return_url")
    body.pop("kagura_public_return_url")
    assert with_url == body


def test_system_info_returns_the_kagura_public_return_url_as_is(info_with) -> None:
    body = info_with(kagura_public_return_url=_RETURN).json()
    assert body["kagura_public_return_url"] == _RETURN
    # The two operator links are independent settings.
    assert body["chatgpt_app_url"] is None


def test_kagura_public_return_url_is_trimmed_and_blank_means_unset(monkeypatch) -> None:
    monkeypatch.delenv("KAGURA_PUBLIC_RETURN_URL", raising=False)
    assert (
        Settings(_env_file=None, kagura_public_return_url=f"  {_RETURN}\n").kagura_public_return_url
        == _RETURN
    )
    assert Settings(_env_file=None, kagura_public_return_url="   ").kagura_public_return_url == ""
    assert Settings(_env_file=None).kagura_public_return_url == ""


@pytest.mark.parametrize(
    "value",
    [
        "http://app.example.com/return",
        "return",
        "javascript:alert(1)",
        "https://",
        "https:///return",
        "//app.example.com/return",
        "https://app.example.com:70000/return",
        "https://app.example.com:abc/return",
        "https://app.exa<mple.com/return",
        "https://app.exa\x07mple.com/return",
        "https://app.example.com/re\x7fturn",
        "https://app.example@example.com/return",
        "https://user:pass@app.example.com/return",
    ],
)
def test_kagura_public_return_url_refuses_anything_but_an_https_url_with_a_host(
    value: str, monkeypatch
) -> None:
    """The CHATGPT_APP_URL rules: a value the UI could not safely link to fails
    startup, and the message names this setting."""
    monkeypatch.delenv("KAGURA_PUBLIC_RETURN_URL", raising=False)
    with pytest.raises(ValidationError, match="KAGURA_PUBLIC_RETURN_URL"):
        Settings(_env_file=None, kagura_public_return_url=value)


def test_system_info_exposes_the_public_mcp_domains_switch(info_with) -> None:
    """#2809: features.public_mcp_domains is MCP_PUBLIC_DOMAINS_ENABLED, default off."""
    assert info_with().json()["features"]["public_mcp_domains"] is False
    on = info_with(
        mcp_public_domains_enabled=True,
        mcp_public_domains_routing_target="edge.example.net",
    ).json()
    assert on["features"]["public_mcp_domains"] is True
    assert "edge.example.net" not in str(on)


_TURN_ENV = [
    "USER_FACT_MARK_MODE",
    "STORE_TURNS_ENABLED",
    "TURN_RETENTION_SWEEP_ENABLED",
    "VECTOR_BACKEND",
    "KAGURA_VECTOR_BACKEND",
    "CONTENT_CHUNKS_REQUIRE_PLAN",
]


def test_system_info_exposes_whether_the_user_fact_mark_runs(info_with, monkeypatch) -> None:
    """#3147: features.user_fact_mark is ``user_fact_mark.mark_enabled()`` (the
    switch on ``llm`` and the Qdrant store), default off. The plan comparison
    lists the mark only where it runs."""
    for key in _TURN_ENV:
        monkeypatch.delenv(key, raising=False)
    assert info_with().json()["features"]["user_fact_mark"] is False
    assert info_with(user_fact_mark_mode="llm").json()["features"]["user_fact_mark"] is True
    lance = info_with(user_fact_mark_mode="llm", vector_backend="lance").json()
    assert lance["features"]["user_fact_mark"] is False


def test_system_info_exposes_whether_turns_are_stored(info_with, monkeypatch) -> None:
    """#3147: features.store_turns is true only where turns can be stored at
    all: STORE_TURNS_ENABLED, the retention job and the mark (#3091)."""
    for key in _TURN_ENV:
        monkeypatch.delenv(key, raising=False)
    assert info_with().json()["features"]["store_turns"] is False
    on = {"store_turns_enabled": True, "user_fact_mark_mode": "llm"}
    assert info_with(**on).json()["features"]["store_turns"] is True
    no_mark = info_with(store_turns_enabled=True).json()
    assert no_mark["features"]["store_turns"] is False
    no_sweep = info_with(**on, turn_retention_sweep_enabled=False).json()
    assert no_sweep["features"]["store_turns"] is False


def test_system_info_exposes_whether_content_chunks_exist(info_with, monkeypatch) -> None:
    """#3147: features.content_chunks is true only on the Qdrant store; the
    embedded LanceDB store keeps no chunk vectors, so the plan comparison does
    not list the row there (#1654)."""
    for key in _TURN_ENV:
        monkeypatch.delenv(key, raising=False)
    assert info_with().json()["features"]["content_chunks"] is True
    lance = info_with(vector_backend="lance").json()
    assert lance["features"]["content_chunks"] is False
    gated_lance = info_with(vector_backend="lance", content_chunks_require_plan=True).json()
    assert gated_lance["features"]["content_chunks"] is False
