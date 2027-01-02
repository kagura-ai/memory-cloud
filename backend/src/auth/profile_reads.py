"""Which workspace a read of a person's own data is confined to.

On an additional host profile the reads of ``auth.profile_route_scope``
(``PROFILE_READ_ROUTES``) answer one workspace: the live one of this account
and this profile, which the session dependency looks up on every request. It is
handed to the services the way the workspace of a workspace-scoped API key is:
a target of another workspace is not found. This comes on top of the rule of
the request's side (``services.workspace_side``). On the default profile the
value is the one of the key, as before.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from services.workspace_side import additional_profile
from utils.exceptions import NotFoundException


def read_workspace(user: Mapping[str, Any]) -> Any:
    """The workspace the read stays in; None for no confinement (default profile only).

    Args:
        user: The principal the request's auth dependency built.

    Raises:
        NotFoundException: On an additional profile the account has no live
            workspace. There is no other one to fall back to.
    """
    if additional_profile() is None:
        return user.get("api_key_workspace_id")
    workspace_id = user.get("current_workspace_id")
    if not isinstance(workspace_id, UUID):
        raise NotFoundException("Workspace")
    return workspace_id
