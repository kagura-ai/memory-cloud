"""Ratchets on the browser session store (#3162).

**Creators.** A browser session records its sign-in method (``amr``) on each
identity. A missing value reads as ``pwd``, the most restricted, so a creator
that forgets the keyword restricts its sessions rather than opening them.
That is still a bug, and this walk over ``backend/src`` makes it fail the
build:

- every ``create_session(...)`` and ``add_account(...)`` call passes ``amr=``;
- every ``_create_password_session(...)`` and ``_open_password_session(...)``
  call passes ``amr=`` (both take it as a required keyword);
- ``update_session`` has no caller (it skips ``amr`` anyway, but nothing
  should be writing identities outside a sign-in);
- the pinned set of creators is exact, so a new one is reviewed here.

**Readers.** With ``REQUIRE_MFA_FOR_PASSWORD`` on, the session middleware
takes the sign-in policy's verdict on the active identity and withholds the
user from a session that is not full. Code that reads the store directly
does not go through that, so every reference to a reader (an attribute
reference, not only a call: ``passkeys._prove`` hands ``proven_within`` to a
thread as a value) and every ``SessionManager(...)`` construction is pinned
below with how it treats an identity that is not full. A new reader fails
the walk until someone states that.

Public paths (the middleware skips them) that read the cookie themselves:

- ``GET /auth/google/login``, ``GET /auth/github/login``: pin an add-account
  or provider-link intent to the session; no authority is taken there;
- the Google and GitHub callbacks: the add-account intent (refused unless the
  active identity is full, ``_session_may_add_account``), the provider-link
  pin (the pinned identity's verdict under the ``users`` lock,
  ``_maybe_link_redirect``), and the ``refresh`` intent
  (``_maybe_refresh_redirect``, ``_refresh_identity_mismatch``): it completes
  for an account pinned up to 300 s earlier, takes no verdict, writes no
  session and grants no authority (it only syncs the provider profile);
- ``POST /auth/password/setup``: the session to spare from the sweep; no
  authority.

**Renewal (#3366).** ``get_session`` renews the session's rolling lifetime
unless the call passes ``update_access=False``. A request the sign-in policy
does not admit must not renew, so the renewing reads are pinned too: a reader
that takes a verdict reads without renewing and calls ``renew_session`` once
the request is admitted.

**Host profile (#3374).** A session belongs to the host profile of the
request that created it. Every creator passes that profile
(``host_profile=``; ``add_account`` compares with ``expected_profile=``), and
the reads that accept or renew a session compare the record with the
request's profile. Which calls hand a profile on and which compare one is
pinned below. Three groups do not compare:

- ``logout``: it ends a session in every state and gains no authority
  (``scope=current`` leaves the other accounts' session in place, renewed;
  ``docs/deployment.md`` says so);
- the provider-link branch of the OAuth callbacks (``_maybe_link_redirect``):
  it reads identities of the pinned session and writes no session;
- the readers behind a route that needs ``request.state.user``: the session
  middleware compared the same session in the same request.

**Session grant (#3379).** Every ``create_session`` and ``add_account`` call
passes ``grant=``, and the grant comes from ``decide_session_grant``: called in
place, or through a local named ``session_grant``. Any other binding of that
name (an unpacked, loop or ``with`` target, an import, a parameter, ...) fails
the walk. ``decide_session_grant`` is defined in ``auth/session_grant.py`` alone
and called under the name imported from there; only that module constructs a
``SessionGrant``. The helpers ``_create_password_session`` and
``_open_password_session`` take none: the first decides itself, for the
account and profile it is given.

``mcp_server/session.py`` defines an unrelated ``MCPSessionManager.get_session``
(the MCP transport's own sessions). Should the walk ever match a reference
to it, pin that row as "not the browser session store"; do not loosen the
walk.
"""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path

import pytest

SRC_ROOT = Path(__file__).resolve().parents[2] / "src"

_CREATORS = {
    "create_session",
    "add_account",
    "_create_password_session",
    "_open_password_session",
}

# (file, callee) -> number of calls. Each one passes ``amr`` (checked below).
PINNED: dict[tuple[str, str], int] = {
    # Google and GitHub callbacks: a new session, or an account added to one.
    ("api/routes/auth.py", "create_session"): 3,
    ("api/routes/auth.py", "add_account"): 2,
    # /auth/login without a second step, and /auth/mfa/verify.
    ("api/routes/auth.py", "_open_password_session"): 2,
    # _open_password_session itself.
    ("api/routes/auth.py", "_create_password_session"): 1,
    # Passkey sign-in and the passkey second step.
    ("api/routes/passkeys.py", "_create_password_session"): 2,
    # Email sign-up completion.
    ("api/routes/email_signup.py", "_create_password_session"): 1,
    # Link confirmation.
    ("api/routes/provider_link_confirm.py", "create_session"): 1,
}


def _callee(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return None


def _calls() -> list[tuple[str, str, int, ast.Call]]:
    found = []
    for path in sorted(SRC_ROOT.rglob("*.py")):
        rel = path.relative_to(SRC_ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = _callee(node)
                if name in _CREATORS or name == "update_session":
                    found.append((rel, name, node.lineno, node))
    return found


def test_the_creators_are_the_pinned_set():
    counted = Counter((rel, name) for rel, name, _, _ in _calls() if name in _CREATORS)
    assert dict(counted) == PINNED


def test_every_creator_passes_amr():
    missing = [
        f"{rel}:{line} {name}"
        for rel, name, line, node in _calls()
        if name in _CREATORS and not any(kw.arg == "amr" for kw in node.keywords)
    ]
    assert missing == []


def _forwarded(path_rel: str) -> set[int]:
    """Lines of creator calls inside a function that takes ``amr`` itself."""
    tree = ast.parse((SRC_ROOT / path_rel).read_text(encoding="utf-8"))
    lines: set[int] = set()
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef) and any(
            arg.arg == "amr" for arg in fn.args.kwonlyargs
        ):
            lines.update(node.lineno for node in ast.walk(fn) if isinstance(node, ast.Call))
    return lines


def test_amr_is_a_literal_at_every_creator():
    """A reviewer reads the method off the call; no computed values.

    The exception forwards a parameter: ``_create_password_session`` and
    ``_open_password_session`` take a required ``amr`` and pass it on as is.
    """
    computed = []
    for rel, name, line, node in _calls():
        if name not in _CREATORS:
            continue
        for kw in node.keywords:
            if kw.arg != "amr" or isinstance(kw.value, ast.Constant):
                continue
            if isinstance(kw.value, ast.Name) and kw.value.id == "amr" and line in _forwarded(rel):
                continue
            computed.append(f"{rel}:{line} {name}")
    assert computed == []


def test_update_session_has_no_caller():
    callers = [f"{rel}:{line}" for rel, name, line, _ in _calls() if name == "update_session"]
    assert callers == []


# --- readers -----------------------------------------------------------------------

_READERS = {
    "get_session",
    "renew_session",
    "session_holds_user",
    "proven_within",
    "proven_at",
    "signed_in_at",
    "list_accounts",
    "account_identity",
    "switch_account",
    "remove_account",
    "mark_second_factor",
}
_CONSTRUCTION = "SessionManager()"

# Treatments of an identity that is not full.
_MIDDLEWARE = "middleware verdict on the active identity"
_NAMED = "verdict of a named identity of the container"
_PINNED = "verdict of the pinned identity, under the users lock"
_ACTIVE_REFUSAL = "refusal unless the active identity is full (add-account)"
_LIVENESS = "liveness only; the authority is request.state.user of the same request"
_SIGN_IN = "liveness only; the authority is the sign-in of the same request"
_EVERY_STATE = "allowed in every state (logout)"
_ALLOW_LISTED = "allow-listed container operation; the switched-to account is judged next"
_LIFT = "the lift after a first factor, by the locked row's account id"
_MCP = "MCP reader: takes the verdict itself"
_STORE = "the store's own method"
_RENEWAL = "renewal, after the verdict admitted the request"
_CONSTRUCTED = "construction"

# (file, function, reader) -> (references, treatment)
READERS: dict[tuple[str, str, str], tuple[int, str]] = {
    ("api/main.py", "lifespan", _CONSTRUCTION): (1, f"{_CONSTRUCTED}: the middleware's store"),
    ("api/middleware/session.py", "SessionMiddleware.dispatch", "get_session"): (2, _MIDDLEWARE),
    ("api/middleware/session.py", "SessionMiddleware.dispatch", "renew_session"): (1, _RENEWAL),
    ("api/routes/auth.py", "_complete_password_sign_in", "session_holds_user"): (2, _SIGN_IN),
    ("api/routes/auth.py", "_maybe_link_redirect", "session_holds_user"): (2, _PINNED),
    ("api/routes/auth.py", "_maybe_link_redirect", "account_identity"): (1, _PINNED),
    ("api/routes/auth.py", "_take_add_account_intent", "get_session"): (1, _ACTIVE_REFUSAL),
    ("api/routes/auth.py", "list_signed_in_accounts", "list_accounts"): (1, _ALLOW_LISTED),
    ("api/routes/auth.py", "switch_active_account", "switch_account"): (1, _ALLOW_LISTED),
    ("api/routes/auth.py", "logout", "get_session"): (2, _EVERY_STATE),
    ("api/routes/auth.py", "logout", "remove_account"): (1, _EVERY_STATE),
    ("api/routes/me_account.py", "link_identity", "session_holds_user"): (1, _NAMED),
    ("api/routes/me_account.py", "link_identity", "proven_within"): (1, _NAMED),
    ("api/routes/me_account.py", "link_identity", "account_identity"): (1, _NAMED),
    ("api/routes/me_account.py", "list_identity_links", "list_accounts"): (1, _NAMED),
    ("api/routes/me_account.py", "list_identity_links", "proven_within"): (2, _NAMED),
    ("api/routes/me_account.py", "list_identity_links", "account_identity"): (1, _NAMED),
    ("api/routes/mfa_settings.py", "enable_mfa", "mark_second_factor"): (1, _LIFT),
    ("api/routes/passkeys.py", "register_verify", "mark_second_factor"): (1, _LIFT),
    ("api/routes/passkeys.py", "_prove", "proven_within"): (1, _LIVENESS),
    ("api/routes/oidc.py", "authorize.perform", "session_holds_user"): (2, _LIVENESS),
    ("api/routes/oidc.py", "authorize.perform", "signed_in_at"): (1, _LIVENESS),
    ("auth/oauth2_server.py", "browser_session_is_live", "session_holds_user"): (1, _LIVENESS),
    ("auth/session.py", "SessionManager.proven_within", "proven_at"): (1, _STORE),
    ("auth/session.py", "SessionManager.renew_session", "get_session"): (1, _STORE),
    ("cli/reset_password.py", "_session_store_or_exit", _CONSTRUCTION): (
        1,
        f"{_CONSTRUCTED}: the recovery CLI",
    ),
    ("mcp_server/auth.py", "_verify_session_cookie", _CONSTRUCTION): (1, f"{_CONSTRUCTED}: {_MCP}"),
    ("mcp_server/auth.py", "_verify_session_cookie", "get_session"): (2, _MCP),
    ("mcp_server/auth.py", "_verify_session_cookie", "renew_session"): (1, _RENEWAL),
}


def _reader_references(tree: ast.AST, rel: str) -> Counter[tuple[str, str, str]]:
    found: Counter[tuple[str, str, str]] = Counter()

    def visit(node: ast.AST, scope: list[str]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                visit(child, [*scope, child.name])
                continue
            if (
                isinstance(child, ast.Attribute)
                and isinstance(child.ctx, ast.Load)
                and child.attr in _READERS
            ):
                found[(rel, ".".join(scope), child.attr)] += 1
            if isinstance(child, ast.Call) and _callee(child) == "SessionManager":
                found[(rel, ".".join(scope), _CONSTRUCTION)] += 1
            visit(child, scope)

    visit(tree, [])
    return found


def _all_reader_references() -> Counter[tuple[str, str, str]]:
    found: Counter[tuple[str, str, str]] = Counter()
    for path in sorted(SRC_ROOT.rglob("*.py")):
        rel = path.relative_to(SRC_ROOT).as_posix()
        found.update(_reader_references(ast.parse(path.read_text(encoding="utf-8")), rel))
    return found


def test_every_reader_of_the_session_store_is_pinned_with_its_treatment():
    found = dict(_all_reader_references())
    assert found == {key: count for key, (count, _treatment) in READERS.items()}


def test_mark_second_factor_has_exactly_the_two_enrolment_handlers():
    lifts = {
        key: count
        for key, count in _all_reader_references().items()
        if key[2] == "mark_second_factor"
    }
    assert lifts == {
        ("api/routes/mfa_settings.py", "enable_mfa", "mark_second_factor"): 1,
        ("api/routes/passkeys.py", "register_verify", "mark_second_factor"): 1,
    }


def test_the_walk_sees_a_reader_passed_as_a_value():
    """A call-only walk would miss this one (``passkeys._prove`` does it)."""
    sample = (
        "async def handler(manager, sid):\n"
        "    return await asyncio.to_thread(manager.proven_within, sid, 'u', 1)\n"
        "def build():\n"
        "    return SessionManager(redis_url='redis://x')\n"
    )
    found = _reader_references(ast.parse(sample), "sample.py")
    assert found == {
        ("sample.py", "handler", "proven_within"): 1,
        ("sample.py", "build", _CONSTRUCTION): 1,
    }


# --- renewing reads (#3366) --------------------------------------------------------

# (file, function) -> ``get_session`` references that renew the lifetime.
RENEWING_READS: dict[tuple[str, str], int] = {
    # No verdict is needed: every session is admitted.
    ("api/middleware/session.py", "SessionMiddleware.dispatch"): 1,
    ("mcp_server/auth.py", "_verify_session_cookie"): 1,
    # The renewal itself.
    ("auth/session.py", "SessionManager.renew_session"): 1,
}


def _update_access(node: ast.Call) -> ast.expr | None:
    return next((kw.value for kw in node.keywords if kw.arg == "update_access"), None)


def _unrenewed_reads(tree: ast.AST, rel: str) -> Counter[tuple[str, str]]:
    """``get_session`` calls that pass the literal ``update_access=False``."""
    found: Counter[tuple[str, str]] = Counter()

    def visit(node: ast.AST, scope: list[str]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                visit(child, [*scope, child.name])
                continue
            if isinstance(child, ast.Call) and _callee(child) == "get_session":
                value = _update_access(child)
                if isinstance(value, ast.Constant) and value.value is False:
                    found[(rel, ".".join(scope))] += 1
            visit(child, scope)

    visit(tree, [])
    return found


def _renewing_reads(tree: ast.AST, rel: str) -> dict[tuple[str, str], int]:
    """Every other reference: the default, a computed value, or a bare reference."""
    references: Counter[tuple[str, str]] = Counter()
    for (path, function, reader), count in _reader_references(tree, rel).items():
        if reader == "get_session":
            references[(path, function)] += count
    return dict(references - _unrenewed_reads(tree, rel))


def _trees() -> list[tuple[str, ast.AST]]:
    return [
        (path.relative_to(SRC_ROOT).as_posix(), ast.parse(path.read_text(encoding="utf-8")))
        for path in sorted(SRC_ROOT.rglob("*.py"))
    ]


def test_the_renewing_reads_are_the_pinned_set():
    found: dict[tuple[str, str], int] = {}
    for rel, tree in _trees():
        found.update(_renewing_reads(tree, rel))
    assert found == RENEWING_READS


def test_update_access_is_a_literal_at_every_read():
    """A reviewer reads off the call whether it renews; no computed values."""
    computed = []
    for rel, tree in _trees():
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or _callee(node) != "get_session":
                continue
            value = _update_access(node)
            if len(node.args) > 1 or (value is not None and not isinstance(value, ast.Constant)):
                computed.append(f"{rel}:{node.lineno}")
    assert computed == []


def test_each_renewal_follows_an_unrenewed_read():
    renewals: set[tuple[str, str]] = set()
    unrenewed: set[tuple[str, str]] = set()
    for rel, tree in _trees():
        unrenewed.update(_unrenewed_reads(tree, rel))
        renewals.update(
            (path, function)
            for path, function, reader in _reader_references(tree, rel)
            if reader == "renew_session"
        )
    assert renewals and renewals <= unrenewed


def test_the_walk_tells_a_renewing_read_from_an_unrenewed_one():
    sample = (
        "def default(m, sid):\n"
        "    return m.get_session(sid)\n"
        "def computed(m, sid, flag):\n"
        "    return m.get_session(sid, update_access=flag)\n"
        "def as_a_value(m, sid):\n"
        "    return to_thread(m.get_session, sid)\n"
        "def unrenewed(m, sid):\n"
        "    return m.get_session(sid, update_access=False)\n"
    )
    assert _renewing_reads(ast.parse(sample), "sample.py") == {
        ("sample.py", "default"): 1,
        ("sample.py", "computed"): 1,
        ("sample.py", "as_a_value"): 1,
    }


# --- the host profile (#3374) ------------------------------------------------------

_PROFILE_KEYWORD = {
    "create_session": "host_profile",
    "_create_password_session": "host_profile",
    "_open_password_session": "host_profile",
    "add_account": "expected_profile",
}

# (file, function, callee) -> calls that pass ``host_profile=``.
HOST_PROFILE_CALLS: dict[tuple[str, str, str], int] = {
    ("api/routes/auth.py", "google_callback", "create_session"): 1,
    ("api/routes/auth.py", "github_callback", "create_session"): 1,
    ("api/routes/auth.py", "_create_password_session", "create_session"): 1,
    ("api/routes/auth.py", "_open_password_session", "_create_password_session"): 1,
    ("api/routes/auth.py", "password_login", "_open_password_session"): 1,
    ("api/routes/auth.py", "mfa_verify", "_open_password_session"): 1,
    ("api/routes/passkeys.py", "authenticate_verify", "_create_password_session"): 1,
    ("api/routes/passkeys.py", "second_step_verify", "_create_password_session"): 1,
    ("api/routes/email_signup.py", "complete_email_signup", "_create_password_session"): 1,
    ("api/routes/provider_link_confirm.py", "complete_provider_link", "create_session"): 1,
    ("mcp_server/auth.py", "authenticate_mcp_request", "_verify_session_cookie"): 1,
    ("mcp_server/transport.py", "mcp_asgi_app", "authenticate_mcp_request"): 1,
    # #3379: the REST bearer check judges the token's audience for the profile.
    ("auth/dependencies.py", "get_user_from_api_key_or_session", "verify_oauth_bearer_token"): 1,
    # #3379: the grant is decided for the request's profile.
    ("api/routes/auth.py", "google_callback", "decide_session_grant"): 1,
    ("api/routes/auth.py", "github_callback", "decide_session_grant"): 1,
    ("api/routes/auth.py", "_create_password_session", "decide_session_grant"): 1,
    ("api/routes/provider_link_confirm.py", "complete_provider_link", "decide_session_grant"): 1,
}

# (file, function, callee) -> calls that pass ``expected_profile=``.
PROFILE_COMPARISONS: dict[tuple[str, str, str], int] = {
    ("api/middleware/session.py", "SessionMiddleware.dispatch", "get_session"): 2,
    ("api/middleware/session.py", "SessionMiddleware.dispatch", "renew_session"): 1,
    ("mcp_server/auth.py", "_verify_session_cookie", "get_session"): 2,
    ("mcp_server/auth.py", "_verify_session_cookie", "renew_session"): 1,
    ("auth/session.py", "SessionManager.renew_session", "get_session"): 1,
    ("api/routes/auth.py", "_take_add_account_intent", "get_session"): 1,
    ("api/routes/auth.py", "google_callback", "add_account"): 1,
    ("api/routes/auth.py", "github_callback", "add_account"): 1,
    ("api/routes/auth.py", "switch_active_account", "switch_account"): 1,
}


def _calls_with_keyword(
    tree: ast.AST, rel: str, keyword: str
) -> Counter[tuple[str, str, str | None]]:
    """The calls that pass ``keyword=``, per enclosing function and callee."""
    found: Counter[tuple[str, str, str | None]] = Counter()

    def visit(node: ast.AST, scope: list[str]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                visit(child, [*scope, child.name])
                continue
            if isinstance(child, ast.Call) and any(kw.arg == keyword for kw in child.keywords):
                found[(rel, ".".join(scope), _callee(child))] += 1
            visit(child, scope)

    visit(tree, [])
    return found


def _keyword_calls(keyword: str) -> dict[tuple[str, str, str | None], int]:
    found: Counter[tuple[str, str, str | None]] = Counter()
    for rel, tree in _trees():
        found.update(_calls_with_keyword(tree, rel, keyword))
    return dict(found)


def test_every_creator_passes_the_host_profile():
    missing = [
        f"{rel}:{line} {name}"
        for rel, name, line, node in _calls()
        if name in _CREATORS and not any(kw.arg == _PROFILE_KEYWORD[name] for kw in node.keywords)
    ]
    assert missing == []


def test_the_calls_that_hand_on_a_profile_are_the_pinned_set():
    assert _keyword_calls("host_profile") == HOST_PROFILE_CALLS


def test_the_calls_that_compare_a_profile_are_the_pinned_set():
    assert _keyword_calls("expected_profile") == PROFILE_COMPARISONS


_PROFILE_NAMES = {"host_profile", "expected_profile"}


def _is_resolver_call(value: ast.expr) -> bool:
    return (
        isinstance(value, ast.Call)
        and _callee(value) == "request_profile_id"
        and len(value.args) == 1
        # The request or its ASGI scope, by name: ``request.headers`` is a
        # mapping too, and resolves every request to the default profile.
        and isinstance(value.args[0], ast.Name)
        and value.args[0].id in {"request", "scope"}
        and not value.keywords
    )


def test_a_profile_comes_from_the_resolver_or_a_parameter():
    """A literal at a call site would bypass the resolver."""
    other = []
    for rel, tree in _trees():
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                other.extend(
                    f"{rel}:{node.lineno} {kw.arg}="
                    for kw in node.keywords
                    if kw.arg in _PROFILE_NAMES
                    and not _is_resolver_call(kw.value)
                    and not (isinstance(kw.value, ast.Name) and kw.value.id in _PROFILE_NAMES)
                )
            # A local of that name holds the resolver's answer, nothing else.
            elif isinstance(node, ast.Assign) and not _is_resolver_call(node.value):
                other.extend(
                    f"{rel}:{node.lineno} {target.id}"
                    for target in node.targets
                    if isinstance(target, ast.Name) and target.id in _PROFILE_NAMES
                )
    assert other == []


def test_the_walk_sees_a_profile_keyword():
    sample = (
        "class Store:\n"
        "    def renew(self, sid, expected_profile):\n"
        "        return self.get_session(sid, expected_profile=expected_profile)\n"
        "def outer(m, sid):\n"
        "    def inner():\n"
        "        return m.get_session(sid, expected_profile='second')\n"
        "    return m.get_session(sid)\n"
    )
    assert _calls_with_keyword(ast.parse(sample), "sample.py", "expected_profile") == {
        ("sample.py", "Store.renew", "get_session"): 1,
        ("sample.py", "outer.inner", "get_session"): 1,
    }


# --- the session grant (#3379) ----------------------------------------------------

_GRANT_MODULE = "auth/session_grant.py"
_GRANTED_WRITERS = {"create_session", "add_account"}


def _bindings(tree: ast.AST, name: str) -> list[ast.AST]:
    """Every node that binds ``name``, whatever the scope and the form."""
    found: list[ast.AST] = []
    for node in ast.walk(tree):
        bound: str | None = None
        if isinstance(node, ast.Name):
            # Assignment, loop, ``with`` and comprehension targets, unpacked or not.
            bound = node.id if isinstance(node.ctx, ast.Store) else None
        elif isinstance(node, ast.alias):
            # ``import a.b`` binds ``a``.
            bound = node.asname or node.name.partition(".")[0]
        elif isinstance(node, ast.arg):
            bound = node.arg
        elif isinstance(
            node,
            ast.FunctionDef
            | ast.AsyncFunctionDef
            | ast.ClassDef
            | ast.ExceptHandler
            | ast.MatchAs
            | ast.MatchStar,
        ):
            bound = node.name
        elif isinstance(node, ast.MatchMapping):
            bound = node.rest
        if bound == name:
            found.append(node)
    return found


def _is_decision(value: ast.expr | None) -> bool:
    """``decide_session_grant(<account id>, host_profile=...)``."""
    return (
        isinstance(value, ast.Call)
        and _callee(value) == "decide_session_grant"
        and len(value.args) == 1
        and not isinstance(value.args[0], ast.Starred)
        and [kw.arg for kw in value.keywords] == ["host_profile"]
    )


def _ungranted(tree: ast.AST, rel: str) -> list[str]:
    """The session writers that pass no ``grant=``."""
    return [
        f"{rel}:{node.lineno} {_callee(node)}"
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and _callee(node) in _GRANTED_WRITERS
        and not any(kw.arg == "grant" for kw in node.keywords)
    ]


def _decided_locals(tree: ast.AST) -> set[ast.AST]:
    """The targets of a plain, annotated or walrus assignment of a decision."""
    targets: set[ast.AST] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and _is_decision(node.value):
            targets.update(node.targets)
        elif isinstance(node, ast.AnnAssign | ast.NamedExpr) and _is_decision(node.value):
            targets.add(node.target)
    return targets


def _foreign_grants(tree: ast.AST, rel: str) -> list[str]:
    """Grants that do not come from the decision, and calls of it in another form."""
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if _callee(node) == "decide_session_grant" and not _is_decision(node):
            found.append(f"{rel}:{node.lineno} decide_session_grant")
        if _callee(node) in _GRANTED_WRITERS:
            found.extend(
                f"{rel}:{node.lineno} grant="
                for kw in node.keywords
                if kw.arg == "grant"
                and not _is_decision(kw.value)
                and not (isinstance(kw.value, ast.Name) and kw.value.id == "session_grant")
            )
    # A local of that name holds the decision, nothing else.
    decided = _decided_locals(tree)
    found.extend(
        f"{rel}:{getattr(node, 'lineno', 0)} session_grant"
        for node in _bindings(tree, "session_grant")
        if node not in decided
    )
    return found


def _decision_imports(tree: ast.AST) -> set[ast.AST]:
    """The aliases of ``from auth.session_grant import decide_session_grant``."""
    return {
        alias
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        and node.module == "auth.session_grant"
        and node.level == 0
        for alias in node.names
        if alias.name == "decide_session_grant"
    }


def _decision_definitions(tree: ast.AST) -> int:
    """How often a module binds ``decide_session_grant`` other than by importing the decision."""
    imported = _decision_imports(tree)
    return sum(node not in imported for node in _bindings(tree, "decide_session_grant"))


def _unsourced_decisions(tree: ast.AST, rel: str) -> list[str]:
    """Calls of ``decide_session_grant`` that do not go through the imported name."""
    # Without an ``as``: the call goes by the decision's own name.
    imported = any(
        isinstance(alias, ast.alias) and alias.asname in (None, "decide_session_grant")
        for alias in _decision_imports(tree)
    )
    return [
        f"{rel}:{node.lineno} decide_session_grant"
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and _callee(node) == "decide_session_grant"
        and not (imported and isinstance(node.func, ast.Name))
    ]


def _constructions(tree: ast.AST) -> int:
    return sum(
        isinstance(node, ast.Call) and _callee(node) == "SessionGrant" for node in ast.walk(tree)
    )


def test_every_session_writer_passes_a_grant():
    assert [item for rel, tree in _trees() for item in _ungranted(tree, rel)] == []


def test_a_grant_comes_from_the_decision():
    assert [item for rel, tree in _trees() for item in _foreign_grants(tree, rel)] == []


def test_the_decision_is_defined_once_and_imported_from_there():
    """``_is_decision`` goes by the callee's name, so the name has one meaning."""
    trees = _trees()
    defined = {rel: count for rel, tree in trees if (count := _decision_definitions(tree))}
    assert defined == {_GRANT_MODULE: 1}
    assert [item for rel, tree in trees for item in _unsourced_decisions(tree, rel)] == []


def test_only_the_grant_module_builds_a_grant():
    built = {rel: count for rel, tree in _trees() if (count := _constructions(tree))}
    assert built == {_GRANT_MODULE: 1}
    named = {
        path.relative_to(SRC_ROOT).as_posix()
        for path in SRC_ROOT.rglob("*.py")
        if "SessionGrant" in path.read_text(encoding="utf-8")
    }
    assert named == {_GRANT_MODULE, "auth/session.py"}


def test_the_walk_sees_a_grant_from_elsewhere():
    sample = ast.parse(
        "create_session(data, amr='pwd')\n"
        "create_session(data, grant=SessionGrant('u', 'default'))\n"
        "store.add_account(sid, data, grant=other)\n"
        "session_grant = make()\n"
        "session_grant = decide_session_grant('u', 'default')\n"
        "session_grant = decide_session_grant('u', host_profile=host_profile)\n"
        "store.create_session(data, grant=session_grant)\n"
        "store.create_session(data, grant=decide_session_grant('u', host_profile=host_profile))\n"
        "def write(session_grant): ...\n"
    )
    assert _ungranted(sample, "sample.py") == ["sample.py:1 create_session"]
    assert sorted(set(_foreign_grants(sample, "sample.py"))) == [
        "sample.py:2 grant=",
        "sample.py:3 grant=",
        "sample.py:4 session_grant",
        "sample.py:5 decide_session_grant",
        "sample.py:5 session_grant",
        "sample.py:9 session_grant",
    ]
    assert _constructions(sample) == 1


@pytest.mark.parametrize(
    "source",
    [
        "session_grant, x = forge(), 1",
        "[x, *session_grant] = forge()",
        # A decision does not make an unpacked target a plain local.
        "session_grant, x = decide_session_grant('u', host_profile=p)",
        "session_grant: object",
        "session_grant += forge()",
        "(session_grant := forge())",
        "for session_grant in forge(): ...",
        "async def f():\n    async for session_grant in forge(): ...",
        "with forge() as session_grant: ...",
        "with forge() as (session_grant, x): ...",
        "from elsewhere import forged as session_grant",
        "from elsewhere import session_grant",
        "import elsewhere as session_grant",
        "import session_grant.sub",
        "def write(session_grant=forge()): ...",
        "def write(*, session_grant): ...",
        "def write(*session_grant): ...",
        "write = lambda session_grant=forge(): session_grant",
        "[session_grant for session_grant in forge()]",
        "{k: 1 for k, session_grant in forge()}",
        "def session_grant(): ...",
        "class session_grant: ...",
        "try: ...\nexcept Exception as session_grant: ...",
        "match forge():\n    case session_grant: ...",
        "match forge():\n    case [*session_grant]: ...",
        "match forge():\n    case {**session_grant}: ...",
    ],
)
def test_the_walk_sees_every_binding_of_the_grant_name(source: str):
    found = _foreign_grants(ast.parse(source), "sample.py")
    assert len(found) == 1
    assert found[0].endswith(" session_grant")


@pytest.mark.parametrize(
    "source",
    [
        "session_grant = decide_session_grant('u', host_profile=p)",
        "session_grant: object = decide_session_grant('u', host_profile=p)",
        "(session_grant := decide_session_grant('u', host_profile=p))",
        "store.create_session(data, grant=session_grant)",
        "store.add_account(sid, data, grant=decide_session_grant('u', host_profile=p))",
        # Binds ``auth``, not the grant's name.
        "import auth.session_grant",
        "from auth.session_grant import decide_session_grant",
    ],
)
def test_the_walk_accepts_the_forms_the_writers_use(source: str):
    assert _foreign_grants(ast.parse(source), "sample.py") == []


_DECISION_CALL = "session_grant = decide_session_grant('u', host_profile=p)\n"


@pytest.mark.parametrize(
    ("source", "definitions", "unsourced"),
    [
        ("from auth.session_grant import decide_session_grant\n", 0, False),
        ("from auth.session_grant import SessionGrant, decide_session_grant\n", 0, False),
        # Defined in the module itself.
        ("def decide_session_grant(user_id, *, host_profile): ...\n", 1, True),
        ("async def decide_session_grant(user_id, *, host_profile): ...\n", 1, True),
        ("decide_session_grant = forge\n", 1, True),
        # Defined over the import.
        (
            "from auth.session_grant import decide_session_grant\n"
            "def decide_session_grant(user_id, *, host_profile): ...\n",
            1,
            False,
        ),
        # From elsewhere, or not bound here at all.
        ("from elsewhere import decide_session_grant\n", 1, True),
        ("from elsewhere import forge as decide_session_grant\n", 1, True),
        ("from auth.session_grant import forge as decide_session_grant\n", 1, True),
        ("from .auth.session_grant import decide_session_grant\n", 1, True),
        ("from auth.session_grant import decide_session_grant as decide\n", 0, True),
        ("from elsewhere import *\n", 0, True),
    ],
)
def test_the_walk_tells_the_decision_from_a_namesake(
    source: str, definitions: int, unsourced: bool
):
    tree = ast.parse(source + _DECISION_CALL)
    assert _foreign_grants(tree, "sample.py") == []  # the form alone does not tell
    assert _decision_definitions(tree) == definitions
    assert bool(_unsourced_decisions(tree, "sample.py")) is unsourced


def test_the_walk_sees_a_decision_taken_from_an_object():
    sample = (
        "from auth.session_grant import decide_session_grant\n"
        "store.create_session(data, grant=forge.decide_session_grant('u', host_profile=p))\n"
    )
    assert _unsourced_decisions(ast.parse(sample), "sample.py") == [
        "sample.py:2 decide_session_grant"
    ]
