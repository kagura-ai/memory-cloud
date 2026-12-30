"""Call sites of the restricted-operation checks in the operator and billing entries (#3394)."""

SITES: dict[tuple[str, str], tuple[str, ...]] = {
    ("api/routes/admin_plans.py", "update_workspace_plan"): ("plan_change",),
    ("api/routes/admin_plans.py", "update_workspace_eligible_on_grant"): (
        "integration_eligibility_change",
    ),
    ("api/routes/admin_plans.py", "update_workspace_quotas"): ("addon_grant",),
    ("api/routes/admin_plans.py", "update_workspace_spend_cap"): ("spend_cap_change",),
}
