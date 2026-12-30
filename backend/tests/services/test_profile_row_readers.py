"""Who reads the kind of a loaded row to decide without a refusal (#3396).

``is_profile_row`` answers and refuses nothing, so a call is a decision of its
own. In the membership, ownership, deletion and sharing entries only the two
loops of the account erasure make one: a workspace of a host profile is never
handed on. No database.
"""

from __future__ import annotations

import ast
from collections import Counter

import pytest

from tests.services.test_workspace_kind_structure import _tree, _walk

FILES = (
    "api/routes/invitations.py",
    "api/routes/share_keys.py",
    "services/account_erasure_service.py",
    "services/agent_registry_service.py",
    "services/connector_provisioning.py",
    "services/invitation_service.py",
    "services/resource_token_policy.py",
    "services/workspace_ownership_service.py",
    "services/workspace_service.py",
)

READERS = {
    ("services/account_erasure_service.py", "_check_no_blocking_workspace_transfers"): 1,
    ("services/account_erasure_service.py", "_handle_owned_workspaces"): 1,
}


def _readers(tree: ast.AST) -> Counter[str]:
    """function -> its calls of ``is_profile_row``."""
    return Counter(
        function
        for node, function in _walk(tree)
        if isinstance(node, ast.Call)
        and "is_profile_row" in (getattr(node.func, "id", None), getattr(node.func, "attr", None))
    )


def test_only_the_erasure_reads_the_kind_of_a_row() -> None:
    found = {
        (file, function): count
        for file in FILES
        for function, count in _readers(_tree(file)).items()
    }
    assert found == READERS


@pytest.mark.parametrize("call", ["is_profile_row(ws)", "workspace_kind.is_profile_row(ws)"])
def test_the_scan_sees_a_call(call: str) -> None:
    source = f"def f():\n    if not admins or {call}:\n        pass\nis_standard(ws)\n"
    assert _readers(ast.parse(source)) == {"f": 1}
