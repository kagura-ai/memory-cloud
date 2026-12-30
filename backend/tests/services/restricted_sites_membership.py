"""Calls of the restricted-operation check in the membership, ownership,
deletion and sharing entries (#3396). Read by
``tests/services/test_workspace_kind_structure.py``."""

SITES: dict[tuple[str, str], tuple[str, ...]] = {
    ("api/routes/invitations.py", "create_invitation"): ("invitation_create",),
    ("services/invitation_service.py", "accept_invitation"): ("invitation_accept",),
    ("services/invitation_service.py", "create_invitation"): ("invitation_create",),
    ("services/workspace_ownership_service.py", "_lock_transfer_workspace"): (
        "ownership_transfer",
    ),
    ("services/workspace_ownership_service.py", "initiate_force_transfer"): ("ownership_transfer",),
    ("services/workspace_service.py", "add_member"): ("member_add",),
    ("services/workspace_service.py", "delete_workspace"): ("workspace_delete",),
    ("services/workspace_service.py", "update_member_role"): ("member_role_change",),
}
