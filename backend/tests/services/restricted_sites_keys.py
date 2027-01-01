"""Calls of the restricted-operation check where an API key is made (#3423).
Read by ``tests/services/test_workspace_kind_structure.py``."""

SITES: dict[tuple[str, str], tuple[str, ...]] = {
    # The workspace of the key or of its default context, then that of a bound one.
    ("auth/api_keys.py", "create_key"): ("api_key_create", "api_key_create"),
}
