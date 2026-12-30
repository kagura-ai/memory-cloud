"""The kind of a workspace (#3378).

A workspace is of the standard kind (``workspaces.host_profile_id`` IS NULL) or
belongs to one host profile (``config/host_profiles.py``). One function writes
the column, ``services.profile_workspace.ensure_profile_workspace`` (#3384);
nothing calls it in this release, so every workspace a deployment creates is
standard. The kind is read from the column alone, never from the
``HOST_PROFILES`` setting: a workspace keeps its kind when its profile leaves
the setting, and an empty setting does not skip the check. ``Workspace.kind``
is the same reading for a loaded row.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.sql.elements import ColumnElement

from models.auth import Workspace


def is_standard(ws: Any = Workspace) -> ColumnElement[bool]:
    """SQL: ``ws`` (``Workspace`` or an alias of it) is of the standard kind."""
    return ws.host_profile_id.is_(None)
