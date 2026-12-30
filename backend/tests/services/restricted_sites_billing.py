"""Call sites of the restricted-operation checks in the operator and billing entries (#3394)."""

SITES: dict[tuple[str, str], tuple[str, ...]] = {
    ("api/routes/admin_plans.py", "update_workspace_plan"): ("plan_change",),
    ("api/routes/admin_plans.py", "update_workspace_eligible_on_grant"): (
        "integration_eligibility_change",
    ),
    ("api/routes/admin_plans.py", "update_workspace_quotas"): ("addon_grant",),
    ("api/routes/admin_plans.py", "update_workspace_spend_cap"): ("spend_cap_change",),
    ("api/routes/internal_billing.py", "set_workspace_plan_from_billing"): ("plan_change",),
    ("services/integration_entitlements.py", "apply_integration_entitlements"): (
        "billing_entitlement_change",
    ),
    ("api/routes/billing_handoff.py", "mint_billing_handoff"): ("billing_handoff",),
    ("services/sync_setup_handoff.py", "create_setup_handoff"): ("feed_setup",),
    ("services/sync_installations.py", "create_authorization"): ("feed_setup",),
}
