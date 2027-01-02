"""Tests for the LanceDB SQL filter builder + FTS text builder.

Pure-Python — does NOT require lancedb. Exercises the security-critical filter
string construction (isolation, escaping, injection resistance) and the
weighted FTS text assembly, independent of any LanceDB I/O.
"""

import pytest

from db.lance_store import (
    _build_search_text,
    _sql_str,
    build_lance_filter,
)
from tests._tag_group_cases import CASES, ROWS
from utils.tag_normalize import TAG_GROUPS_FILTER_KEY

WS = "11111111-1111-1111-1111-111111111111"
CTX = "22222222-2222-2222-2222-222222222222"
CTX2 = "33333333-3333-3333-3333-333333333333"
# user_id is the OAuth2 `sub`, NOT a UUID (e.g. "google-oauth2|123").
USER = "google-oauth2|123"


# -- _sql_str escaping -------------------------------------------------------
def test_sql_str_quotes_value():
    assert _sql_str("abc") == "'abc'"


def test_sql_str_escapes_single_quotes():
    assert _sql_str("a'b") == "'a''b'"
    assert _sql_str("' OR 1=1 --") == "''' OR 1=1 --'"


# -- isolation core ----------------------------------------------------------
def test_basic_isolation():
    where = build_lance_filter(WS, CTX, USER)
    assert where == (f"workspace_id = '{WS}' AND context_id = '{CTX}' AND user_id = '{USER}'")


def test_shared_context_omits_user():
    where = build_lance_filter(WS, CTX, USER, is_shared_context=True)
    assert "user_id" not in where
    assert where == f"workspace_id = '{WS}' AND context_id = '{CTX}'"


def test_context_list_uses_in():
    where = build_lance_filter(WS, [CTX, CTX2], USER)
    assert f"context_id IN ('{CTX}', '{CTX2}')" in where


def test_user_id_with_quote_is_escaped():
    where = build_lance_filter(WS, CTX, "a'b")
    assert "user_id = 'a''b'" in where


# -- isolation validation ----------------------------------------------------
def test_invalid_workspace_id_raises():
    with pytest.raises(ValueError):
        build_lance_filter("not-a-uuid", CTX, USER)


def test_invalid_context_id_raises():
    with pytest.raises(ValueError):
        build_lance_filter(WS, "not-a-uuid", USER)


def test_invalid_context_id_in_list_raises():
    with pytest.raises(ValueError):
        build_lance_filter(WS, [CTX, "bad"], USER)


# -- metadata filters --------------------------------------------------------
def test_scope_and_type():
    where = build_lance_filter(WS, CTX, USER, filters={"scope": "persistent", "type": "code"})
    assert "scope = 'persistent'" in where
    assert "type = 'code'" in where


def test_importance_range():
    where = build_lance_filter(WS, CTX, USER, filters={"importance": {"gte": 0.5, "lte": 0.9}})
    assert "importance >= 0.5" in where
    assert "importance <= 0.9" in where


def test_importance_gt_lt():
    where = build_lance_filter(WS, CTX, USER, filters={"importance": {"gt": 0.1, "lt": 0.8}})
    assert "importance > 0.1" in where
    assert "importance < 0.8" in where


def test_tags_any_is_or():
    where = build_lance_filter(WS, CTX, USER, filters={"tags": ["x", "y"]})
    assert "(array_has(tags, 'x') OR array_has(tags, 'y'))" in where


def test_tags_all_is_and():
    where = build_lance_filter(WS, CTX, USER, filters={"tags": ["x", "y"], "tags_match": "all"})
    assert "(array_has(tags, 'x') AND array_has(tags, 'y'))" in where


def test_tags_all_with_normalize_ors_the_spellings_of_one_tag():
    """#2058: the expanded spellings of one tag are one OR group, ANDed per tag."""
    where = build_lance_filter(
        WS,
        CTX,
        USER,
        filters={
            "tags": ["ログ", "デプロイ", "ろぐ"],
            "tags_match": "all",
            "tags_normalize": True,
            TAG_GROUPS_FILTER_KEY: [["ログ", "ろぐ"], ["デプロイ"]],
        },
    )
    assert (
        "((array_has(tags, 'ログ') OR array_has(tags, 'ろぐ')) AND array_has(tags, 'デプロイ'))"
    ) in where


def test_tags_all_with_normalize_and_no_variants_is_unchanged():
    plain = {"tags": ["x", "y"], "tags_match": "all"}
    grouped = {**plain, "tags_normalize": True, TAG_GROUPS_FILTER_KEY: [["x"], ["y"]]}
    assert build_lance_filter(WS, CTX, USER, filters=grouped) == (
        build_lance_filter(WS, CTX, USER, filters=plain)
    )


def test_tags_all_with_normalize_but_no_groups_requires_every_tag():
    """#2071: no fold regrouping without the widening's groups."""
    where = build_lance_filter(
        WS,
        CTX,
        USER,
        filters={"tags": ["v0.11.0", "v0.1.10"], "tags_match": "all", "tags_normalize": True},
    )
    assert "(array_has(tags, 'v0.11.0') AND array_has(tags, 'v0.1.10'))" in where


def test_tags_all_without_normalize_requires_every_spelling():
    where = build_lance_filter(
        WS, CTX, USER, filters={"tags": ["ログ", "ろぐ"], "tags_match": "all"}
    )
    assert "(array_has(tags, 'ログ') AND array_has(tags, 'ろぐ'))" in where


def test_tags_any_with_normalize_stays_one_flat_or():
    where = build_lance_filter(
        WS, CTX, USER, filters={"tags": ["ログ", "デプロイ", "ろぐ"], "tags_normalize": True}
    )
    assert (
        "(array_has(tags, 'ログ') OR array_has(tags, 'デプロイ') OR array_has(tags, 'ろぐ'))"
    ) in where


def test_tags_all_with_normalize_caps_tags_not_spellings():
    groups = [[stem] + [f"{stem}{'-' * n}" for n in range(1, 21)] for stem in ("a", "b", "c")]
    groups.append(["delta"])
    widened = [t for g in groups for t in g]
    where = build_lance_filter(
        WS,
        CTX,
        USER,
        filters={"tags": widened, "tags_match": "all", TAG_GROUPS_FILTER_KEY: groups},
    )
    assert "AND array_has(tags, 'delta'))" in where


def test_tags_any_with_normalize_caps_tags_not_spellings():
    """#2096: a widened 'any' ORs one parenthesised group per requested tag."""
    groups = [[f"t{n}", f"t{n}-", f"t{n}--"] for n in range(20)]  # 60 spellings
    widened = [t for g in groups for t in g]
    where = build_lance_filter(
        WS,
        CTX,
        USER,
        filters={"tags": widened, "tags_normalize": True, TAG_GROUPS_FILTER_KEY: groups},
    )
    for tag in widened:
        assert f"array_has(tags, '{tag}')" in where
    assert (
        "OR (array_has(tags, 't19') OR array_has(tags, 't19-') OR array_has(tags, 't19--')))"
    ) in where
    assert " AND array_has(tags, 't" not in where


def test_tags_any_with_groups_caps_groups_and_ignores_strangers():
    # The first group names a tag the filter lacks; it still counts toward the cap.
    groups = [["t0", "evil"]] + [[f"t{n}", f"t{n}-"] for n in range(60)]
    widened = [t for g in groups[1:] for t in g]
    where = build_lance_filter(
        WS, CTX, USER, filters={"tags": widened, TAG_GROUPS_FILTER_KEY: groups}
    )
    assert "evil" not in where
    assert "array_has(tags, 't48-')" in where
    assert "'t49'" not in where


def test_tags_any_with_groups_emits_each_spelling_once():
    groups = [["a", "x"], ["b", "x"], ["x"]]
    where = build_lance_filter(
        WS, CTX, USER, filters={"tags": ["a", "b", "x"], TAG_GROUPS_FILTER_KEY: groups}
    )
    assert "((array_has(tags, 'a') OR array_has(tags, 'x')) OR array_has(tags, 'b'))" in where


def test_tags_any_with_groups_has_a_total_bound():
    groups = [[f"t{n}"] + [f"t{n}{'-' * k}" for k in range(1, 50)] for n in range(50)]
    widened = [t for g in groups for t in g]
    where = build_lance_filter(
        WS, CTX, USER, filters={"tags": widened, TAG_GROUPS_FILTER_KEY: groups}
    )
    assert where.count("array_has(tags, ") == 50 * 21


def test_tag_value_is_escaped():
    where = build_lance_filter(WS, CTX, USER, filters={"tags": ["a'b"]})
    assert "array_has(tags, 'a''b')" in where


def test_invalid_tags_match_raises():
    with pytest.raises(ValueError, match="tags_match"):
        build_lance_filter(WS, CTX, USER, filters={"tags": ["x"], "tags_match": "maybe"})


def test_empty_tags_list_ignored():
    where = build_lance_filter(WS, CTX, USER, filters={"tags": []})
    assert "array_has" not in where


# -- tag_groups: OR inside a group, AND between groups -------------------------
def test_tag_groups_are_one_or_clause_each():
    where = build_lance_filter(WS, CTX, USER, filters={"tag_groups": [["A", "B", "A"], ["C"]]})
    assert where.endswith(
        " AND ((array_has(tags, 'A') OR array_has(tags, 'B')) AND array_has(tags, 'C'))"
    )
    assert f"workspace_id = '{WS}' AND context_id = '{CTX}' AND user_id = '{USER}'" in where


def test_one_tag_group_cannot_break_out_of_the_isolation():
    where = build_lance_filter(WS, CTX, USER, filters={"tag_groups": [["A", "x') OR ('1'='1"]]})
    assert where.endswith(" AND ((array_has(tags, 'A') OR array_has(tags, 'x'') OR (''1''=''1')))")


@pytest.mark.parametrize("value", [None, [], [[]], ["A"], [["A"], [" "]], "A", [["A"]] * 11])
def test_malformed_tag_groups_raise_and_never_widen(value):
    with pytest.raises(ValueError, match="^tag_groups"):
        build_lance_filter(WS, CTX, USER, filters={"tag_groups": value})


def test_tag_groups_not_beside_the_flat_keys():
    with pytest.raises(ValueError, match="cannot be combined"):
        build_lance_filter(WS, CTX, USER, filters={"tag_groups": [["A"]], "tags": ["A"]})


def test_the_internal_groups_alone_are_still_no_filter():
    where = build_lance_filter(WS, CTX, USER, filters={TAG_GROUPS_FILTER_KEY: [["A"]]})
    assert "array_has" not in where


@pytest.mark.parametrize("case", CASES)
def test_the_shared_tag_group_cases_on_a_real_table(tmp_path, case):
    lancedb = pytest.importorskip("lancedb")
    pa = pytest.importorskip("pyarrow")
    groups, expected = CASES[case]
    schema = pa.schema(
        [
            ("label", pa.string()),
            ("workspace_id", pa.string()),
            ("context_id", pa.string()),
            ("user_id", pa.string()),
            ("tags", pa.list_(pa.string())),
        ]
    )
    rows = [
        {"label": label, "workspace_id": WS, "context_id": CTX, "user_id": USER, "tags": tags}
        for label, tags in ROWS.items()
    ]
    rows.append({**rows[0], "label": "another owner", "user_id": "u2", "tags": list("ABCD")})
    table = lancedb.connect(str(tmp_path)).create_table("t", rows, schema=schema)
    where = build_lance_filter(WS, CTX, USER, filters={"tag_groups": groups})
    found = table.search().where(where).limit(100).to_list()
    assert sorted(r["label"] for r in found) == sorted(expected)


def test_date_clauses():
    where = build_lance_filter(
        WS,
        CTX,
        USER,
        filters={"created_after": "2026-01-01T00:00:00Z", "updated_before": "2026-06-01T00:00:00Z"},
    )
    assert "created_at >= '2026-01-01T00:00:00Z'" in where
    assert "updated_at <= '2026-06-01T00:00:00Z'" in where


def test_non_string_date_raises():
    with pytest.raises(ValueError):
        build_lance_filter(WS, CTX, USER, filters={"created_after": 12345})


# -- FTS text builder (field weighting via repetition) -----------------------
def test_search_text_weights_summary_and_context_double():
    payload = {
        "summary_tokens": "alpha",
        "context_summary_tokens": "beta",
        "content_tokens": "gamma",
        "summary_reading": "アルファ",
    }
    text = _build_search_text(payload)
    tokens = text.split()
    assert tokens.count("alpha") == 2  # summary weight 2.0
    assert tokens.count("beta") == 2  # context_summary weight 2.0
    assert tokens.count("gamma") == 1  # content weight 1.0
    assert "アルファ" in tokens  # reading fallback included


def test_search_text_empty_payload():
    assert _build_search_text({}) == ""


# -- importance range consistency (mirrors the Qdrant 4xx validation) --------
def test_importance_inverted_gte_lte_raises():
    with pytest.raises(ValueError, match="gte"):
        build_lance_filter(WS, CTX, USER, filters={"importance": {"gte": 0.9, "lte": 0.1}})


def test_importance_inverted_gt_lt_raises():
    with pytest.raises(ValueError, match="gt"):
        build_lance_filter(WS, CTX, USER, filters={"importance": {"gt": 0.8, "lt": 0.2}})


# -- date normalization: any offset is converted to canonical UTC '...Z' -----
def test_date_offset_normalized_to_utc():
    where = build_lance_filter(
        WS, CTX, USER, filters={"created_after": "2026-06-01T09:00:00+09:00"}
    )
    assert "created_at >= '2026-06-01T00:00:00Z'" in where  # 09:00+09:00 == 00:00Z


def test_date_malformed_raises():
    with pytest.raises(ValueError):
        build_lance_filter(WS, CTX, USER, filters={"created_after": "not-a-date"})


# -- shared context still applies metadata filters (only user_id is dropped) -
def test_shared_context_keeps_metadata_filters():
    where = build_lance_filter(
        WS, CTX, USER, is_shared_context=True, filters={"tags": ["x"], "scope": "persistent"}
    )
    assert "user_id" not in where
    assert "array_has(tags, 'x')" in where
    assert "scope = 'persistent'" in where


# -- #1229: score_threshold parity with the Qdrant path ----------------------
class _StubQuery:
    def __init__(self, rows):
        self._rows = rows

    def metric(self, _name):
        return self

    def where(self, _clause, prefilter=True):
        return self

    def limit(self, _n):
        return self

    def to_list(self):
        return self._rows


class _StubTable:
    def __init__(self, rows):
        self._rows = rows

    def search(self, _vector, vector_column_name="vector"):
        return _StubQuery(self._rows)


@pytest.mark.asyncio
async def test_search_semantic_enforces_score_threshold():
    """#1229: LanceDB has no server-side score_threshold; the same
    filters={'score_threshold': X} contract as the Qdrant path must be
    enforced post-hoc (score = 1 - cosine _distance)."""
    from db.lance_store import LanceVectorStore

    store = LanceVectorStore.__new__(LanceVectorStore)
    rows = [
        {"id": "hi", "_distance": 0.05, "payload_json": "{}"},  # score 0.95
        {"id": "lo", "_distance": 0.45, "payload_json": "{}"},  # score 0.55
    ]
    store._open = lambda _name, dim=0: _StubTable(rows)

    out = await store.search_semantic(USER, [0.1], WS, CTX, filters={"score_threshold": 0.92})
    assert [r["id"] for r in out] == ["hi"]

    out_nofilter = await store.search_semantic(USER, [0.1], WS, CTX)
    assert [r["id"] for r in out_nofilter] == ["hi", "lo"]


@pytest.mark.asyncio
async def test_search_semantic_invalid_score_threshold_is_a_value_error():
    """#1229 review: junk score_threshold from the free-form recall filters
    must raise ValueError before any table access (4xx, not a bare
    TypeError 500)."""
    from db.lance_store import LanceVectorStore

    store = LanceVectorStore.__new__(LanceVectorStore)
    store._open = lambda _name, dim=0: _StubTable([])

    with pytest.raises(ValueError, match="score_threshold"):
        await store.search_semantic(USER, [0.1], WS, CTX, filters={"score_threshold": "0.92"})


@pytest.mark.asyncio
async def test_search_semantic_enforces_near_post_filter():
    """#1332: LanceDB has no server-side geo filter; filters={'near': ...}
    draws the same circle as Qdrant's geo_radius via the shared-sphere
    haversine, post-hoc. Rows without a complete location never match."""
    import json as _json

    from db.lance_store import LanceVectorStore

    store = LanceVectorStore.__new__(LanceVectorStore)
    rows = [
        {
            "id": "inside",
            "_distance": 0.05,
            "payload_json": _json.dumps({"location": {"lat": 51.4779, "lon": 0.00005}}),
        },
        {
            "id": "outside",
            "_distance": 0.06,
            "payload_json": _json.dumps({"location": {"lat": 51.4779, "lon": 1.0}}),
        },
        {"id": "no-location", "_distance": 0.07, "payload_json": "{}"},
    ]
    store._open = lambda _name, dim=0: _StubTable(rows)

    out = await store.search_semantic(
        USER, [0.1], WS, CTX, filters={"near": {"lat": 51.4779, "lon": 0.0, "radius_m": 10}}
    )
    assert [r["id"] for r in out] == ["inside"]

    out_nofilter = await store.search_semantic(USER, [0.1], WS, CTX)
    assert [r["id"] for r in out_nofilter] == ["inside", "outside", "no-location"]


@pytest.mark.asyncio
async def test_search_semantic_malformed_near_is_a_value_error():
    """#1332: like score_threshold (#1229), a present-but-broken near must
    raise before any table access — never be silently dropped."""
    from db.lance_store import LanceVectorStore

    store = LanceVectorStore.__new__(LanceVectorStore)
    store._open = lambda _name, dim=0: _StubTable([])

    with pytest.raises(ValueError, match="lat"):
        await store.search_semantic(USER, [0.1], WS, CTX, filters={"near": {"lat": 95, "lon": 0}})


async def test_delete_user_points_removes_rows_across_collections():
    """#1336 Gap: GDPR erasure must work on the Lance backend too — the
    NotImplementedError left erased users' vectors at rest."""
    from db.lance_store import LanceVectorStore

    deleted_filters: list[tuple[str, str]] = []

    class _DeletableTable:
        def __init__(self, name: str, rows: int):
            self._name = name
            self._rows = rows

        def count_rows(self, filter=None):  # noqa: A002 - lancedb API name
            return self._rows

        def delete(self, where):
            deleted_filters.append((self._name, where))

    tables = {"kagura_memories": _DeletableTable("kagura_memories", 3)}

    store = LanceVectorStore.__new__(LanceVectorStore)
    store._lock = __import__("threading").Lock()
    store._open = lambda name, dim=0: tables.get(name)
    store._collection_names = lambda: list(tables)

    result = await store.delete_user_points("google-oauth2|erased")

    assert result == {"kagura_memories": 3}
    assert len(deleted_filters) == 1
    name, where = deleted_filters[0]
    assert name == "kagura_memories"
    assert "user_id = 'google-oauth2|erased'" in where


@pytest.mark.asyncio
async def test_search_semantic_enforces_within_post_filter():
    """#1335: geofence polygon on the LanceDB leg — same post-hoc parity
    contract as near (#1332)."""
    import json as _json

    from db.lance_store import LanceVectorStore

    store = LanceVectorStore.__new__(LanceVectorStore)
    rows = [
        {
            "id": "inside",
            "_distance": 0.05,
            "payload_json": _json.dumps({"location": {"lat": 0.5, "lon": 0.5}}),
        },
        {
            "id": "outside",
            "_distance": 0.06,
            "payload_json": _json.dumps({"location": {"lat": 2.0, "lon": 2.0}}),
        },
        {"id": "no-location", "_distance": 0.07, "payload_json": "{}"},
    ]
    store._open = lambda _name, dim=0: _StubTable(rows)

    out = await store.search_semantic(
        USER,
        [0.1],
        WS,
        CTX,
        filters={
            "within": {
                "polygon": [
                    {"lat": 0.0, "lon": 0.0},
                    {"lat": 0.0, "lon": 1.0},
                    {"lat": 1.0, "lon": 1.0},
                    {"lat": 1.0, "lon": 0.0},
                ]
            }
        },
    )
    assert [r["id"] for r in out] == ["inside"]
