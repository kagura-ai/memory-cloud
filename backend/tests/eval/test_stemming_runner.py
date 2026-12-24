"""How the English stemming measurement is read (#3308): the committed rule."""

from __future__ import annotations

import json

import pytest

from tests.eval import stemming_runner as runner
from tests.eval.tools.corpus import Query


def _contrast(mean: float, ci_low: float) -> dict[str, float]:
    return {"mean": mean, "ci_low": ci_low}


_GUARDS_FLAT = {
    "hybrid": {"retrieval-exact": 0.0, "hiragana-only": 0.0},
    "keyword": {"retrieval-exact": 0.01, "hiragana-only": 0.0},
}


@pytest.mark.parametrize(
    ("hybrid", "keyword", "decision"),
    [
        (_contrast(0.01, 0.001), _contrast(0.0, -0.01), "adopt"),
        (_contrast(0.01, 0.0), _contrast(0.03, 0.01), "adopt as opt-in"),
        (_contrast(-0.01, -0.03), _contrast(0.02, 0.0), "adopt as opt-in"),
        (_contrast(-0.011, -0.03), _contrast(0.05, 0.03), "do not adopt"),
        (_contrast(0.01, -0.001), _contrast(0.019, 0.01), "do not adopt"),
    ],
)
def test_decide(hybrid: dict[str, float], keyword: dict[str, float], decision: str) -> None:
    assert runner.decide(hybrid, keyword, _GUARDS_FLAT)["decision"] == decision


@pytest.mark.parametrize("arm", ["hybrid", "keyword"])
@pytest.mark.parametrize("bucket", runner.GUARD_BUCKETS)
def test_a_guard_bucket_that_goes_down_overrides_everything(arm: str, bucket: str) -> None:
    guards = {a: dict(rows) for a, rows in _GUARDS_FLAT.items()}
    guards[arm][bucket] = -0.0001
    result = runner.decide(_contrast(0.2, 0.1), _contrast(0.2, 0.1), guards)
    assert result["decision"] == "do not adopt"
    assert f"{bucket} ({arm})" in result["because"]


def test_choose_candidate() -> None:
    keyword = {"porter2": 0.5, "porter2-both": 0.6, "plural": 0.7, "plural-both": 0.6995}
    clear = {"porter2": 0.80, "porter2-both": 0.79, "plural": 0.78, "plural-both": 0.78}
    assert runner.choose_candidate(clear, keyword) == "porter2"
    tied = dict.fromkeys(clear, 0.8)
    assert runner.choose_candidate(tied, keyword) == "plural"
    assert runner.choose_candidate(tied, dict.fromkeys(clear, 0.5)) == "porter2"


def test_contrast_averages_runs_before_pairing() -> None:
    a = {"q1": [1.0, 0.0, 0.5], "q2": [1.0, 1.0, 1.0]}
    b = {"q1": [0.5, 0.5, 0.5], "q2": [0.5, 0.5, 0.5]}
    result = runner.contrast(a, b, ["q1", "q2"])
    assert result["mean"] == pytest.approx(0.25)
    assert (result["better"], result["worse"], result["n"]) == (1, 0, 2)


def _scores(queries: list[Query], value: dict[str, float]) -> runner.Scores:
    return {
        metric: {
            name: {arm: {q.id: [v] * 3 for q in queries} for arm in runner.ARMS}
            for name, v in value.items()
        }
        for metric in ("ndcg@10", "p@5")
    }


def test_extra_queries_do_not_enter_the_rule() -> None:
    queries = [
        Query("a", "retrieval-exact", "a", ("d",)),
        Query("b", "hiragana-only", "b", ("d",)),
        Query("x", runner.EXTRA_BUCKET, "x", ("d",), population="stem-risk"),
    ]
    scores = _scores(queries, {"T0": 0.4, "T1": 0.5, "porter2": 0.6})
    for arm in ("hybrid", "keyword"):
        scores["ndcg@10"]["porter2"][arm]["x"] = [0.0] * 3
    summary = runner.summarize_heldout(scores, queries, "porter2", control_ok=True)
    assert summary["decision"] == "adopt"
    assert summary["primary_hybrid_t2_minus_t1"]["n"] == 2
    extra = summary["by_bucket_t2_minus_t1"]["hybrid"]["english-stemming/stem-risk"]
    assert extra["mean"] == pytest.approx(-0.5)
    assert summary["t1_minus_t0"]["hybrid"]["mean"] == pytest.approx(0.1)


def test_a_control_that_moved_decides_nothing() -> None:
    queries = [
        Query("a", "retrieval-exact", "a", ("d",)),
        Query("b", "hiragana-only", "b", ("d",)),
    ]
    scores = _scores(queries, {"T1": 0.5, "porter2": 0.6})
    summary = runner.summarize_heldout(scores, queries, "porter2", control_ok=False)
    assert summary["decision"] == "invalid"


def test_splits() -> None:
    dev, heldout = runner.load_queries("public"), runner.load_queries("heldout")
    assert (len(dev), len(heldout)) == (40, 280)
    assert not {q.id for q in dev} & {q.id for q in heldout}
    assert not any(q.bucket == runner.EXTRA_BUCKET for q in dev)
    assert sum(q.bucket == runner.EXTRA_BUCKET for q in heldout) == 40


def test_written_results_are_json(tmp_path) -> None:
    result = {"a": [0.5, 1.0, 1e-07], "b": [True, False], "c": ["x"], "d": {}}
    runner._write(tmp_path / "r.json", result)
    text = (tmp_path / "r.json").read_text(encoding="utf-8")
    assert json.loads(text) == result
    assert "[0.5, 1.0, 1e-07]" in text
