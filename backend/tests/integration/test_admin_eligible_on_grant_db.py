"""``PUT /api/v1/admin/plans/workspaces/{id}/eligible-on-grant`` on real rows (#3114).

The permission is set and cleared by a system administrator, shown in the
admin read models (list row, one row, quota detail), written to the plan
change audit log as a row whose plan stays the same, and kept when the plan
or its source changes.
"""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.auth import PlanChange, Workspace

from ._admin_helpers import make_user, make_workspace
from ._admin_http import ADMIN_PRINCIPAL, admin_http


@pytest_asyncio.fixture(autouse=True)
async def _acting_admin_account(acting_accounts) -> None:
    """The acting admin is a real account (#3198): an admin write locks its
    actor's ``users`` row and refuses an id with none."""
    await acting_accounts("admin_runner")


pytestmark = pytest.mark.asyncio

BASE = "/api/v1/admin/plans/workspaces"


async def _workspace(db_session: AsyncSession, plan_name: str = "promax") -> Workspace:
    user = make_user(name="Permission Owner")
    db_session.add(user)
    await db_session.flush()
    workspace = make_workspace(owner_user_id=user.user_id, plan_name=plan_name)
    db_session.add(workspace)
    await db_session.commit()
    return workspace


async def _audit_rows(db_session: AsyncSession, workspace: Workspace | UUID) -> list[PlanChange]:
    wid = workspace if isinstance(workspace, UUID) else workspace.id
    return list(
        (
            await db_session.execute(
                select(PlanChange).where(PlanChange.workspace_id == wid).order_by(PlanChange.id)
            )
        )
        .scalars()
        .all()
    )


async def test_new_workspace_starts_not_permitted_and_the_reads_show_it(
    db_session: AsyncSession,
) -> None:
    workspace = await _workspace(db_session)
    assert workspace.eligible_on_grant is False
    async with admin_http(db_session) as client:
        row = (await client.get(f"{BASE}/{workspace.id}")).json()
        quotas = (await client.get(f"{BASE}/{workspace.id}/quotas")).json()
    assert row["eligible_on_grant"] is False
    assert quotas["eligible_on_grant"] is False


async def test_set_and_clear_write_one_audit_row_each(db_session: AsyncSession) -> None:
    workspace = await _workspace(db_session)
    # The route's rollback on "unchanged" expires the shared test session's rows.
    wid = workspace.id
    async with admin_http(db_session) as client:
        set_response = await client.put(
            f"{BASE}/{wid}/eligible-on-grant",
            json={"eligible_on_grant": True, "reason": "comp grant"},
        )
        assert set_response.status_code == 200, set_response.text
        assert set_response.json() == {
            "message": "Permission set",
            "eligible_on_grant": True,
            "changed": True,
        }
        row = (await client.get(f"{BASE}/{wid}")).json()
        assert row["eligible_on_grant"] is True
        quotas = (await client.get(f"{BASE}/{wid}/quotas")).json()
        assert quotas["eligible_on_grant"] is True

        # The same value again: nothing changes, no audit row.
        again = await client.put(
            f"{BASE}/{wid}/eligible-on-grant", json={"eligible_on_grant": True}
        )
        assert again.status_code == 200, again.text
        assert again.json()["changed"] is False

        cleared = await client.put(
            f"{BASE}/{wid}/eligible-on-grant", json={"eligible_on_grant": False}
        )
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["eligible_on_grant"] is False
        audit = (await client.get("/api/v1/admin/plans/audit", params={"workspace_id": wid})).json()

    rows = await _audit_rows(db_session, wid)
    assert [(r.old_eligible_on_grant, r.new_eligible_on_grant) for r in rows] == [
        (False, True),
        (True, False),
    ]
    assert all(r.old_plan == r.new_plan == "promax" for r in rows)
    assert all(r.changed_by == ADMIN_PRINCIPAL["user_id"] for r in rows)
    assert [r.reason for r in rows] == ["comp grant", None]
    # The audit API shows them newest first.
    assert [(e["old_eligible_on_grant"], e["new_eligible_on_grant"]) for e in audit] == [
        (True, False),
        (False, True),
    ]
    assert audit[1]["reason"] == "comp grant"


async def test_value_is_kept_when_the_plan_and_its_source_change(
    db_session: AsyncSession,
) -> None:
    workspace = await _workspace(db_session)
    async with admin_http(db_session) as client:
        await client.put(
            f"{BASE}/{workspace.id}/eligible-on-grant", json={"eligible_on_grant": True}
        )
        for plan in ("pro", "promax"):
            response = await client.put(f"{BASE}/{workspace.id}/plan", json={"plan_name": plan})
            assert response.status_code == 200, response.text
        row = (await client.get(f"{BASE}/{workspace.id}")).json()
    assert row["eligible_on_grant"] is True
    # Plan change rows leave the permission columns NULL.
    rows = await _audit_rows(db_session, workspace)
    assert [(r.old_eligible_on_grant, r.new_eligible_on_grant) for r in rows] == [
        (False, True),
        (None, None),
        (None, None),
    ]

    # A source change (as a billing delivery writes it) keeps it too.
    workspace.entitlement_source = "external_billing"
    await db_session.commit()
    await db_session.refresh(workspace)
    assert workspace.eligible_on_grant is True


async def test_permission_can_be_set_on_any_plan(db_session: AsyncSession) -> None:
    """Stored whatever the plan: it applies once the workspace holds a granted Max."""
    workspace = await _workspace(db_session, plan_name="free")
    async with admin_http(db_session) as client:
        response = await client.put(
            f"{BASE}/{workspace.id}/eligible-on-grant", json={"eligible_on_grant": True}
        )
    assert response.status_code == 200, response.text
    (row,) = await _audit_rows(db_session, workspace)
    assert (row.old_plan, row.new_plan) == ("free", "free")


async def test_unknown_soft_deleted_and_invalid_bodies(db_session: AsyncSession) -> None:
    user = make_user()
    db_session.add(user)
    await db_session.flush()
    deleted = make_workspace(owner_user_id=user.user_id, soft_deleted=True)
    db_session.add(deleted)
    await db_session.commit()
    async with admin_http(db_session) as client:
        for workspace_id in (uuid4(), deleted.id):
            response = await client.put(
                f"{BASE}/{workspace_id}/eligible-on-grant", json={"eligible_on_grant": True}
            )
            assert response.status_code == 404, response.text
        for body in (
            {},
            {"eligible_on_grant": "maybe"},
            {"eligible_on_grant": True, "reason": "a\x00"},
        ):
            workspace = await _workspace(db_session)
            response = await client.put(f"{BASE}/{workspace.id}/eligible-on-grant", json=body)
            assert response.status_code == 422, response.text
            assert await _audit_rows(db_session, workspace) == []
