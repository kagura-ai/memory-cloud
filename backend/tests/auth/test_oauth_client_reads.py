"""The direct reads of an OAuth client by id that remain under ``src`` (#3406).

A read of a client by id that decides a protocol answer goes through
``auth/oauth_client_profile.py``. The walk of this file finds every other one
and compares the result with ``REMAINING`` and ``TRANSITIONAL``, so a new
direct read fails here until it goes through that module or is listed with its
reason.

The walk knows three forms:

- ``filter_by(client_id=...)`` on a ``query(...)`` or a ``select(...)`` that
  names ``OAuth2Client``;
- a comparison with ``OAuth2Client.client_id``;
- ``.in_``, ``.is_``, ``.like`` and ``.ilike`` on that attribute.

It does not see a raw SQL string, a query built behind a variable, or a load
through the relationships ``OAuth2Token.client`` and ``OAuth2DeviceCode.client``.
"""

from __future__ import annotations

import ast
import textwrap
from collections import Counter
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src"
LOADER = "auth/oauth_client_profile.py"
MODEL = "OAuth2Client"
OPERATORS = frozenset({"in_", "is_", "like", "ilike"})

OWNER = "management by the owner"
DISPLAY = "display names and notices"
MAINTENANCE = "maintenance jobs"
ERASURE = "erasure"
COMMAND_LINE = "command line tools"

Site = tuple[str, str]

# (file, function) -> (reads, reason). These reads decide no protocol answer.
REMAINING: dict[Site, tuple[int, str]] = {
    # The labels of the usage counters.
    ("auth/oauth_usage_observation.py", "OAuthUsageObserver._resolve"): (1, MAINTENANCE),
    ("cli/delegated_credentials.py", "find_delegated_credentials"): (1, COMMAND_LINE),
    ("cli/oauth_audience_report.py", "load_rows"): (1, COMMAND_LINE),
    # The client names in an account's list of grants.
    ("services/credential_default_context.py", "list_grants"): (1, OWNER),
    ("services/memory_source.py", "delete_orphaned_sources"): (1, ERASURE),
    # The start-up sync writes the rows of every profile.
    ("services/oauth_deployment_clients.py", "sync_deployment_clients"): (1, MAINTENANCE),
    ("services/security_notification_service.py", "_client_name"): (1, DISPLAY),
    # Whether the notice of a new authorization is sent.
    ("services/security_notification_service.py", "is_new_client_authorization"): (1, DISPLAY),
}
# Moved onto the loader by the change that hands the request's profile to the
# MCP token check; this row goes when that change is in the tree.
TRANSITIONAL: dict[Site, tuple[int, str]] = {
    ("mcp_server/auth.py", "_registered_client_scope"): (
        1,
        "the registered scope of a token's client",
    ),
}
LISTED = {site: reads for site, (reads, _) in (REMAINING | TRANSITIONAL).items()}


def _is_model(node: ast.AST) -> bool:
    return (isinstance(node, ast.Name) and node.id == MODEL) or (
        isinstance(node, ast.Attribute) and node.attr == MODEL
    )


def _is_client_id(node: ast.AST) -> bool:
    return isinstance(node, ast.Attribute) and node.attr == "client_id" and _is_model(node.value)


def _reads_the_model(node: ast.AST) -> bool:
    """Whether the call chain ``node`` holds a ``query`` or ``select`` that names the model."""
    while isinstance(node, ast.Call | ast.Attribute):
        if isinstance(node, ast.Attribute):
            node = node.value
            continue
        name = node.func.attr if isinstance(node.func, ast.Attribute) else None
        if isinstance(node.func, ast.Name):
            name = node.func.id
        if name in {"query", "select"} and any(
            _is_model(part) for argument in node.args for part in ast.walk(argument)
        ):
            return True
        node = node.func
    return False


def _is_read(node: ast.AST) -> bool:
    if isinstance(node, ast.Compare):
        return any(_is_client_id(side) for side in (node.left, *node.comparators))
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        return False
    if node.func.attr in OPERATORS:
        return _is_client_id(node.func.value)
    return (
        node.func.attr == "filter_by"
        and any(keyword.arg == "client_id" for keyword in node.keywords)
        and _reads_the_model(node.func.value)
    )


def reads_of(source: str) -> Counter[str]:
    """Qualified name of the enclosing function or class -> its reads by id."""
    found: Counter[str] = Counter()

    def visit(node: ast.AST, names: tuple[str, ...]) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            names = (*names, node.name)
        if _is_read(node):
            found[".".join(names)] += 1
        for child in ast.iter_child_nodes(node):
            visit(child, names)

    visit(ast.parse(textwrap.dedent(source)), ())
    return found


def _sources() -> dict[str, str]:
    return {
        path.relative_to(SRC).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(SRC.rglob("*.py"))
    }


@pytest.fixture(scope="module")
def walked() -> dict[Site, int]:
    """Every direct read by id under ``src``, but for the loader module."""
    return {
        (name, function): reads
        for name, source in _sources().items()
        if name != LOADER
        for function, reads in reads_of(source).items()
    }


def differences(found: dict[Site, int], listed: dict[Site, int]) -> dict[str, list[object]]:
    """What differs: sites that are not listed, listed sites that are gone, other counts."""
    return {
        "added": sorted(found.keys() - listed.keys()),
        "missing": sorted(listed.keys() - found.keys()),
        "counted": sorted(
            (site, listed[site], found[site])
            for site in found.keys() & listed.keys()
            if found[site] != listed[site]
        ),
    }


SAME: dict[str, list[object]] = {"added": [], "missing": [], "counted": []}


def test_the_remaining_reads_are_the_listed_ones(walked: dict[Site, int]) -> None:
    difference = differences(walked, LISTED)
    assert difference == SAME, (
        "Read the client through auth/oauth_client_profile.py, or list the read with its "
        f"reason when it decides no protocol answer: {difference}"
    )


def test_no_route_and_no_grant_code_reads_a_client_directly(walked: dict[Site, int]) -> None:
    files = {file for file, _ in walked}
    assert not files & {"api/routes/oauth.py", "auth/oauth2_server.py"}


def test_every_remaining_read_has_one_of_the_five_reasons() -> None:
    reasons = {reason for _, reason in REMAINING.values()}
    assert reasons == {OWNER, DISPLAY, MAINTENANCE, ERASURE, COMMAND_LINE}


def test_the_loader_holds_the_two_reads() -> None:
    source = (SRC / LOADER).read_text(encoding="utf-8")
    assert reads_of(source) == {"load_client_sync": 1, "load_registered_scope": 1}

    forms = {
        function.name: [type(node).__name__ for node in ast.walk(function) if _is_read(node)]
        for function in ast.parse(source).body
        if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef)
    }
    assert forms == {
        "client_profile": [],
        "load_client_sync": ["Call"],
        "load_registered_scope": ["Compare"],
    }


@pytest.mark.parametrize(
    "read",
    [
        "db.query(OAuth2Client).filter_by(client_id=value).first()",
        "db.query(OAuth2Client).order_by(x).filter_by(provider=y, client_id=value).first()",
        "db.execute(select(OAuth2Client).filter_by(client_id=value))",
        "db.query(OAuth2Client.client_name).filter_by(client_id=value).first()",
        "db.execute(select(OAuth2Client).where(OAuth2Client.client_id == value))",
        "db.execute(select(OAuth2Client).where(value != auth.OAuth2Client.client_id))",
        "db.execute(select(OAuth2Client).where(OAuth2Client.client_id.in_(values)))",
        "db.execute(select(OAuth2Client).where(OAuth2Client.client_id.is_(None)))",
        "db.execute(select(OAuth2Client).where(OAuth2Client.client_id.like(value)))",
        "db.execute(select(OAuth2Client).where(OAuth2Client.client_id.ilike(value)))",
    ],
)
def test_the_walk_finds_each_form(read: str) -> None:
    source = f"""
    def function(db, value):
        return {read}

    class Service:
        async def method(self, db, value):
            return {read}

    def route(db, value):
        def _sync():
            return {read}
        return _sync()
    """
    assert reads_of(source) == {"function": 1, "Service.method": 1, "route._sync": 1}


@pytest.mark.parametrize(
    "read",
    [
        "db.query(OAuth2Token).filter_by(client_id=value).first()",
        "db.execute(select(OAuth2Token).where(OAuth2Token.client_id == value))",
        "db.query(OAuth2Client).filter_by(owner_id=value).all()",
        "db.execute(select(OAuth2Client).where(OAuth2Client.owner_id == value))",
    ],
)
def test_the_walk_does_not_count_other_reads(read: str) -> None:
    assert not reads_of(f"def function(db, value):\n    return {read}\n")


def test_an_added_read_is_reported(walked: dict[Site, int]) -> None:
    site = ("api/routes/oauth.py", "added_route._sync")
    assert differences({**walked, site: 1}, walked) == {**SAME, "added": [site]}

    ((known, reads), *_) = sorted(walked.items())
    assert differences({**walked, known: reads + 1}, walked) == {
        **SAME,
        "counted": [(known, reads, reads + 1)],
    }


def test_the_model_has_one_name() -> None:
    renamed = [
        (name, alias.asname)
        for name, source in _sources().items()
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.ImportFrom | ast.Import)
        for alias in node.names
        if alias.name.split(".")[-1] == MODEL and alias.asname not in {None, MODEL}
    ]
    assert renamed == []
