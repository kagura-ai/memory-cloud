"""Deterministic tests for the lost-document report (#3341).

Pure functions plus the CLI on files under ``tmp_path``: no database, no
network. The report is informational, so the one property every CLI test
repeats is the exit code: always 0.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.eval.lost_documents import (
    EXIT_OK,
    GOVERNANCE,
    HEADING,
    REFERENCE_DEPTH,
    Change,
    Missed,
    QueryRun,
    ReferenceState,
    build_reference,
    compare,
    extract_run,
    find_missed,
    load_reference,
    main,
    parse_reference,
    rank_of,
    render_report,
)


def _record(query_id: str, expected: list[str], retrieved: list[str]) -> dict[str, Any]:
    return {
        "query_id": query_id,
        "bucket": "retrieval-exact",
        "split": None,
        "p@5": 0.0,
        "rr@10": 0.0,
        "expected": expected,
        "retrieved": retrieved,
    }


def _results(records: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "run_date": "2026-12-27",
        "production_arm": "hybrid_neural",
        "arms": {
            "keyword": {"per_query": [_record("other-arm", ["z"], ["z"])]},
            "hybrid_neural": {"per_query": records},
        },
    }


def _write(path: Path, payload: Any) -> str:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return str(path)


_FILLER = ["f1", "f2", "f3", "f4", "f5", "f6", "f7", "f8", "f9"]


# ------------------------------------------------------------------- pure


def test_rank_of_is_one_based_and_none_when_absent() -> None:
    assert rank_of("b", ["a", "b"]) == 2
    assert rank_of("z", ["a", "b"]) is None


def test_extract_run_reads_the_production_arm_in_file_order() -> None:
    run, skipped = extract_run(_results([_record("q2", ["a"], ["a"]), _record("q1", ["b"], [])]))

    assert list(run) == ["q2", "q1"]
    assert run["q2"] == QueryRun(expected=("a",), retrieved=("a",))
    assert skipped == 0


def test_extract_run_counts_records_without_document_ids() -> None:
    old = {"query_id": "q1", "bucket": "b", "split": None, "p@5": 0.2, "rr@10": 1.0}

    run, skipped = extract_run(_results([old, _record("q2", ["a"], ["a"])]))

    assert list(run) == ["q2"]
    assert skipped == 1


@pytest.mark.parametrize(
    "results",
    [
        [],
        {},
        {"production_arm": "hybrid_neural", "arms": {}},
        {"production_arm": "hybrid_neural", "arms": {"hybrid_neural": {"per_query": []}}},
        _results([{"query_id": "q1", "bucket": "b", "split": None, "p@5": 0.2, "rr@10": 1.0}]),
        _results([{"query_id": "q1", "expected": "a", "retrieved": [1, 2]}]),
        _results(["not a record"]),
    ],
)
def test_extract_run_rejects_results_without_document_ids(results: Any) -> None:
    with pytest.raises(ValueError):
        extract_run(results)


def test_find_missed_reports_rank_or_not_returned() -> None:
    run = {
        "q1": QueryRun(expected=("a",), retrieved=("a", *_FILLER)),  # rank 1: found
        "q2": QueryRun(expected=("b",), retrieved=(*_FILLER[:6], "b")),  # rank 7: missed
        "q3": QueryRun(expected=("c",), retrieved=tuple(_FILLER)),  # not returned
    }

    assert find_missed(run, 5) == [
        Missed(query_id="q2", document="b", rank=7),
        Missed(query_id="q3", document="c", rank=None),
    ]


def test_find_missed_cut_off_is_exactly_k() -> None:
    run = {
        "at_k": QueryRun(expected=("a",), retrieved=(*_FILLER[:4], "a")),  # rank 5: found
        "past_k": QueryRun(expected=("b",), retrieved=(*_FILLER[:5], "b")),  # rank 6: missed
    }

    assert find_missed(run, 5) == [Missed(query_id="past_k", document="b", rank=6)]


def test_find_missed_lists_each_relevant_document_of_a_query() -> None:
    run = {"q1": QueryRun(expected=("a", "b", "c"), retrieved=("a", *_FILLER[:5], "c"))}

    assert find_missed(run, 5) == [
        Missed(query_id="q1", document="b", rank=None),
        Missed(query_id="q1", document="c", rank=7),
    ]


def test_main_says_how_many_records_carry_no_document_ids(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    results = _results(
        [
            _record("q1", ["a"], ["a"]),
            {"query_id": "q2", "bucket": "b", "split": None, "p@5": 0.0, "rr@10": 0.0},
        ]
    )

    assert main(["--retrieval", _write(tmp_path / "results.json", results)]) == 0
    assert "1 per-query record(s) carry no document ids" in capsys.readouterr().out


def test_main_keeps_the_step_summary_when_stdout_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Broken:
        def write(self, _text: str) -> int:
            raise OSError("stdout is gone")

        def flush(self) -> None:
            raise OSError("stdout is gone")

    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setattr("sys.stdout", _Broken())
    results = _results([_record("q1", ["a"], list(_FILLER))])

    assert main(["--retrieval", _write(tmp_path / "results.json", results)]) == 0
    assert "q1" in summary.read_text(encoding="utf-8")


def test_compare_lost_gained_and_unchanged() -> None:
    run = {
        "lost": QueryRun(expected=("a",), retrieved=(*_FILLER[:6], "a")),
        "gained": QueryRun(expected=("b",), retrieved=("b", *_FILLER)),
        "same": QueryRun(expected=("c",), retrieved=("c", *_FILLER)),
    }
    reference = {
        "lost": ("a", *_FILLER),
        "gained": (*_FILLER[:7], "b"),
        "same": ("c", *_FILLER),
    }

    result = compare(run, reference, 5)

    assert result.changes == (
        Change(query_id="lost", kind="lost", document="a", reference_rank=1, run_rank=7),
        Change(query_id="gained", kind="gained", document="b", reference_rank=8, run_rank=1),
    )
    assert (result.worse, result.better, result.mixed) == (1, 1, 0)
    assert (result.compared, result.relevant_total) == (3, 3)
    assert (result.reference_hits, result.run_hits) == (2, 2)


def test_compare_two_relevant_documents_losing_one() -> None:
    run = {"q": QueryRun(expected=("a", "b"), retrieved=("a", *_FILLER))}
    reference = {"q": ("a", "b", *_FILLER)}

    result = compare(run, reference, 5)

    assert result.changes == (
        Change(query_id="q", kind="lost", document="b", reference_rank=2, run_rank=None),
    )
    assert (result.worse, result.better, result.mixed) == (1, 0, 0)
    assert (result.reference_hits, result.run_hits, result.relevant_total) == (2, 1, 2)


def test_compare_rank_change_inside_top_k_is_not_a_loss() -> None:
    run = {"q": QueryRun(expected=("a",), retrieved=(*_FILLER[:4], "a"))}  # rank 5
    reference = {"q": ("a", *_FILLER)}  # rank 1

    result = compare(run, reference, 5)

    assert result.changes == ()
    assert (result.worse, result.better, result.mixed) == (0, 0, 0)
    assert (result.reference_hits, result.run_hits) == (1, 1)


def test_compare_one_query_losing_and_gaining_is_mixed() -> None:
    run = {"q": QueryRun(expected=("a", "b"), retrieved=("b", *_FILLER))}
    reference = {"q": ("a", *_FILLER)}

    result = compare(run, reference, 5)

    assert [c.kind for c in result.changes] == ["lost", "gained"]
    assert (result.worse, result.better, result.mixed) == (0, 0, 1)


def test_compare_lists_unknown_query_ids_and_leaves_them_out_of_totals() -> None:
    run = {
        "both": QueryRun(expected=("a",), retrieved=("a",)),
        "new": QueryRun(expected=("b",), retrieved=()),
    }
    reference = {"both": ("a",), "gone": ("x",)}

    result = compare(run, reference, 5)

    assert result.only_in_run == ("new",)
    assert result.only_in_reference == ("gone",)
    assert (result.compared, result.relevant_total) == (1, 1)


@pytest.mark.parametrize(
    "reference",
    [
        [],
        {},
        {"queries": []},
        {"queries": {"q": "a"}},
        {"queries": {"q": [1]}},
        {"k": 0, "queries": {}},
        {"k": "10", "queries": {}},
        {"k": True, "queries": {}},
    ],
)
def test_parse_reference_rejects_other_shapes(reference: Any) -> None:
    with pytest.raises(ValueError):
        parse_reference(reference)


def test_parse_reference_keeps_at_most_k_ranks() -> None:
    queries, depth = parse_reference({"k": 2, "queries": {"q": ["a", "b", "c"]}})

    assert queries == {"q": ("a", "b")}
    assert depth == 2


def test_render_report_skips_comparison_deeper_than_the_reference() -> None:
    run = {"q": QueryRun(expected=("a",), retrieved=("a",))}
    reference = ReferenceState(path="ref.json", queries={"q": ("a",)}, depth=3)

    text = render_report(run, 5, reference)

    assert "fewer than --k 5; comparison skipped" in text
    assert "Compared with the reference" not in text


def test_render_report_escapes_table_cells() -> None:
    run = {"q|1": QueryRun(expected=("a\nb",), retrieved=())}

    text = render_report(run, 5, ReferenceState())

    assert "| q\\|1 | a b | not returned |" in text


def test_build_reference_matches_the_documented_format() -> None:
    results = _results([_record("q1", ["a"], [f"d{i}" for i in range(12)])])

    reference = build_reference(results, source="ci-nightly-retrieval-2026-12-27.json")

    assert set(reference) == {"_meta", "k", "queries"}
    assert reference["_meta"]["governance"] == GOVERNANCE
    assert "ci-nightly-retrieval-2026-12-27.json" in reference["_meta"]["source"]
    assert reference["k"] == REFERENCE_DEPTH
    assert reference["queries"] == {"q1": [f"d{i}" for i in range(REFERENCE_DEPTH)]}


def test_load_reference_missing_file_is_not_an_error(tmp_path: Path) -> None:
    state = load_reference(str(tmp_path / "golden_reference.json"))

    assert state.queries is None
    assert state.note is None


# -------------------------------------------------------------------- CLI


@pytest.fixture(autouse=True)
def _no_step_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)


def test_main_reports_missed_and_missing_reference(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    retrieval = _write(
        tmp_path / "results.json",
        _results(
            [
                _record("q1", ["a"], ["a", *_FILLER]),
                _record("q2", ["b"], [*_FILLER[:6], "b"]),
                _record("q3", ["c"], _FILLER),
            ]
        ),
    )
    reference = tmp_path / "golden_reference.json"

    code = main(["--retrieval", retrieval, "--reference", str(reference)])

    out = capsys.readouterr().out
    assert code == EXIT_OK
    assert out.startswith(HEADING)
    assert "| q2 | b | 7 |" in out
    assert "| q3 | c | not returned |" in out
    assert "| q1 |" not in out
    assert "No reference is recorded yet" in out
    assert "--print-reference" in out
    assert not reference.exists()


def test_main_compares_with_the_reference(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    retrieval = _write(
        tmp_path / "results.json",
        _results(
            [
                _record("q1", ["a", "b"], ["a", *_FILLER]),
                _record("q2", ["c"], ["c", *_FILLER]),
                _record("q3", ["d"], [*_FILLER[:4], "d"]),
                _record("new", ["e"], ["e"]),
            ]
        ),
    )
    reference = _write(
        tmp_path / "reference.json",
        {
            "_meta": {"governance": GOVERNANCE, "source": "test"},
            "k": 10,
            "queries": {
                "q1": ["a", "b", *_FILLER[:8]],
                "q2": [*_FILLER[:7], "c"],
                "q3": ["d", *_FILLER],
                "gone": ["x"],
            },
        },
    )

    code = main(["--retrieval", retrieval, "--reference", reference])

    out = capsys.readouterr().out
    assert code == EXIT_OK
    assert "| q1 | lost | b | 2 | not returned |" in out
    assert "| q2 | gained | c | 8 | 1 |" in out
    assert "| q3 | lost" not in out  # rank 1 -> 5 stays inside the top 5
    assert (
        "recall@5 of relevant documents: 0.7500 (3/4) -> 0.7500 (3/4); "
        "queries worse 1, better 1, mixed 0 (of 3 compared)."
    ) in out
    assert "Queries the reference does not know (not compared): new." in out
    assert "Queries only the reference knows (not compared): gone." in out


def test_main_honours_k(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    retrieval = _write(
        tmp_path / "results.json", _results([_record("q1", ["a"], [*_FILLER[:6], "a"])])
    )

    assert main(["--retrieval", retrieval, "--k", "10"]) == EXIT_OK

    out = capsys.readouterr().out
    assert "Every relevant document is in the top 10." in out
    assert "No reference file was given" in out


def test_main_missing_results_file_exits_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = main(["--retrieval", str(tmp_path / "absent.json")])

    out = capsys.readouterr().out
    assert code == EXIT_OK
    assert "Report unavailable: retrieval results file not found" in out


def test_main_malformed_results_json_exits_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    broken = tmp_path / "results.json"
    broken.write_text("{not json", encoding="utf-8")

    code = main(["--retrieval", str(broken)])

    assert code == EXIT_OK
    assert "Report unavailable: retrieval results file unreadable" in capsys.readouterr().out


def test_main_results_without_the_new_keys_exits_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    old = {"query_id": "q1", "bucket": "b", "split": None, "p@5": 0.2, "rr@10": 1.0}
    retrieval = _write(tmp_path / "results.json", _results([old]))

    code = main(["--retrieval", retrieval])

    assert code == EXIT_OK
    assert "carry no document ids" in capsys.readouterr().out


def test_main_archived_results_file_exits_zero(capsys: pytest.CaptureFixture[str]) -> None:
    """A real results file from before the document ids were recorded."""
    archived = Path(__file__).resolve().parent / "results" / "2026-06-10.json"

    code = main(["--retrieval", str(archived)])

    assert code == EXIT_OK
    assert "Report unavailable" in capsys.readouterr().out


@pytest.mark.parametrize("content", ["{not json", "[]", '{"queries": {"q1": "a"}}'])
def test_main_malformed_reference_still_reports_missed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], content: str
) -> None:
    retrieval = _write(tmp_path / "results.json", _results([_record("q1", ["a"], _FILLER)]))
    reference = tmp_path / "reference.json"
    reference.write_text(content, encoding="utf-8")

    code = main(["--retrieval", retrieval, "--reference", str(reference)])

    out = capsys.readouterr().out
    assert code == EXIT_OK
    assert "| q1 | a | not returned |" in out
    assert "The reference could not be used" in out
    assert "comparison skipped" in out


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--no-such-flag"],
        ["--retrieval", "x.json", "--k", "five"],
        ["--retrieval", "x.json", "--k", "0"],
    ],
)
def test_main_bad_arguments_exit_zero(argv: list[str]) -> None:
    assert main(argv) == EXIT_OK


def test_main_unwritable_step_summary_exits_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    retrieval = _write(tmp_path / "results.json", _results([_record("q1", ["a"], ["a"])]))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "no-such-dir" / "summary.md"))

    code = main(["--retrieval", retrieval])

    captured = capsys.readouterr()
    assert code == EXIT_OK
    assert HEADING in captured.out
    assert "lost-documents: report unavailable" in captured.err


def test_main_appends_to_the_step_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    retrieval = _write(tmp_path / "results.json", _results([_record("q1", ["a"], _FILLER)]))
    summary = tmp_path / "summary.md"
    summary.write_text("## Earlier section\n", encoding="utf-8")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))

    code = main(["--retrieval", retrieval])

    out = capsys.readouterr().out
    text = summary.read_text(encoding="utf-8")
    assert code == EXIT_OK
    assert text.startswith("## Earlier section\n")
    assert text == "## Earlier section\n" + out
    assert "| q1 | a | not returned |" in text


def test_main_unavailable_report_also_reaches_the_step_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))

    assert main(["--retrieval", str(tmp_path / "absent.json")]) == EXIT_OK

    assert "Report unavailable" in summary.read_text(encoding="utf-8")


def test_print_reference_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    retrieval = _write(
        tmp_path / "results.json",
        _results(
            [
                _record("q1", ["a", "b"], ["a", *_FILLER]),
                _record("q2", ["c"], [*_FILLER[:6], "c"]),
            ]
        ),
    )
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))

    assert main(["--retrieval", retrieval, "--print-reference"]) == EXIT_OK

    printed = capsys.readouterr().out
    assert not summary.exists()  # the helper mode only prints
    reference = json.loads(printed)
    assert reference["_meta"]["governance"] == GOVERNANCE
    assert reference["queries"]["q2"] == [*_FILLER[:6], "c"]

    # The printed reference, saved as a file, compares clean against its own run.
    reference_path = tmp_path / "golden_reference.json"
    reference_path.write_text(printed, encoding="utf-8")
    assert main(["--retrieval", retrieval, "--reference", str(reference_path)]) == EXIT_OK

    out = capsys.readouterr().out
    assert "No relevant document entered or left the top 5." in out
    assert "recall@5 of relevant documents: 0.3333 (1/3) -> 0.3333 (1/3)" in out
    assert "queries worse 0, better 0, mixed 0 (of 2 compared)." in out
    assert "not compared" not in out


def test_print_reference_on_an_unusable_results_file_exits_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = main(["--retrieval", str(tmp_path / "absent.json"), "--print-reference"])

    captured = capsys.readouterr()
    assert code == EXIT_OK
    assert captured.out == ""
    assert "lost-documents: report unavailable" in captured.err
