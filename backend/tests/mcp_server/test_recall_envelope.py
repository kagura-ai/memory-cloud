"""The ``recall`` MCP envelope: shape and size (Issue #1599).

``recall`` is the hottest read an agent makes, and its result is paid for in
the calling model's context window. Three things used to inflate it:

- ``related_tags[].sample_summary`` repeated, in full, summaries already
  present in ``results[]`` — up to 10 times per response
- every result serialized ``superseded_by: null`` / ``contradicts: []`` /
  ``supersede_candidate: null`` (and a null ``context_summary``), plus a
  16-digit float ``score``
- ``\\uXXXX`` escaping of all non-ASCII text (pinned in
  ``test_response_serialization.py``)

The tests drive ``_recall_envelope`` — the function the handler serializes —
rather than a copy of it, so the size budget measures what clients receive.
"""

import inspect
import json
from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest

from mcp_server.tools import memory as mcp_memory
from mcp_server.tools._helpers import _dumps
from models.schemas import (
    FoldedVersions,
    MemoryResponse,
    RecallConfidence,
    RecallResponse,
    RelatedTagItem,
    SupersedeCandidate,
)
from utils.datetime import to_utc_iso

CREATED = datetime(2026, 8, 1, 9, 30, tzinfo=UTC)
UPDATED = datetime(2026, 8, 20, 12, 0, tzinfo=UTC)


def _memory(**overrides) -> MemoryResponse:
    fields = {
        "memory_id": uuid4(),
        "summary": "JWT expiry caused 401; fixed with refresh token rotation",
        "context_summary": "Recall when auth starts failing after a deploy",
        "type": "bug-fix",
        "importance": 0.8,
        "scope": "persistent",
        "created_at": CREATED,
        "updated_at": UPDATED,
        "client": "mcp",
        "tags": ["auth", "jwt"],
        "context": None,
        "score": 0.8287090031354203,
    }
    fields.update(overrides)
    return MemoryResponse(**fields)


def _context():
    context = MagicMock()
    context.id = UUID("00000000-0000-4000-8000-000000000001")
    context.name = "dev"
    context.display_name = "Development"
    context.is_private = False
    context.is_locked = False
    return context


def _envelope(result: RecallResponse, verbosity: str = "full") -> dict:
    # The shape tests below pin verbosity="full" (#2002) — today's item exactly.
    # The compact default has its own tests further down.
    return mcp_memory._recall_envelope(result, _context(), verbosity)


def _compact(result: RecallResponse) -> dict:
    return _envelope(result, "compact")


# ============================================================================
# related_tags: tag + count only
# ============================================================================


class TestRelatedTags:
    def test_entries_are_tag_and_count_only(self):
        result = RecallResponse(
            results=[_memory()],
            related_tags=[
                RelatedTagItem(tag="auth", count=3, sample_summary="a full summary repeated"),
                RelatedTagItem(tag="jwt", count=2, sample_summary="another full summary"),
            ],
        )
        assert _envelope(result)["related_tags"] == [
            {"tag": "auth", "count": 3},
            {"tag": "jwt", "count": 2},
        ]

    def test_no_sample_summary_anywhere_in_the_text(self):
        result = RecallResponse(
            results=[_memory()],
            related_tags=[RelatedTagItem(tag="auth", count=3, sample_summary="repeated")],
        )
        assert "sample_summary" not in _dumps(_envelope(result))

    def test_the_rest_schema_keeps_sample_summary(self):
        # MCP-surface change only: REST and the web UI still read it.
        assert "sample_summary" in RelatedTagItem.model_fields


# ============================================================================
# Result items: omit-when-empty, present values unchanged
# ============================================================================


class TestResultItems:
    def test_empty_annotations_are_absent(self):
        item = _envelope(RecallResponse(results=[_memory(context_summary=None)]))["results"][0]
        for key in (
            "superseded_by",
            "contradicts",
            "supersede_candidate",
            "folded",
            "context_summary",
        ):
            assert key not in item
        assert list(item) == [
            "memory_id",
            "summary",
            "type",
            "importance",
            "scope",
            "score",
            "created_at",
            "updated_at",
            "tags",  # #1851: conditional, so it joins the omittable keys at the end
        ]

    def test_present_annotations_are_unchanged(self):
        newer, opposing, candidate_id = uuid4(), uuid4(), uuid4()
        candidate = SupersedeCandidate(
            memory_id=candidate_id,
            summary="the older fact",
            similarity=0.97,
            detected_at=CREATED,
        )
        memory = _memory(superseded_by=newer, contradicts=[opposing], supersede_candidate=candidate)
        item = _envelope(RecallResponse(results=[memory]))["results"][0]

        assert item["context_summary"] == memory.context_summary
        assert item["superseded_by"] == str(newer)
        assert item["contradicts"] == [str(opposing)]
        # Same projection the envelope used before #1599; #2016: keys only
        # when they have a value (an unverified candidate has no ``verified``).
        assert item["supersede_candidate"] == candidate.model_dump(mode="json", exclude_none=True)
        assert item["supersede_candidate"]["memory_id"] == str(candidate_id)
        assert "verified" not in item["supersede_candidate"]

    def test_folded_versions_are_listed_newest_first(self):
        """#2123: ``folded`` carries the count and the ids, in the order the
        service folded them (newest first), on both verbosities."""
        newer_old, oldest = uuid4(), uuid4()
        memory = _memory(folded=FoldedVersions(count=2, memory_ids=[newer_old, oldest]))
        result = RecallResponse(results=[memory])
        expected = {"count": 2, "memory_ids": [str(newer_old), str(oldest)]}

        assert _envelope(result)["results"][0]["folded"] == expected
        assert _compact(result)["results"][0]["folded"] == expected

    def test_unconditional_fields_are_unchanged(self):
        memory = _memory(updated_at=None)
        item = _envelope(RecallResponse(results=[memory]))["results"][0]
        assert item["memory_id"] == str(memory.memory_id)
        assert item["summary"] == memory.summary
        assert item["type"] == "bug-fix"
        assert item["importance"] == 0.8
        assert item["scope"] == "persistent"
        assert item["tags"] == ["auth", "jwt"]
        assert item["created_at"] == to_utc_iso(CREATED)
        # updated_at stays even when null: "never edited" is itself the
        # staleness cue the tool description tells agents to read.
        assert "updated_at" in item and item["updated_at"] is None

    def test_score_is_rounded_to_four_decimals(self):
        item = _envelope(RecallResponse(results=[_memory(score=0.8287090031354203)]))["results"][0]
        assert item["score"] == 0.8287

    def test_missing_score_stays_null(self):
        item = _envelope(RecallResponse(results=[_memory(score=None)]))["results"][0]
        assert item["score"] is None

    def test_falsy_values_of_unconditional_fields_are_kept(self):
        # Only the ? keys are omit-when-empty. A 0.0 score is a real ranking
        # value, not a missing one, and must not be nulled by a truthiness check.
        memory = _memory(score=0.0, importance=0.0)
        item = _envelope(RecallResponse(results=[memory]))["results"][0]
        assert item["score"] == 0.0
        assert item["importance"] == 0.0

    def test_empty_tags_and_related_tags_are_omitted(self):
        # #1851: an untagged result and an empty recall say nothing with `[]`;
        # both follow the empty -> absent rule. Present values are unchanged.
        envelope = _envelope(RecallResponse(results=[_memory(tags=[])], related_tags=[]))
        assert "tags" not in envelope["results"][0]
        assert "related_tags" not in envelope
        assert envelope["count"] == 1  # count stays, 0 or not
        tagged = _envelope(
            RecallResponse(results=[_memory()], related_tags=[RelatedTagItem(tag="auth", count=1)])
        )
        assert tagged["results"][0]["tags"] == ["auth", "jwt"]
        assert tagged["related_tags"] == [{"tag": "auth", "count": 1}]

    def test_empty_string_context_summary_is_omitted(self):
        # remember() accepts context_summary="" (no min_length) and stores it
        # as-is. It says nothing, so it follows the same empty -> absent rule as
        # contradicts=[] instead of shipping `"context_summary":""`.
        item = _envelope(RecallResponse(results=[_memory(context_summary="")]))["results"][0]
        assert "context_summary" not in item

    def test_rounding_does_not_reorder_results(self):
        results = [_memory(score=0.91234), _memory(score=0.91231), _memory(score=0.5)]
        scores = [i["score"] for i in _envelope(RecallResponse(results=results))["results"]]
        assert scores == [0.9123, 0.9123, 0.5]
        assert scores == sorted(scores, reverse=True)


# ============================================================================
# Envelope-level fields are untouched
# ============================================================================


class TestEnvelope:
    def test_top_level_keys(self):
        envelope = _envelope(RecallResponse(results=[_memory()]))
        assert envelope["status"] == "success"
        assert envelope["count"] == 1
        assert envelope["context_id"] == "00000000-0000-4000-8000-000000000001"
        assert envelope["context_name"] == "dev"
        for optional in ("explore_hints", "confidence", "tag_suggestions", "degraded"):
            assert optional not in envelope

    def test_optional_signals_pass_through(self):
        confidence = RecallConfidence(level="none", result_count=0, rationale="empty pool")
        result = RecallResponse(
            results=[],
            confidence=confidence,
            tag_suggestions={"dev-env": ["dev-environment (4)"]},
            degraded=True,
            degraded_reason="embedding_unavailable",
        )
        envelope = _envelope(result)
        assert envelope["confidence"] == confidence.model_dump()
        assert envelope["tag_suggestions"] == {"dev-env": ["dev-environment (4)"]}
        assert envelope["degraded"] is True
        assert envelope["degraded_reason"] == "embedding_unavailable"

    def test_the_handler_serializes_this_envelope(self):
        # Pins the wiring: these tests would otherwise exercise an unused function.
        # The handler assembles its reply in _recall_reply (#2728), which starts
        # from this envelope.
        src = inspect.getsource(mcp_memory.handle_recall)
        assert "_recall_reply(" in src
        assert "_dumps(" in src
        reply = inspect.getsource(mcp_memory._recall_reply)
        assert "_recall_envelope(result, context, verbosity, explore_hints_omitted, order)" in reply


# ============================================================================
# Size guard
# ============================================================================

# Synthetic notes in the register an agent writes them: ~280-char mixed
# Japanese/English summaries, ~150-char context summaries, 8 tags each.
_SUMMARIES = [
    (
        "注文 API のレスポンスが遅い問題: orders テーブルの status カラムに index がなく full scan に"
        "なっていた。status と created_at の複合 index を追加して p95 が 1.2s から 80ms に改善。"
        "EXPLAIN ANALYZE で Seq Scan が Index Scan に変わったことを確認済み。書き込み性能への影響は"
        "計測の範囲では誤差程度だった。同じパターンの一覧 API が他に 2 本あるので、次のスプリントで"
        "まとめて index を見直すこと。migration は CONCURRENTLY 付きで作成する。"
    ),
    (
        "ログイン直後に 401 が返る不具合: access token の有効期限を検証する際にサーバ間の時計ずれを"
        "考慮していなかった。leeway を 30 秒に設定し、refresh token の rotation を有効化して解消。"
        "モバイルクライアントは古い token を cache していたため、アプリ側でも 401 を受けたら一度だけ"
        "再取得する retry を入れた。再発防止として token 検証の単体テストに時計ずれのケースを"
        "追加している。監視には 401 の発生率を dashboard の panel として追加し、閾値を超えたら通知する。"
    ),
    (
        "画像アップロードが 10MB を超えると失敗する: reverse proxy の client_max_body_size が既定値の"
        "ままだった。上限を 50MB に引き上げ、API 側でも Content-Length を検証して 413 を明示的に返す"
        "ようにした。フロントエンドは送信前にファイルサイズを確認し、超過時は圧縮を提案する。大きな"
        "ファイルは presigned URL で object storage に直接 PUT する方式へ移行する案を別途"
        "検討中である。移行する場合は upload の完了通知を webhook で受ける設計にする。"
    ),
    (
        "夜間バッチが月初だけ timeout する: 集計クエリが月の全レコードを 1 transaction で読んでいた。"
        "日単位の chunk に分割し、chunk ごとに commit する方式へ変更して実行時間が 40 分から 6 分に"
        "短縮された。途中で失敗しても完了済みの chunk から再開できるよう、進捗を job テーブルに記録"
        "している。lock の保持時間も短くなり、日中の更新処理との競合が起きなくなったことを"
        "確認した。chunk の大きさは設定値にしてあり、件数の増加に合わせて調整できるようにしている。"
    ),
    (
        "E2E テストが CI でだけ不安定になる: headless browser の起動直後に最初の request を送って"
        "いたのが原因。server の health check が通るまで待つ fixture を追加し、固定 sleep を condition "
        "wait に置き換えた。retry で隠すのではなく原因を直す方針。flaky だった 12 件は 50 回連続で"
        "成功することを確認済み。ローカルでは再現しないため、CI の実行ログに起動時刻を出力する"
        "ようにした。今後 sleep を含むテストは review で差し戻す運用にする。"
    ),
]

_CONTEXT_SUMMARIES = [
    (
        "一覧系 API が遅いという報告を受けたらまず recall。index の有無を EXPLAIN で確認する手順と、"
        "複合 index の列順を決めた理由を残してある。似た構造のテーブルに同じ対処を横展開する際の"
        "チェックリストとしても使える。本番への適用は負荷の低い時間帯に行うこと。"
    ),
    (
        "認証まわりで断続的な 401 が出たときに recall。時計ずれと token cache の二つが重なると再現が"
        "難しい。サーバ側の leeway 設定とクライアント側の retry の両方が必要だった、という結論を"
        "忘れないこと。片方だけ直した最初の修正では再発したという経緯も残してある。"
    ),
    (
        "アップロード失敗の問い合わせが来たら recall。proxy と API とフロントエンドの三層それぞれに"
        "上限があり、どれか一つだけ直しても解消しない。presigned URL 方式への移行を判断するときの"
        "前提資料にもなる。上限値を変えるときは三層すべてを同じ PR で更新すること。"
    ),
    (
        "バッチの timeout や lock 競合を調べるときに recall。大きな transaction を chunk に分ける"
        "判断基準と、再開可能にするための進捗記録の設計をまとめた。月初や期末など件数が跳ねる日に"
        "起きやすい。似た集計バッチを新しく書くときの雛形としても参照できる。"
    ),
    (
        "CI だけで落ちるテストを調べるときに recall。固定 sleep や retry で隠すと再発するので、起動"
        "完了を待つ condition wait に直す。原因の切り分けに使ったログ出力の追加方法もここに"
        "書いてある。ローカルで再現しない不具合全般の調べ方としても役に立つはず。"
    ),
]

_TAGS = [
    ["category:database", "category:performance", "postgresql", "index", "slow-query"]
    + ["explain-analyze", "データベース", "性能改善"],
    ["category:auth", "category:bug-fix", "jwt", "clock-skew", "refresh-token"]
    + ["401-unauthorized", "認証", "モバイル"],
    ["category:infra", "category:api", "upload", "reverse-proxy", "request-size-limit"]
    + ["presigned-url", "アップロード", "画像"],
    ["category:batch", "category:performance", "transaction", "chunking", "timeout"]
    + ["resumable-job", "バッチ", "月初"],
    ["category:testing", "category:ci", "e2e", "flaky-test", "condition-wait"]
    + ["health-check", "テスト", "不安定"],
]

_FIXTURE_IDS = [UUID(f"00000000-0000-4000-8000-0000000001{i:02d}") for i in range(5)]
# Unrounded, as the hybrid scorer produces them.
_FIXTURE_SCORES = [0.9132847561029384, 0.8465120937465512, 0.7719034482215067]
_FIXTURE_SCORES += [0.6904418273350921, 0.6238875104462193]


def _fixture_recall() -> RecallResponse:
    """A k=5 recall as an agent sees it: 5 results, 10 related tags."""
    results = [
        MemoryResponse(
            memory_id=_FIXTURE_IDS[i],
            summary=_SUMMARIES[i],
            context_summary=_CONTEXT_SUMMARIES[i],
            type="learning",
            importance=0.85,
            scope="persistent",
            created_at=CREATED,
            updated_at=UPDATED,
            client="mcp",
            tags=_TAGS[i],
            context=None,
            score=_FIXTURE_SCORES[i],
        )
        for i in range(5)
    ]
    # As the service builds it: sample_summary is the full summary of a result
    # that is already in results[].
    related_tags = [
        RelatedTagItem(tag=_TAGS[i % 5][i % 8], count=5 - i // 2, sample_summary=_SUMMARIES[i % 5])
        for i in range(10)
    ]
    confidence = RecallConfidence(
        level="high",
        top_score=0.91,
        prominence=0.42,
        relative_margin=2.8,
        result_count=25,
        rationale="Top semantic cosine 0.91, prominence 0.42 above the candidate-pool mean.",
    )
    return RecallResponse(results=results, related_tags=related_tags, confidence=confidence)


def _legacy_text(result: RecallResponse, context) -> str:
    """The envelope exactly as it was rendered before #1599.

    Kept in the test (not in src) so the reduction below is measured against a
    fixed reference rather than asserted from memory: stdlib ``json.dumps``
    defaults, always-present null/empty annotations, unrounded score, and
    ``related_tags[].sample_summary``.
    """
    legacy = {
        "status": "success",
        "results": [
            {
                "memory_id": str(r.memory_id),
                "summary": r.summary,
                "context_summary": r.context_summary,
                "type": r.type,
                "importance": r.importance,
                "scope": r.scope,
                "score": r.score,
                "tags": r.tags,
                "created_at": to_utc_iso(r.created_at),
                "updated_at": to_utc_iso(r.updated_at),
                "superseded_by": str(r.superseded_by) if r.superseded_by else None,
                "contradicts": [str(c) for c in r.contradicts],
                "supersede_candidate": (
                    r.supersede_candidate.model_dump(mode="json") if r.supersede_candidate else None
                ),
            }
            for r in result.results
        ],
        "count": len(result.results),
        "related_tags": [
            {"tag": t.tag, "count": t.count, "sample_summary": t.sample_summary}
            for t in result.related_tags
        ],
        "context_id": str(context.id),
        "context_name": context.name,
        "context_display_name": context.display_name,
        "context_is_private": context.is_private,
        "context_is_locked": context.is_locked,
        "confidence": result.confidence.model_dump(),
    }
    return json.dumps(legacy)


# The fixture renders to 4,553 characters under the #1599 shape (22,779 the old
# way); the budget is that plus 15% headroom. Raise it only together with a
# reason — a field that earns its tokens — never to make a failing build pass.
RECALL_K5_BUDGET_CHARS = 5235


class TestSizeGuard:
    def test_fixture_matches_the_spec(self):
        fixture = _fixture_recall()
        assert len(fixture.results) == 5
        assert len(fixture.related_tags) == 10
        for r in fixture.results:
            assert 250 <= len(r.summary) <= 310, len(r.summary)
            assert 120 <= len(r.context_summary or "") <= 180, len(r.context_summary or "")
            assert len(r.tags) == 8

    def test_k5_envelope_is_within_budget(self):
        text = _dumps(_envelope(_fixture_recall()))
        assert len(text) <= RECALL_K5_BUDGET_CHARS, (
            f"k=5 recall envelope is {len(text)} chars (budget {RECALL_K5_BUDGET_CHARS}). "
            "Every character here is paid for in the caller's context window (#1599)."
        )

    def test_budget_is_not_slack(self):
        # The budget tracks the real size: more than 15% of headroom means the
        # constant went stale and would let a regression through.
        text = _dumps(_envelope(_fixture_recall()))
        assert len(text) * 1.15 >= RECALL_K5_BUDGET_CHARS - 1

    def test_k5_envelope_is_at_least_45_percent_smaller_than_before(self):
        fixture = _fixture_recall()
        new = len(_dumps(_envelope(fixture)))
        old = len(_legacy_text(fixture, _context()))
        reduction = 1 - new / old
        assert reduction >= 0.45, f"only {reduction:.1%} smaller ({old} -> {new} chars)"

    def test_nothing_an_agent_reads_was_lost(self):
        fixture = _fixture_recall()
        payload = json.loads(_dumps(_envelope(fixture)))
        assert [r["summary"] for r in payload["results"]] == _SUMMARIES
        assert [r["context_summary"] for r in payload["results"]] == _CONTEXT_SUMMARIES
        assert [r["tags"] for r in payload["results"]] == _TAGS
        assert [t["tag"] for t in payload["related_tags"]] == [t.tag for t in fixture.related_tags]
        assert payload["confidence"]["level"] == "high"


# #2002: the compact default renders the same fixture to 2,517 characters
# (five 160-character summary heads are ~1,000 of them, created_at and
# updated_at 180); the budget is that plus 15% headroom, under the same rule
# as above.
RECALL_K5_COMPACT_BUDGET_CHARS = 2_890


class TestCompactSizeGuard:
    def test_k5_compact_envelope_is_within_budget(self):
        text = _dumps(_compact(_fixture_recall()))
        assert len(text) <= RECALL_K5_COMPACT_BUDGET_CHARS, (
            f"k=5 compact recall envelope is {len(text)} chars "
            f"(budget {RECALL_K5_COMPACT_BUDGET_CHARS})."
        )

    def test_compact_budget_is_not_slack(self):
        text = _dumps(_compact(_fixture_recall()))
        assert len(text) * 1.15 >= RECALL_K5_COMPACT_BUDGET_CHARS - 1

    def test_compact_is_at_least_40_percent_smaller_than_full(self):
        fixture = _fixture_recall()
        compact, full = len(_dumps(_compact(fixture))), len(_dumps(_envelope(fixture)))
        assert 1 - compact / full >= 0.40, f"{full} -> {compact} chars"


# ============================================================================
# #2002: verbosity="compact" (the handler default)
# ============================================================================

_COMPACT_ITEM_KEYS = [
    "memory_id",
    "summary",
    "type",
    "importance",
    "score",
    "created_at",  # most memories are never edited: updated_at is null on them
    "updated_at",
]


class TestCompact:
    def test_item_keys(self):
        item = _compact(RecallResponse(results=[_memory()]))["results"][0]
        assert list(item) == _COMPACT_ITEM_KEYS
        for dropped in ("context_summary", "tags", "scope"):
            assert dropped not in item

    def test_compact_keys_are_a_subset_of_full_keys(self):
        newer = uuid4()
        candidate = SupersedeCandidate(
            memory_id=uuid4(), summary="older", similarity=0.97, detected_at=CREATED
        )
        memory = _memory(
            summary="word " * 60,
            superseded_by=newer,
            contradicts=[uuid4()],
            supersede_candidate=candidate,
        )
        result = RecallResponse(results=[memory])
        full = set(_envelope(result)["results"][0])
        compact = set(_compact(result)["results"][0])
        assert compact - full == {"summary_cut"}
        full_env, compact_env = set(_envelope(result)), set(_compact(result))
        assert compact_env == full_env

    def test_rare_annotations_are_kept_unchanged(self):
        newer, opposing = uuid4(), uuid4()
        candidate = SupersedeCandidate(
            memory_id=uuid4(), summary="the older fact", similarity=0.97, detected_at=CREATED
        )
        memory = _memory(superseded_by=newer, contradicts=[opposing], supersede_candidate=candidate)
        item = _compact(RecallResponse(results=[memory]))["results"][0]
        assert item["superseded_by"] == str(newer)
        assert item["contradicts"] == [str(opposing)]
        assert item["supersede_candidate"] == candidate.model_dump(mode="json", exclude_none=True)

    def test_short_summary_is_whole_and_unflagged(self):
        memory = _memory()
        item = _compact(RecallResponse(results=[memory]))["results"][0]
        assert item["summary"] == memory.summary
        assert "summary_cut" not in item

    def test_long_summary_is_cut_at_a_word_boundary(self):
        summary = "alpha beta gamma delta " * 20  # 460 chars
        item = _compact(RecallResponse(results=[_memory(summary=summary)]))["results"][0]
        assert item["summary_cut"] is True
        assert len(item["summary"]) <= 160
        assert item["summary"].endswith("…")
        head = item["summary"][:-1]
        assert summary.startswith(head)
        assert summary[len(head)] == " "  # cut before a space, not mid-word

    def test_a_long_token_does_not_collapse_the_head(self):
        # A raw summary is not a flattened digest line: cutting at its last
        # space would leave "Release v0.107.0:…".
        summary = "Release v0.107.0: backend/src/" + "a" * 140 + ".py merged"
        item = _compact(RecallResponse(results=[_memory(summary=summary)]))["results"][0]
        assert item["summary_cut"] is True
        assert len(item["summary"]) == 160
        assert item["summary"] == summary[:159] + "…"

    def test_newlines_are_flattened_before_the_cut(self):
        summary = "line one\nline two\n" + "t" * 150
        item = _compact(RecallResponse(results=[_memory(summary=summary)]))["results"][0]
        assert "\n" not in item["summary"]
        assert item["summary"].startswith("line one line two t")
        assert len(item["summary"]) == 160 and item["summary_cut"] is True

    def test_whitespace_only_change_is_not_a_cut(self):
        summary = "a  b " * 33  # 165 chars, 99 once flattened
        item = _compact(RecallResponse(results=[_memory(summary=summary)]))["results"][0]
        assert item["summary"] == " ".join(summary.split())
        assert "summary_cut" not in item

    def test_160_char_summary_is_not_cut(self):
        summary = "x" * 160
        item = _compact(RecallResponse(results=[_memory(summary=summary)]))["results"][0]
        assert item["summary"] == summary and "summary_cut" not in item

    def test_confidence_is_the_first_key(self):
        confidence = RecallConfidence(level="low", result_count=1, rationale="weak")
        envelope = _compact(RecallResponse(results=[_memory()], confidence=confidence))
        assert next(iter(envelope)) == "confidence"
        assert _dumps(envelope).startswith('{"confidence":')
        assert list(envelope)[1] == "status"

    def test_full_puts_confidence_first_too(self):
        # Key order only: full keeps every key it had.
        confidence = RecallConfidence(level="low", result_count=1, rationale="weak")
        result = RecallResponse(results=[_memory()], confidence=confidence)
        envelope = _envelope(result)
        assert list(envelope)[:2] == ["confidence", "status"]
        assert set(envelope) == set(_compact(result))

    def test_no_confidence_starts_with_status(self):
        assert next(iter(_envelope(RecallResponse(results=[])))) == "status"

    def test_envelope_signals_pass_through(self):
        result = _fixture_recall()
        envelope = _compact(result)
        assert envelope["related_tags"] == _envelope(result)["related_tags"]
        assert envelope["confidence"] == result.confidence.model_dump()
        assert envelope["count"] == 5

    def test_bound_still_applies(self):
        big = RecallResponse(results=[_memory(summary="s " * 400) for _ in range(100)])
        bounded = mcp_memory._bound_recall_envelope(_compact(big), 10_000)
        assert len(_dumps(bounded)) <= 10_000
        assert bounded["truncated"] is True
        assert "context_summary_omitted" not in bounded


# ============================================================================
# #2002: verbosity through the handler
# ============================================================================


def _get_db_yielding(db):
    async def mock_get_db():
        yield db

    return mock_get_db


async def _handler_payload(args: dict, recall_result: RecallResponse) -> dict:
    from contextlib import ExitStack
    from unittest.mock import AsyncMock, patch

    service = MagicMock()
    service.recall = AsyncMock(return_value=recall_result)
    service.record_delivery = AsyncMock(return_value=True)  # #3022
    with ExitStack() as stack:
        stack.enter_context(patch("db.base.get_db", new=_get_db_yielding(AsyncMock())))
        stack.enter_context(
            patch(
                "mcp_server.tools.memory._resolve_context_for_read",
                new=AsyncMock(return_value=MagicMock()),
            )
        )
        stack.enter_context(
            patch("mcp_server.tools.memory._context_response_fields", return_value={})
        )
        stack.enter_context(
            patch("mcp_server.tools.memory._touch_context_last_used", new=AsyncMock())
        )
        stack.enter_context(patch("mcp_server.tools.memory._log_tool_usage", new=AsyncMock()))
        stack.enter_context(
            patch("services.memory_service.MemoryService", new=MagicMock(return_value=service))
        )
        result = await mcp_memory.handle_recall(
            {"query": "q", "context_id": str(uuid4()), **args}, "u", None
        )
    return json.loads(result[0].text)


def _handler_result() -> RecallResponse:
    return RecallResponse(
        results=[_memory()],
        confidence=RecallConfidence(level="high", result_count=1, rationale="strong"),
    )


class TestHandlerVerbosity:
    async def test_default_is_compact(self):
        payload = await _handler_payload({}, _handler_result())
        assert list(payload["results"][0]) == _COMPACT_ITEM_KEYS
        assert next(iter(payload)) == "confidence"

    async def test_null_means_the_default(self):
        payload = await _handler_payload({"verbosity": None}, _handler_result())
        assert list(payload["results"][0]) == _COMPACT_ITEM_KEYS

    async def test_explicit_compact(self):
        payload = await _handler_payload({"verbosity": "compact"}, _handler_result())
        assert list(payload["results"][0]) == _COMPACT_ITEM_KEYS

    async def test_full_returns_the_full_item(self):
        payload = await _handler_payload({"verbosity": "full"}, _handler_result())
        item = payload["results"][0]
        for key in ("context_summary", "scope", "tags", "created_at"):
            assert key in item
        assert next(iter(payload)) == "confidence"

    async def test_deployment_default_full_applies_when_omitted(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        settings = SimpleNamespace(mcp_recall_default_verbosity="full", mcp_recall_default_full=3)
        with patch("config.settings.get_settings", return_value=settings):
            omitted = await _handler_payload({}, _handler_result())
            explicit = await _handler_payload({"verbosity": "compact"}, _handler_result())
        assert "tags" in omitted["results"][0] and "scope" in omitted["results"][0]
        assert list(explicit["results"][0]) == _COMPACT_ITEM_KEYS

    def test_the_setting_defaults_to_compact(self):
        from config.settings import Settings

        assert Settings.model_fields["mcp_recall_default_verbosity"].default == "compact"

    async def test_bad_value_is_a_validation_error(self):
        for bad in ("verbose", "FULL", "", 1, ["full"]):
            result = await mcp_memory.handle_recall(
                {"query": "q", "context_id": str(uuid4()), "verbosity": bad}, "u", None
            )
            payload = json.loads(result[0].text)
            assert payload["error"] == "validation_error", bad
            assert "verbosity must be 'compact', 'minimal' or 'full'" in payload["message"]


# ============================================================================
# #2140: MCP_RECALL_DEFAULT_FULL through the handler
# ============================================================================


async def _recall_request(args: dict, default_full: int = 3) -> tuple[Any, bool | None]:
    """Run the handler; return (RecallRequest, content_trusted_only) it passed on."""
    from contextlib import ExitStack
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    service = MagicMock()
    service.recall = AsyncMock(return_value=_handler_result())
    service.record_delivery = AsyncMock(return_value=True)  # #3022
    with ExitStack() as stack:
        settings = SimpleNamespace(
            mcp_recall_default_verbosity="compact", mcp_recall_default_full=default_full
        )
        stack.enter_context(patch("config.settings.get_settings", return_value=settings))
        stack.enter_context(patch("db.base.get_db", new=_get_db_yielding(AsyncMock())))
        stack.enter_context(
            patch(
                "mcp_server.tools.memory._resolve_context_for_read",
                new=AsyncMock(return_value=MagicMock()),
            )
        )
        stack.enter_context(
            patch("mcp_server.tools.memory._context_response_fields", return_value={})
        )
        stack.enter_context(
            patch("mcp_server.tools.memory._touch_context_last_used", new=AsyncMock())
        )
        stack.enter_context(patch("mcp_server.tools.memory._log_tool_usage", new=AsyncMock()))
        stack.enter_context(
            patch("services.memory_service.MemoryService", new=MagicMock(return_value=service))
        )
        await mcp_memory.handle_recall(
            {"query": "q", "context_id": str(uuid4()), **args}, "u", None
        )
    service.recall.assert_awaited_once()
    call = service.recall.await_args
    request = next(a for a in (*call.args, *call.kwargs.values()) if hasattr(a, "full"))
    return request, call.kwargs.get("content_trusted_only")


class TestHandlerDefaultFull:
    async def test_built_in_default_is_three_trusted_only(self):
        request, trusted_only = await _recall_request({})
        assert request.full == 3
        assert trusted_only is True

    async def test_omitted_full_takes_the_env_value(self):
        request, trusted_only = await _recall_request({}, default_full=7)
        assert request.full == 7
        # An env-supplied default is still a default: trusted rows only.
        assert trusted_only is True

    async def test_explicit_full_wins_over_the_env_value(self):
        request, trusted_only = await _recall_request({"full": 1}, default_full=7)
        assert request.full == 1
        assert trusted_only is False

    async def test_env_zero_means_no_content(self):
        request, trusted_only = await _recall_request({}, default_full=0)
        assert request.full == 0
        assert trusted_only is True

    def test_the_setting_defaults_to_the_tool_default(self):
        from config.settings import Settings
        from utils.recall_projection import RECALL_DEFAULT_FULL

        assert Settings.model_fields["mcp_recall_default_full"].default == RECALL_DEFAULT_FULL

    @pytest.mark.parametrize("bad", ["-1", "101"])
    def test_out_of_range_env_refuses_to_boot(self, bad, monkeypatch):
        from pydantic import ValidationError

        from config.settings import Settings

        monkeypatch.setenv("MCP_RECALL_DEFAULT_FULL", bad)
        with pytest.raises(ValidationError):
            Settings()

    @pytest.mark.parametrize("value", ["0", "100"])
    def test_bounds_are_accepted(self, value, monkeypatch):
        from config.settings import Settings

        monkeypatch.setenv("MCP_RECALL_DEFAULT_FULL", value)
        assert Settings().mcp_recall_default_full == int(value)


# ============================================================================
# The tool description states the shape clients actually get
# ============================================================================


class TestToolDescription:
    @staticmethod
    def _recall_tool() -> dict:
        from mcp_server.tools._definitions import get_tool_definitions

        return next(t for t in get_tool_definitions() if t["name"] == "recall")

    def test_returns_lists_related_tags_as_tag_and_count(self):
        description = self._recall_tool()["description"]
        returns = description.rsplit("Returns: {", 1)[1]
        assert "related_tags?: [{tag, count}]" in returns  # #1851: absent when none
        assert "sample_summary" not in description

    def test_returns_describes_both_verbosities(self):
        tool = self._recall_tool()
        prop = tool["inputSchema"]["properties"]["verbosity"]
        assert prop["enum"] == ["compact", "minimal", "full"]  # #3155: minimal
        assert prop["default"] == "compact"
        returns = tool["description"].rsplit("Returns: {", 1)[1]
        assert returns.startswith("confidence")
        assert "summary_cut?" in returns
        assert "verbosity='full'" in returns

    def test_returns_marks_the_omittable_keys(self):
        returns = self._recall_tool()["description"].rsplit("Returns: {", 1)[1]
        for key in ("context_summary?", "superseded_by?", "contradicts?", "supersede_candidate?"):
            assert key in returns, f"{key} not marked optional in recall Returns"
        assert "omitted" in returns

    def test_declares_full_and_the_content_keys(self):
        """#2124: the top ``full`` results carry content; the keys are listed."""
        tool = self._recall_tool()
        prop = tool["inputSchema"]["properties"]["full"]
        assert prop["type"] == "integer"
        assert (prop["minimum"], prop["maximum"]) == (0, 100)
        returns = tool["description"].rsplit("Returns: {", 1)[1]
        for key in ("content?", "content_truncated?", "content_next_offset?", "full_applied?"):
            assert key in returns, f"{key} not in recall Returns"


# ============================================================================
# #1743: max_chars budget
# ============================================================================


class TestRecallBudget:
    @staticmethod
    def _big(k: int) -> RecallResponse:
        return RecallResponse(
            results=[
                _memory(summary="s" * 500, context_summary="c" * 2_000, tags=["t" * 50] * 20)
                for _ in range(k)
            ]
        )

    def test_default_k_fits_untouched(self):
        env = _envelope(RecallResponse(results=[_memory() for _ in range(5)]))
        bounded = mcp_memory._bound_recall_envelope(env, 20_000)
        assert bounded == env
        assert "truncated" not in bounded and "context_summary_omitted" not in bounded

    def test_context_summary_goes_before_results(self):
        bounded = mcp_memory._bound_recall_envelope(_envelope(self._big(8)), 20_000)
        assert len(_dumps(bounded)) <= 20_000
        assert bounded["context_summary_omitted"] is True
        assert bounded["count"] == 8 and "truncated" not in bounded

    def test_k100_worst_case_is_cut_and_flagged(self):
        bounded = mcp_memory._bound_recall_envelope(_envelope(self._big(100)), 20_000)
        assert len(_dumps(bounded)) <= 20_000
        assert bounded["truncated"] is True
        assert bounded["count"] == len(bounded["results"]) < 100

    def test_largest_budget_stays_under_the_claude_ai_limit(self):
        bounded = mcp_memory._bound_recall_envelope(_envelope(self._big(100)), 100_000)
        assert len(_dumps(bounded)) <= 100_000


async def test_recall_refuses_a_bad_max_chars_before_any_read():
    result = await mcp_memory.handle_recall(
        {"query": "x", "context_id": str(uuid4()), "max_chars": 5}, "u", None
    )
    assert json.loads(result[0].text)["error"] == "validation_error"


class TestVerifiedCandidate:
    """#2016: ``verified: true`` rides along in both shapes; it is never null."""

    def test_verified_true_is_a_key_in_compact_and_full(self):
        candidate = SupersedeCandidate(
            memory_id=uuid4(), summary="older", similarity=0.97, detected_at=CREATED, verified=True
        )
        memory = _memory(supersede_candidate=candidate)
        for verbosity in ("compact", "full"):
            item = _envelope(RecallResponse(results=[memory]), verbosity=verbosity)["results"][0]
            assert item["supersede_candidate"]["verified"] is True

    def test_detected_at_none_is_absent_not_null(self):
        candidate = SupersedeCandidate(memory_id=uuid4(), summary="older", similarity=0.97)
        item = _envelope(RecallResponse(results=[_memory(supersede_candidate=candidate)]))[
            "results"
        ][0]
        assert "detected_at" not in item["supersede_candidate"]
        assert "verified" not in item["supersede_candidate"]


class TestRecallReply:
    """``_recall_reply``: the one place a recall reply is assembled (#2728)."""

    def test_fits_content_then_cuts_to_the_budget(self):
        result = RecallResponse(results=[_memory(content="x" * 1_400) for _ in range(12)])
        reply = mcp_memory._recall_reply(result, _context(), "compact", 10_000)
        assert reply == mcp_memory._bound_recall_envelope(
            mcp_memory._fit_recall_content(
                mcp_memory._recall_envelope(result, _context(), "compact"), 10_000
            ),
            10_000,
        )
        # Over budget the lowest-ranked rows lose their content first.
        assert 0 < reply["full_applied"] < 12
        assert "content" in reply["results"][0]
        assert "content" not in reply["results"][-1]
        assert len(_dumps(reply)) <= 10_000

    def test_passes_the_omitted_hints_reason_through(self):
        reply = mcp_memory._recall_reply(
            RecallResponse(results=[_memory()]), _context(), "full", 20_000, "not_listed"
        )
        assert reply["explore_hints_omitted"] == "not_listed"

    def test_the_handler_builds_its_reply_with_it(self):
        # The local related-index runner measures this function's output; a
        # handler that assembled its reply inline again would drift from it.
        source = inspect.getsource(mcp_memory.handle_recall)
        assert "_recall_reply(" in source
        assert "_fit_recall_content(" not in source


# ============================================================================
# #3245: a lane longer than two rows (a context's row cap)
# ============================================================================


def _fact(rank: int, content: str | None = "y" * 1_500) -> MemoryResponse:
    return _memory(
        summary=f"The user fact of rank {rank:02d}",
        type="fact",
        content=content,
        content_truncated=True if content and len(content) == 1_500 else None,
        content_next_offset=1_500 if content and len(content) == 1_500 else None,
    )


def _lane_reply(lane_rows: int, max_chars: int, *, results: int = 3, content="y" * 1_500):
    result = RecallResponse(
        results=[_memory(content="r" * 300) for _ in range(results)],
        user_facts=[_fact(i, content) for i in range(lane_rows)],
    )
    return result, mcp_memory._recall_reply(result, _context(), "compact", max_chars)


def _fit_item(result: RecallResponse, index: int) -> dict:
    """The compact lane item of row ``index``, content included."""
    from utils.recall_projection import recall_result_item

    return recall_result_item(result.user_facts[index], "compact")


def _check_lane_order(result: RecallResponse, reply: dict) -> None:
    """The lane kept a top prefix of its rows, and content on a top prefix."""
    ids = [item["memory_id"] for item in reply["user_facts"]]
    assert ids == [str(r.memory_id) for r in result.user_facts[: len(ids)]]
    with_content = ["content" in item for item in reply["user_facts"]]
    assert with_content == sorted(with_content, reverse=True)


class TestLaneShare:
    @pytest.mark.parametrize("max_chars", [20_000, 2_000])
    def test_twenty_lane_rows_keep_the_head_and_fit_the_tail_to_a_quarter(self, max_chars):
        result = RecallResponse(
            results=[_memory(content="r" * 300) for _ in range(3)],
            user_facts=[_fact(i) for i in range(20)],
        )
        envelope = mcp_memory._recall_envelope(result, _context(), "compact")
        lane = mcp_memory._fit_user_facts(envelope, max_chars)["user_facts"]
        # The first two rows are never changed by the fit.
        assert lane[:2] == envelope["user_facts"][:2]
        # Rows past them are kept only while the whole lane fits the quarter.
        if len(lane) > 2:
            assert mcp_memory.json_chars(lane) <= max_chars // 4
        # Content came off every row past the second before any row was dropped.
        if len(lane) < 20:
            assert all("content" not in item for item in lane[2:])
        reply = mcp_memory._recall_reply(result, _context(), "compact", max_chars)
        assert len(reply["user_facts"]) >= 2
        _check_lane_order(result, reply)
        assert len(_dumps(reply)) <= max_chars

    def test_at_20000_the_head_keeps_its_content_and_no_result_row_is_cut(self):
        result, reply = _lane_reply(20, 20_000)
        lane = reply["user_facts"]
        # The two top rows keep their 1,500 characters of content (about
        # 3,400 characters together); the rows past them lose theirs and are
        # kept while the whole lane fits 5,000, the rest are dropped.
        assert 2 < len(lane) < 20
        assert all("content" in item for item in lane[:2])
        assert not any("content" in item for item in lane[2:])
        assert mcp_memory.json_chars(lane) <= 5_000
        assert reply["user_facts_truncated"] is True
        _check_lane_order(result, reply)
        # The results kept every row and their content: the lane gave way first.
        assert reply["count"] == 3
        assert "truncated" not in reply
        assert "full_applied" not in reply
        assert all("content" in item for item in reply["results"])

    def test_at_2000_the_tail_is_dropped_and_the_results_row_is_kept(self):
        result, reply = _lane_reply(20, 2_000, results=1)
        lane = reply["user_facts"]
        # The two top rows alone pass the share (500): every row past them is
        # dropped; the two lose their content as a two-row lane does.
        assert len(lane) == 2
        assert reply["user_facts_truncated"] is True
        assert all("content" not in item for item in lane)
        _check_lane_order(result, reply)
        assert reply["count"] == 1
        assert "truncated" not in reply
        _, uncapped = _lane_reply(2, 2_000, results=1)
        assert [i["summary"] for i in lane] == [i["summary"] for i in uncapped["user_facts"]]

    def test_content_comes_off_from_the_lowest_rank_first(self):
        # Five rows with 1,000 characters each: over 5,000 together; the
        # lowest-ranked rows lose content until the lane fits, no row is dropped.
        result, reply = _lane_reply(5, 20_000, content="z" * 1_000)
        lane = reply["user_facts"]
        assert len(lane) == 5
        kept = sum("content" in item for item in lane)
        assert 0 < kept < 5
        _check_lane_order(result, reply)
        # One more row with its content would not have fitted.
        widened = [*lane[:kept], *[{**_fit_item(result, kept)}], *lane[kept + 1 :]]
        assert mcp_memory.json_chars(widened) > 5_000
        assert mcp_memory.json_chars(lane) <= 5_000

    def test_five_lane_rows_arrive_at_the_default_max_chars(self):
        from utils.response_budget import DEFAULT_MAX_CHARS

        result, reply = _lane_reply(5, DEFAULT_MAX_CHARS, content="short body")
        assert [item["memory_id"] for item in reply["user_facts"]] == [
            str(r.memory_id) for r in result.user_facts
        ]
        assert all(item["content"] == "short body" for item in reply["user_facts"])

    @pytest.mark.parametrize("max_chars", [20_000, 3_000, 2_000])
    @pytest.mark.parametrize("lane_rows", [0, 1, 2])
    def test_a_lane_of_two_rows_or_fewer_is_untouched(self, monkeypatch, max_chars, lane_rows):
        result = RecallResponse(
            results=[_memory(content="r" * 1_400) for _ in range(6)],
            user_facts=[_fact(i) for i in range(lane_rows)],
        )
        reply = mcp_memory._recall_reply(result, _context(), "compact", max_chars)
        monkeypatch.setattr(mcp_memory, "_fit_user_facts", lambda envelope, _max: envelope)
        released = mcp_memory._recall_reply(result, _context(), "compact", max_chars)
        assert _dumps(reply) == _dumps(released)

    def test_the_fit_returns_the_envelope_itself_when_the_lane_fits(self):
        envelope = {"results": [], "user_facts": [{"memory_id": "a"} for _ in range(5)]}
        assert mcp_memory._fit_user_facts(envelope, 20_000) is envelope

    @pytest.mark.asyncio
    async def test_delivery_stamps_follow_the_fitted_reply(self):
        from unittest.mock import AsyncMock

        result, reply = _lane_reply(5, 20_000, content="z" * 1_000)
        service = MagicMock()
        service.record_delivery = AsyncMock()
        await mcp_memory._record_reply_delivery(service, reply)
        (shipped,) = service.record_delivery.await_args.args
        expected = [
            UUID(item["memory_id"])
            for item in (*reply["results"], *reply["user_facts"])
            if "content" in item
        ]
        assert shipped == expected
        lane_ids = {str(r.memory_id) for r in result.user_facts}
        lane_shipped = [i for i in shipped if str(i) in lane_ids]
        kept_with_content = [
            UUID(item["memory_id"]) for item in reply["user_facts"] if "content" in item
        ]
        assert lane_shipped == kept_with_content
        # The lane's lowest-ranked rows lost their content and are not stamped.
        assert 0 < len(lane_shipped) < 5


def _long_fact(rank: int, **overrides) -> MemoryResponse:
    """A lane row whose compact summary is cut at 160 characters."""
    fields = {
        "summary": f"Fact {rank:02d}: " + "the user has a knee injury and avoids stairs " * 5,
        "type": "fact",
        "content": None,
    }
    return _memory(**{**fields, **overrides})


def _lane_ids(reply: dict) -> list[str]:
    return [item["memory_id"] for item in reply.get("user_facts") or []]


def _capped_and_uncapped(facts, results, verbosity, max_chars, rows):
    """The reply of a lane of ``rows`` rows and of the uncapped (two-row) lane."""
    capped = mcp_memory._recall_reply(
        RecallResponse(results=results, user_facts=facts[:rows]), _context(), verbosity, max_chars
    )
    uncapped = mcp_memory._recall_reply(
        RecallResponse(results=results, user_facts=facts[:2]), _context(), verbosity, max_chars
    )
    return capped, uncapped


class TestLaneRowFloor:
    """A row cap never gives a reply fewer lane rows than the uncapped lane."""

    def test_three_rows_at_2000_keep_the_two_rows_the_uncapped_lane_gives(self):
        facts = [_long_fact(i) for i in range(3)]
        capped, uncapped = _capped_and_uncapped(facts, [_memory()], "compact", 2_000, 3)
        assert len(_lane_ids(uncapped)) == 2
        assert _lane_ids(capped)[:2] == _lane_ids(uncapped)
        # The third row did not fit the share: it was dropped, and the reply says so.
        assert len(_lane_ids(capped)) == 2
        assert capped["user_facts_truncated"] is True
        assert "user_facts_truncated" not in uncapped
        assert len(_dumps(capped)) <= 2_000

    def test_an_oversized_item_never_empties_the_lane(self):
        # verbosity="full" ships the 2,000-character context_summary: one lane
        # item is larger than the whole share (10,000 // 4).
        facts = [
            _long_fact(i, summary=f"Fact {i:02d}: " + "s" * 480, context_summary="c" * 2_000)
            for i in range(3)
        ]
        assert mcp_memory.json_chars([recall_result_item_full(facts[0])]) > 10_000 // 4
        capped, uncapped = _capped_and_uncapped(facts, [_memory()], "full", 10_000, 3)
        assert _lane_ids(uncapped)
        assert len(_lane_ids(capped)) >= len(_lane_ids(uncapped))
        assert _lane_ids(capped)[: len(_lane_ids(uncapped))] == _lane_ids(uncapped)
        assert capped["user_facts_truncated"] is True

    @pytest.mark.parametrize(
        ("verbosity", "max_chars", "content", "results"),
        [
            ("compact", 2_000, None, 1),
            ("compact", 2_000, "y" * 1_500, 1),
            ("compact", 3_000, "z" * 400, 3),
            ("compact", 20_000, "y" * 1_500, 3),
            ("minimal", 2_000, None, 2),
            ("full", 10_000, "y" * 1_500, 4),
        ],
    )
    def test_more_rows_allowed_never_yields_fewer_rows(
        self, verbosity, max_chars, content, results
    ):
        facts = [_long_fact(i, content=content) for i in range(20)]
        rows = [_memory(content="r" * 300) for _ in range(results)]
        counts = []
        for cap in range(1, 21):
            reply = mcp_memory._recall_reply(
                RecallResponse(results=rows, user_facts=facts[:cap]),
                _context(),
                verbosity,
                max_chars,
            )
            ids = _lane_ids(reply)
            assert ids == [str(f.memory_id) for f in facts[: len(ids)]]
            counts.append(len(ids))
            # Rows were dropped exactly when the flag says so (a lane the
            # shell trim left out whole takes its flag with it).
            if "user_facts" in reply:
                assert reply.get("user_facts_truncated", False) is (len(ids) < cap), cap
            else:
                assert "user_facts_truncated" not in reply
        assert counts == sorted(counts), counts
        assert counts[1] >= min(2, counts[0])

    def test_the_shell_trim_drops_the_tail_before_the_whole_lane(self):
        # One results row of about 8,200 characters (its tags) leaves no room
        # for the lane's rows past the second within 10,000, though they fit
        # the quarter; the shell trim cuts them before it leaves the lane out.
        big = _memory(tags=[f"tag-{i:03d}-" + "t" * 50 for i in range(130)])
        facts = [_long_fact(i) for i in range(20)]
        capped, uncapped = _capped_and_uncapped(facts, [big], "full", 10_000, 20)
        assert _lane_ids(uncapped) == [str(f.memory_id) for f in facts[:2]]
        assert _lane_ids(capped) == _lane_ids(uncapped)
        assert capped["user_facts_truncated"] is True
        assert capped["count"] == 1
        assert len(_dumps(capped)) <= 10_000

    def test_the_flag_is_absent_when_no_row_was_dropped(self):
        _, reply = _lane_reply(5, 20_000, content="z" * 1_000)
        assert len(reply["user_facts"]) == 5
        assert "user_facts_truncated" not in reply


def recall_result_item_full(row: MemoryResponse) -> dict:
    from utils.recall_projection import recall_result_item

    return recall_result_item(row, "full")
