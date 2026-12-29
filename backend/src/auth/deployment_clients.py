"""Which ``oauth_clients`` rows are deployment-defined clients (#3262).

A deployment-defined client is configured in ``OAUTH_DEPLOYMENT_CLIENTS``
(``config.oauth_deployment_clients``) and stored as a marked system row:
provider :data:`DEPLOYMENT_PROVIDER`, no owner, no workspace, and
:data:`DEPLOYMENT_SECRET_PLACEHOLDER` in ``client_secret_hash``. The row
exists for the foreign keys, joins and names that key on a client; the
client's secret, redirect URIs, auth method, grant types and scope are taken
from the settings entry of the running process at every check.

The rule (:func:`deployment_check`):

1. A marked, ownerless, workspace-less row whose id is configured is the
   deployment client and is checked against its entry.
2. A marked row whose id is not configured (removed from the settings), or
   that has an owner or a workspace, fails every check.
3. An unmarked row whose id is configured fails every check (startup refuses
   that collision; this covers a row written between two starts).
4. Any other row is not governed here: the model's own checks apply as before.

So a row and an entry must agree or nothing authenticates: a stored client
can never answer for a configured id, and a marked row never acts without the
operator's current configuration.

This module imports no model, so the model can import it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from config.oauth_deployment_clients import DeploymentClient
from config.settings import get_settings

#: ``oauth_clients.provider`` of a deployment-defined client. No API can store
#: it: manual creation has a provider pattern, DCR an allowlist, and PUT cannot
#: change the provider.
DEPLOYMENT_PROVIDER = "deployment"

#: Stored in ``client_secret_hash`` of a deployment row. Not a hex digest, so no
#: secret's SHA-256 can equal it, and a database dump holds nothing derived from
#: the secret.
DEPLOYMENT_SECRET_PLACEHOLDER = "deployment-client:secret-not-stored"  # noqa: S105


@dataclass(frozen=True)
class DeploymentGate:
    """The rule's answer for one client row.

    Attributes:
        governed: The deployment rule decides this row's checks (cases 1-3).
        entry: The settings entry the row is checked against (case 1 only);
            ``None`` with ``governed`` means every check fails.
    """

    governed: bool
    entry: DeploymentClient | None = None


_NOT_GOVERNED = DeploymentGate(governed=False)
_REFUSED = DeploymentGate(governed=True)


def configured_deployment_client(client_id: str) -> DeploymentClient | None:
    """The settings entry for ``client_id`` (exact match), or None."""
    for entry in get_settings().oauth_deployment_client_list:
        if entry.client_id == client_id:
            return entry
    return None


def is_deployment_row(client: Any) -> bool:
    """Whether ``client`` carries the deployment marker (whatever its owner)."""
    return getattr(client, "provider", None) == DEPLOYMENT_PROVIDER


def is_deployment_system_row(client: Any) -> bool:
    """Whether ``client`` is a row the startup sync wrote (#3381).

    The marker, no owner and no workspace: the stored columns only. It does
    not ask whether the id is still configured (:func:`deployment_check` does,
    for every security check), so the row of a client the operator removed
    from the settings is still a system row. ``client`` is anything with
    ``provider``, ``owner_id`` and ``workspace_id`` (an ``OAuth2Client`` or a
    result row of those columns); a missing attribute is not a system row.
    """
    missing = object()
    return (
        is_deployment_row(client)
        and getattr(client, "owner_id", missing) is None
        and getattr(client, "workspace_id", missing) is None
    )


def deployment_check(client: Any) -> DeploymentGate:
    """Apply the rule in the module docstring to ``client`` (an ``OAuth2Client``).

    With nothing configured an unmarked row costs one attribute comparison and
    a lookup in an empty tuple.
    """
    marked = is_deployment_row(client)
    entry = configured_deployment_client(getattr(client, "client_id", "") or "")
    if not marked:
        return _NOT_GOVERNED if entry is None else _REFUSED
    if entry is None:
        return _REFUSED
    if getattr(client, "owner_id", None) is not None:
        return _REFUSED
    if getattr(client, "workspace_id", None) is not None:
        return _REFUSED
    return DeploymentGate(governed=True, entry=entry)
