"""``python -m src.cli.oauth_audience_report``: stored tokens per audience class (#3361).

Read-only: live ``oauth_tokens`` rows summed per client class and audience
class. The output is counts, never anything that identifies a row, a client
or a user.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from auth.mcp_resource import (
    PROFILE_AUDIENCE_CLASSES,
    mcp_resource_identifier,
    surface_resource_identifier,
)
from auth.oauth_usage_observation import AUDIENCE_CLASSES, CLIENT_CLASSES, ClientFacts
from cli import oauth_audience_report as report_cli
from cli.oauth_audience_report import TokenGroup
from models.auth import OAuth2Client, OAuth2Token
from tests.auth._host_profiles import LISTED, SECOND, use_profiles
from utils.datetime import utcnow

OTHER = "https://other.example/api"


@pytest.fixture(autouse=True)
def _published_resource(monkeypatch):
    monkeypatch.setenv("FRONTEND_URL", "https://memory.example.com")
    monkeypatch.delenv("MCP_BASE_PATH", raising=False)


def _group(client_id: str, provider: str | None, resource: str | None, tokens: int) -> TokenGroup:
    facts = ClientFacts(client_id, provider, None, "none")
    return TokenGroup(client_id=client_id, client=facts, resource=resource, tokens=tokens)


# ---------------------------------------------------------------------------
# Report and text
# ---------------------------------------------------------------------------


def test_groups_are_summed_per_client_and_audience_class():
    mcp = mcp_resource_identifier()
    counts = report_cli.build_report(
        [
            _group("c-1", "claude", mcp, 2),
            # Another client of the class, another form of the same resource.
            _group("c-2", "chatgpt", f"{mcp}/w/3f1c", 3),
            _group("c-2", "chatgpt", None, 1),
            _group("c-2", "chatgpt", "", 1),
            _group("c-3", "custom", surface_resource_identifier(), 4),
            _group("c-3", "custom", OTHER, 5),
            TokenGroup(client_id="c-4", client=None, resource=None, tokens=6),
        ]
    )
    assert counts == {
        ("dcr_builtin", "mcp"): 5,
        ("dcr_builtin", "none"): 2,
        ("legacy_unowned", "surface"): 4,
        ("legacy_unowned", "other"): 5,
        ("unknown", "none"): 6,
    }


def test_render_prints_one_line_per_pair_in_class_order_and_a_total():
    text = report_cli.render(
        Counter({("unknown", "none"): 6, ("dcr_builtin", "mcp"): 5, ("dcr_builtin", "none"): 2})
    )
    lines = [line.split() for line in text.splitlines()]
    assert lines[-5:] == [
        ["client_class", "audience_class", "tokens"],
        ["dcr_builtin", "none", "2"],
        ["dcr_builtin", "mcp", "5"],
        ["unknown", "none", "6"],
        ["total", "13"],
    ]


def test_render_without_tokens():
    assert report_cli.render(Counter()).splitlines()[-1].split() == ["total", "0"]


def test_the_text_without_a_listed_host():
    """The whole text, written out: no listed host, no other line."""
    text = report_cli.render(Counter({("dcr_builtin", "none"): 2, ("unknown", "other"): 6}))
    assert text == (
        "Live OAuth token rows per client class and audience class\n"
        "\n"
        "client_class    audience_class      tokens\n"
        "dcr_builtin     none                     2\n"
        "unknown         other                    6\n"
        "total                                    8"
    )


# ---------------------------------------------------------------------------
# Audiences that name a listed host (#3379)
# ---------------------------------------------------------------------------

LISTED_TITLE = "Rows of audience class other whose audience names a host listed in HOST_PROFILES"
_HOSTS = frozenset({"listed.example.org"})


def test_rows_naming_a_listed_host_are_counted_per_client_class():
    listed = report_cli.build_listed_report(
        [
            _group("c-1", "claude", "https://listed.example.org/aud", 2),
            _group("c-2", "chatgpt", "https://LISTED.example.org.:8443/x", 3),
            _group("c-3", "custom", "http://listed.example.org", 4),
            # A name under the listed host, another host, no audience, this deployment.
            _group("c-3", "custom", "https://x.listed.example.org/", 10),
            _group("c-3", "custom", OTHER, 20),
            _group("c-3", "custom", None, 30),
            _group("c-1", "claude", mcp_resource_identifier(), 40),
        ],
        _HOSTS,
    )
    assert listed == {"dcr_builtin": 5, "legacy_unowned": 4}


def test_only_rows_of_class_other_are_counted():
    """The host of the public base URL, which no setting can list."""
    listed = report_cli.build_listed_report(
        [
            _group("c-1", "claude", mcp_resource_identifier(), 1),
            _group("c-1", "claude", surface_resource_identifier(), 2),
            _group("c-1", "claude", "https://memory.example.com/api/v1", 4),
        ],
        frozenset({"memory.example.com"}),
    )
    assert listed == {"dcr_builtin": 4}


def test_no_listed_host_counts_nothing():
    groups = [
        _group("c-1", "claude", "https://listed.example.org/aud", 2),
        _group("c-1", "claude", None, 3),
        _group("c-1", "claude", "not a url", 4),
    ]
    assert report_cli.build_listed_report(groups, frozenset()) == {}


def test_the_text_with_a_listed_host():
    counts = Counter({("dcr_builtin", "none"): 2, ("unknown", "other"): 6})
    before = report_cli.render(counts)
    text = report_cli.render(counts, Counter({"user_created": 2, "dcr_builtin": 1}))
    assert text.startswith(f"{before}\n")
    lines = text[len(before) + 1 :].split("\n")
    assert lines[:3] == ["", LISTED_TITLE, ""]
    assert [line.split() for line in lines[3:]] == [
        ["client_class", "tokens"],
        ["dcr_builtin", "1"],
        ["user_created", "2"],
        ["total", "3"],
    ]
    # The counts end in one column, as in the first block.
    assert {len(line) for line in lines[3:]} == {len(before.split("\n")[-1])}


def test_the_text_with_a_listed_host_and_no_such_row():
    text = report_cli.render(Counter({("dcr_builtin", "none"): 2}), Counter())
    assert LISTED_TITLE in text.split("\n")
    assert [line.split() for line in text.split("\n")[-2:]] == [
        ["client_class", "tokens"],
        ["total", "0"],
    ]


def test_listed_hosts_are_every_profiles_hosts(monkeypatch):
    settings = SimpleNamespace(host_profile_list=(SECOND, LISTED))
    monkeypatch.setattr("config.settings.get_settings", lambda: settings)
    assert not LISTED.enabled
    assert report_cli._listed_hosts() == {
        "second.example.org",
        "www.second.example.org",
        "listed.example.org",
    }


# ---------------------------------------------------------------------------
# On stored rows
# ---------------------------------------------------------------------------


async def _world(db) -> tuple[str, set[str]]:
    """Clients of three classes with live and dead tokens; the fixture tag and the ids."""
    tag = f"SENTINEL{uuid4().hex[:8]}"
    kinds = {
        f"dcr-{tag}": ("claude", None),
        f"own-{tag}": ("custom", f"owner-{tag}"),
        f"dep-{tag}": ("deployment", None),
    }
    for client_id, (provider, owner_id) in kinds.items():
        db.add(
            OAuth2Client(
                client_id=client_id,
                client_secret_hash="x" * 64,
                client_name=f"Client {tag}",
                owner_id=owner_id,
                redirect_uris=["https://client.example/cb"],
                grant_types=["authorization_code", "refresh_token"],
                response_types=["code"],
                scope="memory:read",
                token_endpoint_auth_method="none",
                provider=provider,
            )
        )
    await db.flush()

    def token(kind: str, resource: str | None, *, refresh: bool = True, **columns) -> None:
        db.add(
            OAuth2Token(
                client_id=f"{kind}-{tag}",
                user_id=f"user-{tag}",
                access_token=f"access-{tag}-{uuid4().hex}",
                refresh_token=f"refresh-{tag}-{uuid4().hex}" if refresh else None,
                scope=f"memory:read {tag}",
                issued_at=utcnow(),
                resource=resource,
                **columns,
            )
        )

    now = utcnow()
    mcp = mcp_resource_identifier()
    token("dcr", mcp)
    token("dcr", f"{mcp}?profile={tag}")
    token("dcr", None)
    token("own", None)
    token("own", surface_resource_identifier())
    # Its access token is revoked, its refresh token is not: live.
    token("dep", f"https://{tag}.example/aud", access_token_revoked_at=now)
    # Dead rows.
    token("dcr", mcp, revoked=True)
    token("dcr", None, access_token_revoked_at=now, refresh_token_revoked_at=now)
    token("own", None, refresh=False, access_token_revoked_at=now)
    await db.flush()
    return tag, {f"{kind}-{tag}" for kind in ("dcr", "own", "dep")}


_EXPECTED = {
    ("deployment", "other"): 1,
    ("dcr_builtin", "none"): 1,
    ("dcr_builtin", "mcp"): 2,
    ("user_created", "none"): 1,
    ("user_created", "surface"): 1,
}


@pytest.mark.asyncio
async def test_live_rows_only_are_counted(db_session):
    _, mine = await _world(db_session)
    groups = [g for g in await report_cli.load_rows(db_session) if g.client_id in mine]
    assert report_cli.build_report(groups) == _EXPECTED


async def _noop(*args) -> None:
    return None


@pytest.mark.asyncio
async def test_run_prints_counts_only_and_changes_nothing(monkeypatch, capsys, db_session):
    tag, mine = await _world(db_session)
    real_load = report_cli.load_rows

    async def _mine(db):
        return [group for group in await real_load(db) if group.client_id in mine]

    async def _db():
        yield db_session

    monkeypatch.setattr(report_cli, "load_rows", _mine)
    monkeypatch.setattr(report_cli, "get_db", _db)
    monkeypatch.setattr(report_cli, "configure_logging", lambda level: None)
    # The rollback at the end would drop the fixture rows: keep them for the count below.
    monkeypatch.setattr(db_session, "rollback", _noop)
    before = await db_session.scalar(select(func.count()).select_from(OAuth2Token))

    assert await report_cli.run(report_cli.parse([])) == 0

    out = capsys.readouterr().out
    rows = [line.split() for line in out.splitlines()]
    table = rows[rows.index(["client_class", "audience_class", "tokens"]) + 1 :]
    assert {(row[0], row[1]): int(row[2]) for row in table[:-1]} == _EXPECTED
    assert table[-1] == ["total", "6"]
    for row in table[:-1]:
        assert row[0] in CLIENT_CLASSES and row[1] in AUDIENCE_CLASSES
    # No client, user, token, scope or audience value; no URL.
    assert tag not in out
    assert "sentinel" not in out.lower()
    assert "://" not in out
    assert await db_session.scalar(select(func.count()).select_from(OAuth2Token)) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("listed", [True, False])
async def test_run_prints_the_block_only_with_a_listed_host(
    monkeypatch, capsys, db_session, listed
):
    tag, mine = await _world(db_session)
    real_load = report_cli.load_rows

    async def _mine(db):
        return [group for group in await real_load(db) if group.client_id in mine]

    async def _db():
        yield db_session

    monkeypatch.setattr(report_cli, "load_rows", _mine)
    monkeypatch.setattr(report_cli, "get_db", _db)
    monkeypatch.setattr(report_cli, "configure_logging", lambda level: None)
    monkeypatch.setattr(db_session, "rollback", _noop)
    if listed:
        hosts = frozenset({f"{tag.lower()}.example"})
        monkeypatch.setattr(report_cli, "_listed_hosts", lambda: hosts)
    before = await db_session.scalar(select(func.count()).select_from(OAuth2Token))

    assert await report_cli.run(report_cli.parse([])) == 0

    out = capsys.readouterr().out
    rows = [line.split() for line in out.splitlines()]
    if listed:
        block = rows[rows.index(["client_class", "tokens"]) + 1 :]
        assert block == [["deployment", "1"], ["total", "1"]]
    else:
        assert LISTED_TITLE not in out
        assert ["client_class", "tokens"] not in rows
        assert rows[-1] == ["total", "6"]
    assert "sentinel" not in out.lower()
    assert "://" not in out
    assert await db_session.scalar(select(func.count()).select_from(OAuth2Token)) == before


@pytest.mark.asyncio
async def test_a_failed_read_is_exit_1_without_the_message(monkeypatch, capsys):
    async def _boom(db):
        raise RuntimeError("SELECT ... SENTINEL")

    async def _db():
        yield object()

    monkeypatch.setattr(report_cli, "load_rows", _boom)
    monkeypatch.setattr(report_cli, "get_db", _db)
    monkeypatch.setattr(report_cli, "configure_logging", lambda level: None)
    assert await report_cli.run(report_cli.parse([])) == 1
    captured = capsys.readouterr()
    assert captured.err == "error: RuntimeError\n"
    assert captured.out == ""


def test_usage_errors_exit_2():
    with pytest.raises(SystemExit) as caught:
        report_cli.parse(["--apply"])
    assert caught.value.code == 2


# ---------------------------------------------------------------------------
# Rows per host profile (#3408)
# ---------------------------------------------------------------------------

ON_LISTED = "https://listed.example.org/aud"
ON_SECOND = "https://second.example.org/mcp"


def _of(group: TokenGroup, profile_id: str | None) -> TokenGroup:
    return replace(group, profile_id=profile_id)


def _groups(profile_id: str | None) -> list[TokenGroup]:
    """One group per audience, each with a count of its own."""
    audiences = [
        None,
        mcp_resource_identifier(),
        surface_resource_identifier(),
        OTHER,
        ON_LISTED,
        ON_SECOND,
    ]
    return [
        _of(_group("c-1", "claude", audience, 10**position), profile_id)
        for position, audience in enumerate(audiences)
    ]


def test_a_group_without_a_profile_is_one_of_the_default_profile():
    assert _group("c-1", "claude", None, 1).profile_id is None


def test_each_group_is_classified_for_the_profile_of_its_rows(monkeypatch):
    use_profiles(monkeypatch, SECOND, LISTED)
    assert report_cli.build_report(_groups(None)) == {
        ("dcr_builtin", "none"): 1,
        ("dcr_builtin", "mcp"): 10,
        ("dcr_builtin", "surface"): 100,
        ("dcr_builtin", "other"): 1000,
        ("dcr_builtin", "other_profile"): 110000,
    }
    assert report_cli.build_report(_groups("second")) == {
        ("dcr_builtin", "none"): 1,
        ("dcr_builtin", "mcp"): 10,
        ("dcr_builtin", "surface"): 100,
        ("dcr_builtin", "other"): 1000,
        ("dcr_builtin", "other_profile"): 10000,
        ("dcr_builtin", "profile_mcp"): 100000,
    }
    # A stored value that names no enabled entry: no resource of its own.
    assert report_cli.build_report(_groups("listed")) == {
        ("dcr_builtin", "none"): 1,
        ("dcr_builtin", "mcp"): 10,
        ("dcr_builtin", "surface"): 100,
        ("dcr_builtin", "other"): 11000,
        ("dcr_builtin", "other_profile"): 100000,
    }


def test_the_text_with_the_two_classes():
    text = report_cli.render(
        Counter(
            {
                ("unknown", "profile_mcp"): 4,
                ("dcr_builtin", "other_profile"): 3,
                ("dcr_builtin", "profile_mcp"): 2,
                ("dcr_builtin", "none"): 1,
                ("unknown", "other_profile"): 0,
            }
        )
    )
    assert text == (
        "Live OAuth token rows per client class and audience class\n"
        "\n"
        "client_class    audience_class      tokens\n"
        "dcr_builtin     none                     1\n"
        "dcr_builtin     profile_mcp              2\n"
        "dcr_builtin     other_profile            3\n"
        "unknown         profile_mcp              4\n"
        "total                                   10"
    )


def test_without_a_configured_profile_the_profile_of_a_row_changes_nothing(monkeypatch):
    use_profiles(monkeypatch)
    plain = report_cli.build_report(_groups(None) + _groups(None))
    assert report_cli.build_report(_groups(None) + _groups("second")) == plain
    assert {audience for _client, audience in plain} == set(AUDIENCE_CLASSES)
    text = report_cli.render(plain)
    assert not [name for name in PROFILE_AUDIENCE_CLASSES if name in text]


def test_the_second_block_does_not_look_at_the_profile():
    assert report_cli.build_listed_report(_groups("second"), _HOSTS) == (
        report_cli.build_listed_report(_groups(None), _HOSTS)
    )
    assert report_cli.build_listed_report(_groups("second"), _HOSTS) == {"dcr_builtin": 10000}


@pytest.mark.asyncio
async def test_stored_rows_are_grouped_by_their_profile(monkeypatch, db_session):
    tag = uuid4().hex[:12]
    db_session.add(
        OAuth2Client(
            client_id=tag,
            client_secret_hash="x" * 64,
            client_name="Client",
            redirect_uris=["https://client.example/cb"],
            grant_types=["authorization_code"],
            response_types=["code"],
            scope="memory:read",
            token_endpoint_auth_method="none",
            provider="claude",
        )
    )
    await db_session.flush()
    for profile_id in (None, "second", "second"):
        row = OAuth2Token(
            client_id=tag,
            user_id=tag,
            access_token=f"access-{uuid4().hex}",
            scope="memory:read",
            issued_at=utcnow(),
            resource=ON_SECOND,
        )
        row.host_profile = profile_id
        db_session.add(row)
    await db_session.flush()

    groups = [g for g in await report_cli.load_rows(db_session) if g.client_id == tag]
    assert sorted((g.profile_id or "", g.resource, g.tokens) for g in groups) == [
        ("", ON_SECOND, 1),
        ("second", ON_SECOND, 2),
    ]
    use_profiles(monkeypatch)
    assert report_cli.build_report(groups) == {("dcr_builtin", "other"): 3}
    use_profiles(monkeypatch, SECOND)
    assert report_cli.build_report(groups) == {
        ("dcr_builtin", "other_profile"): 1,
        ("dcr_builtin", "profile_mcp"): 2,
    }
