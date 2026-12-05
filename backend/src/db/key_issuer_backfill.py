"""Mark existing API keys that were issued by someone other than their holder.

``api_keys.issued_by_user_id`` (migration f80) is set on new keys at mint. For
keys minted before it, the issuer is read from the records that name one; a
key with no such record keeps ``NULL`` (issued by its holder, as before):

1. ``PROVISIONED_BY_OWNER``: ``audit_logs`` rows
   ``member_api_key_provisioned``, a key a workspace owner provisioned for a
   member with an owner API key. The row names the key as
   ``api_key:<public id>`` (or ``api_key:<integer id>`` before public ids).
2. ``ISSUED_BY_OTHER``: the latest ``credential.issued`` operation-history
   row of the key (from v0.154.0 on), when it was recorded before ``:before``
   and its actor is another account: a key an administrator regenerated for a member,
   or a connector key an administrator rotated while the response still
   returned it. A latest issue with no actor (a departure re-key) or by the
   holder leaves the key alone. From the new code on, a rotation by someone
   other than the key's owner returns the key to nobody but its worker, yet
   still records its actor: ``:before`` (the time the new code went live)
   leaves a key whose latest issue is that recent alone. ``NULL`` reads every row (the migration, which runs
   before the new code).
3. ``CONNECTOR_KEY_MOVED``: a connector's first write key (no older key of
   the connector is left), with no issue row at all, held by someone other
   than the connector's provisioner: moved in place on the provisioner's
   departure, with the secret the provisioner had been shown. A key minted
   later (a rotation after the departure) has an older sibling and is left
   alone. Only the migration runs it: from the new code on a departure gives
   the moved key a new secret in place, which this statement cannot tell from
   the old move on a plan that records no operation history.

Plain SQL with no application imports, so the migration and the operator
command (``python -m src.cli.delegated_credentials --mark --before ...``) run
the same statements (the command the first two). Each only fills ``NULL`` values, so running them again changes
nothing already marked; the order above decides which issuer is kept when
more than one record names one.
"""

from __future__ import annotations

PROVISIONED_BY_OWNER = """
    UPDATE api_keys AS k
    SET issued_by_user_id = a.user_id
    FROM (
        SELECT DISTINCT ON (k2.id) k2.id AS key_id, al.user_id
        FROM audit_logs AS al
        JOIN api_keys AS k2
          ON al.resource = 'api_key:' || k2.public_id
          OR al.resource = 'api_key:' || k2.id::text
        WHERE al.action = 'member_api_key_provisioned'
        ORDER BY k2.id, al.created_at DESC
    ) AS a
    WHERE k.id = a.key_id
      AND k.issued_by_user_id IS NULL
      AND a.user_id <> k.user_id
"""

ISSUED_BY_OTHER = """
    UPDATE api_keys AS k
    SET issued_by_user_id = h.actor_user_id
    FROM (
        SELECT DISTINCT ON (target_id) target_id, actor_user_id, occurred_at
        FROM workspace_operation_history
        WHERE operation = 'credential.issued' AND target_id IS NOT NULL
        ORDER BY target_id, occurred_at DESC
    ) AS h
    WHERE h.target_id = k.public_id
      AND (CAST(:before AS timestamptz) IS NULL
           OR h.occurred_at < CAST(:before AS timestamptz))
      AND k.issued_by_user_id IS NULL
      AND h.actor_user_id IS NOT NULL
      AND h.actor_user_id <> k.user_id
"""

CONNECTOR_KEY_MOVED = """
    UPDATE api_keys AS k
    SET issued_by_user_id = c.created_by
    FROM workspace_connectors AS c
    WHERE c.id = k.connector_id
      AND k.issued_by_user_id IS NULL
      AND c.created_by IS NOT NULL
      AND c.created_by <> k.user_id
      AND NOT EXISTS (
          SELECT 1 FROM workspace_operation_history AS h
          WHERE h.target_id = k.public_id AND h.operation = 'credential.issued'
      )
      AND NOT EXISTS (
          SELECT 1 FROM api_keys AS older
          WHERE older.connector_id = k.connector_id
            AND older.id <> k.id
            AND older.created_at < k.created_at
      )
"""

MIGRATION_STATEMENTS: tuple[str, ...] = (
    PROVISIONED_BY_OWNER,
    ISSUED_BY_OTHER,
    CONNECTOR_KEY_MOVED,
)
"""What migration f80 runs, in order (``:before`` bound to ``NULL``)."""

MARK_STATEMENTS: tuple[str, ...] = (PROVISIONED_BY_OWNER, ISSUED_BY_OTHER)
"""What ``delegated_credentials --mark`` runs, in order (``:before`` required)."""
