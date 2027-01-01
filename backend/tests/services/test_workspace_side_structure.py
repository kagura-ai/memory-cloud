"""Who reads a membership or a current workspace says how the host is asked (#3423).

A request reaches the workspaces of its host profile only
(``services.workspace_side``). The scan finds every function under
``backend/src`` (``models/`` aside) that uses the name ``WorkspaceMember`` or an
attribute ``current_workspace_id``, and ``READERS`` classifies it: it asks
itself (``ASKS``), it runs behind a function that asked (``BEHIND``), or the
rule is not about it (``OUTSIDE``). A new reader fails until it is classified,
and so does an entry whose function is gone. Imports, annotations and code
outside a function are no readers; a class method carries its class name, a
nested function counts for the outer one.

Comparisons with ``Workspace.owner_user_id`` are another way to reach a
workspace: ``SITES`` of ``test_workspace_kind_structure.py`` lists them.
A credential that carries its workspace is a third one: ``CREDENTIALS``, by the
mapped columns. No database.
"""

from __future__ import annotations

import ast
import importlib
import pkgutil
import re
from collections.abc import Iterator
from pathlib import Path

import models
from models.auth import Base

SRC_ROOT = Path(__file__).resolve().parents[2] / "src"

ASKS = "asks services.workspace_side itself"
SIDE_NAMES = {"row_in_scope", "id_in_scope", "in_scope_clause", "key_workspace_clause"}


def _behind(check: str) -> str:
    return f"BEHIND {check}"


def _outside(reason: str) -> str:
    return f"OUTSIDE {reason}"


_ACCESS = _behind("PermissionService.check_workspace_access, asked by the route")
_CONTEXT = _behind("PermissionService.check_workspace_access, asked for the context's workspace")
_OPERATOR = _outside("An operator's view or change, whatever the host.")
_ACCOUNT = _outside("About the account as a whole, whatever its workspaces are.")
_PREPARES = _outside("Makes or repairs a workspace of its own kind.")
_COUNT = _behind("the check of the caller: a count or an order over a workspace already opened")

# One entry per line.
# fmt: off
READERS: dict[tuple[str, str], str] = {
    ("api/routes/access_events.py", "_admin_of_deleted_workspace"): ASKS,
    ("api/routes/admin.py", "_apply_user_list_filters"): _OPERATOR,
    ("api/routes/admin.py", "_attach_user_workspaces"): _OPERATOR,
    ("api/routes/admin.py", "get_user_detail"): _OPERATOR,
    ("api/routes/admin_plans.py", "_count_addon_usage"): _OPERATOR,
    ("api/routes/admin_plans.py", "get_workspace_quotas"): _OPERATOR,
    ("api/routes/contexts.py", "list_context_members"): _CONTEXT,
    ("api/routes/contexts.py", "list_contexts"): _behind("PermissionService.get_accessible_contexts"),
    ("api/routes/invitations.py", "get_member_quota"): _ACCESS,
    ("api/routes/me_workspaces.py", "_eligibility"): _behind("list_workspaces and workspace_access: a condition of theirs"),
    ("api/routes/me_workspaces.py", "list_workspaces"): ASKS,
    ("api/routes/me_workspaces.py", "workspace_access"): _ACCESS,
    ("api/routes/workspace.py", "get_workspace_member_usage"): _ACCESS,
    ("api/routes/workspace.py", "get_workspace_stats"): ASKS,
    ("api/routes/workspace_quota_usage.py", "build_workspace_quota_usage"): _COUNT,
    ("api/routes/workspaces.py", "switch_workspace"): _ACCESS,
    ("auth/api_keys.py", "bound_key_owner_holds"): ASKS,
    ("auth/api_keys.py", "key_owner_holds_workspace"): ASKS,
    ("auth/dependencies.py", "_get_user_workspace_id"): ASKS,
    ("auth/management_grants.py", "current_binding"): ASKS,
    ("auth/oauth2_server.py", "DeviceAuthorizationGrant.generate_token"): ASKS,
    ("auth/sign_in_policy.py", "count_in_scope_without_factor"): _ACCOUNT,
    ("auth/sign_in_policy.py", "load_account_state"): _ACCOUNT,
    ("cli/create_admin.py", "_create_workspace"): _OPERATOR,
    ("cli/create_admin.py", "create_admin"): _OPERATOR,
    ("cli/delete_admin.py", "_members"): _OPERATOR,
    ("cli/seed_e2e_admin.py", "seed_e2e_admin"): _OPERATOR,
    ("cli/seed_e2e_admin.py", "seed_slot_owner"): _OPERATOR,
    ("cli/sign_in_status.py", "load_accounts"): _OPERATOR,
    ("cli/transfer_context_creator.py", "_require_owner_or_admin"): _OPERATOR,
    ("mcp_server/tools/_helpers.py", "_get_workspace_member_role"): ASKS,
    ("mcp_server/tools/_workspace_binding.py", "charge_workspace"): ASKS,
    ("mcp_server/tools/_workspace_binding.py", "default_context_workspace"): ASKS,
    ("mcp_server/tools/context.py", "_create_context_workspace"): ASKS,
    ("mcp_server/tools/usage.py", "handle_get_usage"): _behind("_get_workspace_member_role, through _check_workspace_membership"),
    ("mcp_server/tools/workspaces.py", "account_workspaces"): ASKS,
    ("mcp_server/transport.py", "_get_user_workspace_id"): ASKS,
    ("mcp_server/transport.py", "mcp_asgi_app"): ASKS,
    ("services/account_erasure_service.py", "AccountErasureService._check_no_blocking_workspace_transfers"): _ACCOUNT,
    ("services/account_erasure_service.py", "AccountErasureService._delete_postgres"): _ACCOUNT,
    ("services/account_erasure_service.py", "AccountErasureService._handle_owned_workspaces"): _ACCOUNT,
    ("services/capacity_lock.py", "is_workspace_member"): _behind("the check of the caller: it chooses the text of a refusal"),
    ("services/connector_provisioning.py", "ConnectorProvisioningService.rotate_kmc_key"): _ACCESS,
    ("services/context_service.py", "ContextService._detach_context"): _CONTEXT,
    ("services/context_service.py", "ContextService._get_user_current_workspace_id"): ASKS,
    ("services/context_service.py", "ContextService._get_workspace_member"): _behind("ContextService.get_context, its only caller, which asks next"),
    ("services/context_service.py", "ContextService._handle_privacy_transition"): _CONTEXT,
    ("services/context_service.py", "ContextService.create_context"): _behind("the role check of the route and of the tool"),
    ("services/credential_default_context.py", "readable_context_options"): _behind("PermissionService.get_accessible_contexts, per workspace"),
    ("services/daily_limit_reset.py", "_refuse_unless_still_admin"): _ACCESS,
    ("services/downgrade_eligibility_service.py", "DowngradeEligibilityService.current_usage"): _COUNT,
    ("services/identity_link_service.py", "opens_contexts_as_self"): _behind("the read check of the contexts it is given"),
    ("services/identity_link_service.py", "private_context_takeovers"): _ACCOUNT,
    ("services/invitation_service.py", "InvitationService.accept_invitation"): _outside("The caller is no member yet; the kind itself is refused there."),
    ("services/invitation_service.py", "InvitationService.create_invitation"): _ACCESS,
    ("services/label_resolver.py", "resolve_user_labels"): _ACCESS,
    ("services/member_credentials_service.py", "MemberCredentialsService._get_workspace_owner"): _ACCESS,
    ("services/member_credentials_service.py", "MemberCredentialsService.get_workspace_role"): _ACCESS,
    ("services/memory_access_event_writer.py", "record_memory_access_event"): ASKS,
    ("services/memory_health_service.py", "MemoryHealthService._resolve_caller_scope"): ASKS,
    ("services/memory_service.py", "MemoryService._check_private_target"): _CONTEXT,
    ("services/memory_source.py", "own_oauth_client_sources"): _behind("reachable_memory_filter, in the same statement"),
    ("services/permission_service.py", "reachable_memory_filter"): ASKS,
    ("services/plan_seats.py", "_member_count"): _COUNT,
    ("services/plan_seats.py", "member_seat_suspended"): _COUNT,
    ("services/plan_seats.py", "seat_order"): _COUNT,
    ("services/plan_suspension.py", "suspended_features"): _COUNT,
    ("services/profile_workspace.py", "_create_workspace_row"): _PREPARES,
    ("services/profile_workspace.py", "owned_profile_workspace_id"): _PREPARES,
    ("services/quota_service.py", "QuotaService.check_member_quota"): _COUNT,
    ("services/request_limits.py", "session_allowance"): ASKS,
    ("services/sync_authority.py", "sync_authority"): ASKS,
    ("services/sync_feed_authority.py", "lock_membership"): _behind("the workspace of a feed credential, which a workspace of a host profile never has"),
    ("services/user_deletion_service.py", "_transfer_required"): _ACCOUNT,
    ("services/user_deletion_service.py", "delete_user_rows"): _ACCOUNT,
    ("services/user_deletion_service.py", "transfer_user_ownership"): _ACCOUNT,
    ("services/workspace_ownership_service.py", "WorkspaceOwnershipService._apply_force_transfer"): _OPERATOR,
    ("services/workspace_ownership_service.py", "WorkspaceOwnershipService.transfer_ownership"): _ACCESS,
    ("services/workspace_service.py", "WorkspaceService.add_member"): _ACCESS,
    ("services/workspace_service.py", "WorkspaceService.create_workspace"): ASKS,
    ("services/workspace_service.py", "WorkspaceService.delete_workspace"): _ACCESS,
    ("services/workspace_service.py", "WorkspaceService.ensure_personal_workspace"): _PREPARES,
    ("services/workspace_service.py", "WorkspaceService.get_context_stats"): _ACCESS,
    ("services/workspace_service.py", "WorkspaceService.get_member"): _behind("PermissionService.check_workspace_access, which calls it, and the checks of its other callers"),
    ("services/workspace_service.py", "WorkspaceService.get_workspace_stats"): _ACCESS,
    ("services/workspace_service.py", "WorkspaceService.list_members"): _ACCESS,
    ("services/workspace_service.py", "WorkspaceService.list_user_workspaces"): ASKS,
    ("services/workspace_service.py", "WorkspaceService.remove_member"): _ACCESS,
    ("services/workspace_service.py", "WorkspaceService.update_member_role"): _ACCESS,
    ("services/workspace_slots.py", "_overview"): _ACCOUNT,
    ("services/workspace_slots.py", "_paid_plans_end_plan"): _ACCOUNT,
    ("services/workspace_slots.py", "_read_owner"): _ACCOUNT,
    ("services/workspace_slots.py", "_reconcile"): _ACCOUNT,
    ("services/workspace_slots.py", "preview_selection"): _ACCOUNT,
    ("services/workspace_slots.py", "save_selection"): _ACCOUNT,
    ("services/workspace_slots.py", "seed_default_suspension"): _ACCOUNT,
}
#: Functions that ask and read neither name: the access checks and one credential.
MORE_ASKING = {
    ("auth/observation_credentials.py", "ObservationCredentialManager.verify"),
    ("services/context_service.py", "ContextService.get_context"),
    ("services/permission_service.py", "PermissionService._can_access_memory_rbac"),
    ("services/permission_service.py", "PermissionService._context_role_uncapped"),
    ("services/permission_service.py", "PermissionService.check_workspace_access"),
    ("services/permission_service.py", "PermissionService.is_workspace_member"),
}
# fmt: on

#: model -> what keeps its rows from opening a workspace of a host profile.
CREDENTIALS = {
    "APIKey": "key_owner_holds_workspace, bound_key_owner_holds; api_key_create",
    "ManagementGrant": "current_binding",
    "OAuth2Client": "Names where a registration was made; its tokens act for an account.",
    "ObservationCredential": "ObservationCredentialManager.verify",
    "ResourceToken": "resource_token_create",
    "ShareKey": "share_key_create",
    "SyncAccessToken": "feed_setup: no authorization, so no installation",
    "WorkspaceInvitation": "invitation_create, invitation_accept",
}
_SECRET = re.compile(r"^(token|(\w+_)?(key|token|secret)_hash)$")
_PLACE = re.compile(r"(^|_)(workspace_id|resource_pk|resource_id|context_id|installation_id)$")


def _functions(tree: ast.AST, prefix: str = "") -> Iterator[tuple[str, ast.AST]]:
    for node in ast.iter_child_nodes(tree):
        if isinstance(node, ast.ClassDef):
            yield from _functions(node, f"{prefix}{node.name}.")
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            yield prefix + node.name, node


def _used(node: ast.AST) -> Iterator[ast.AST]:
    """The nodes below ``node``, without its annotations."""
    for field, value in ast.iter_fields(node):
        if field in ("annotation", "returns"):
            continue
        for child in value if isinstance(value, list) else [value]:
            if isinstance(child, ast.AST):
                yield child
                yield from _used(child)


def _reads(function: ast.AST) -> bool:
    return any(
        (isinstance(node, ast.Name) and node.id == "WorkspaceMember")
        or (isinstance(node, ast.Attribute) and node.attr == "current_workspace_id")
        for node in _used(function)
    )


def _asks(function: ast.AST) -> bool:
    return any(
        isinstance(node, ast.Call) and getattr(node.func, "id", None) in SIDE_NAMES
        for node in _used(function)
    )


def _scan() -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    """The functions that read, and those that ask."""
    reading: set[tuple[str, str]] = set()
    asking: set[tuple[str, str]] = set()
    for path in sorted(SRC_ROOT.rglob("*.py")):
        file = path.relative_to(SRC_ROOT).as_posix()
        if file.startswith("models/") or file == "services/workspace_side.py":
            continue
        for name, node in _functions(ast.parse(path.read_text(encoding="utf-8"))):
            if _reads(node):
                reading.add((file, name))
            if _asks(node):
                asking.add((file, name))
    return reading, asking


def test_every_reader_is_classified() -> None:
    reading, _ = _scan()
    assert reading - READERS.keys() == set(), "classify the new readers"
    assert READERS.keys() - reading == set(), "remove the stale entries"


def test_the_functions_that_ask_are_the_ones_named() -> None:
    _, asking = _scan()
    assert asking == {site for site, verdict in READERS.items() if verdict == ASKS} | MORE_ASKING


def test_the_scan_finds_a_reader_and_no_annotation() -> None:
    source = """
from models.auth import WorkspaceMember
def annotated(member: WorkspaceMember) -> WorkspaceMember:
    found: WorkspaceMember = member
    return found
class Service:
    async def reads(self):
        def inner():
            return select(WorkspaceMember.role)
        return inner
    def current(self, user):
        return user.current_workspace_id
"""
    found = [name for name, node in _functions(ast.parse(source)) if _reads(node)]
    assert found == ["Service.reads", "Service.current"]


def test_every_credential_that_names_a_place_is_classified() -> None:
    for module in pkgutil.iter_modules(models.__path__):
        importlib.import_module(f"models.{module.name}")
    found = set()
    for mapper in Base.registry.mappers:
        columns = [column.name for column in mapper.local_table.columns]
        if any(map(_SECRET.search, columns)) and any(map(_PLACE.search, columns)):
            found.add(mapper.class_.__name__)
    found.discard("User")  # an account, not a credential of a workspace
    assert found == CREDENTIALS.keys()
