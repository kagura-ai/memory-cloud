"""Report which golden documents a retrieval run lost (#3341).

``retrieval.overall_p5_floor`` (``ci_gates.py``) is a drift signal with a
jitter margin: a run stays above the floor while several queries lose a
relevant document, and an aggregate cannot say which ones. This module reads
the document ids the retrieval runner records per query (``expected`` /
``retrieved``, golden corpus only) and writes a short markdown section:

- **Missed**: the queries with a relevant document outside the top ``k`` of
  this run, with the document's rank in the run (or "not returned").
- **Compared with the reference** (when a reference file exists): per query,
  the relevant documents that were in the reference's top ``k`` and are not in
  this run's ("lost"), the opposite ("gained"), and one line of totals.

The report is informational. It NEVER fails the job: the exit code is 0 for a
missing or unreadable results file, results without the document ids (an older
file, or a corpus with splits), a malformed reference and query ids that only
one side knows. Each of those becomes a one-line note in the section.

Reference file (``fixtures/golden_reference.json``)::

    {
      "_meta": {"governance": "...", "source": "..."},
      "k": 10,
      "queries": {"<query_id>": ["<document id at rank 1>", "..."]}
    }

``k`` is the number of ranks kept per query. Governance mirrors
``fixtures/ci_baseline.json``: the file changes only through a normal PR, with
rows taken from a real workflow run's results file (``--print-reference`` prints
them); CI never rewrites it.

Usage::

    python -m tests.eval.lost_documents --retrieval <results.json> \\
        [--reference tests/eval/fixtures/golden_reference.json] [--k 5]
    python -m tests.eval.lost_documents --retrieval <results.json> --print-reference
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

EXIT_OK = 0
DEFAULT_K = 5
# Ranks kept per query in a reference file (the runner records at most 10).
REFERENCE_DEPTH = 10

HEADING = "## Golden documents lost (#3341)"
NOT_RETURNED = "not returned"

GOVERNANCE = (
    "Update this file ONLY via a normal PR, with rows taken from a real nightly "
    "run's results file (python -m tests.eval.lost_documents --retrieval "
    "<results.json> --print-reference). CI must never rewrite this file: a "
    "reference that follows every run cannot show what a run lost."
)


@dataclass(frozen=True)
class QueryRun:
    """Document ids of one query in one run.

    Attributes:
        expected: The relevant document ids.
        retrieved: The ranked document ids as returned, best first.
    """

    expected: tuple[str, ...]
    retrieved: tuple[str, ...]


@dataclass(frozen=True)
class Missed:
    """A relevant document outside the top k of the run.

    Attributes:
        query_id: The query.
        document: The relevant document id.
        rank: 1-based rank in the run, ``None`` when it was not returned.
    """

    query_id: str
    document: str
    rank: int | None


@dataclass(frozen=True)
class Change:
    """A relevant document that entered or left the top k against the reference.

    Attributes:
        query_id: The query.
        kind: ``"lost"`` (in the reference's top k, not in the run's) or
            ``"gained"`` (the opposite).
        document: The relevant document id.
        reference_rank: 1-based rank in the reference, ``None`` when absent.
        run_rank: 1-based rank in the run, ``None`` when it was not returned.
    """

    query_id: str
    kind: str
    document: str
    reference_rank: int | None
    run_rank: int | None


@dataclass(frozen=True)
class Comparison:
    """A run compared with a reference over the queries both know.

    Attributes:
        k: The cut-off the comparison used.
        changes: Lost and gained documents, in the run's query order.
        compared: Number of queries present on both sides.
        relevant_total: Relevant documents over the compared queries.
        reference_hits: Of those, how many the reference had in its top k.
        run_hits: Of those, how many the run has in its top k.
        worse: Queries that only lost documents.
        better: Queries that only gained documents.
        mixed: Queries that lost and gained documents.
        only_in_run: Query ids the reference does not know.
        only_in_reference: Query ids the run does not know.
    """

    k: int
    changes: tuple[Change, ...] = ()
    compared: int = 0
    relevant_total: int = 0
    reference_hits: int = 0
    run_hits: int = 0
    worse: int = 0
    better: int = 0
    mixed: int = 0
    only_in_run: tuple[str, ...] = ()
    only_in_reference: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReferenceState:
    """What is known about the reference file when the report is rendered.

    Attributes:
        path: The path given with ``--reference`` (``None`` when not given).
        queries: Ranked ids per query, ``None`` when no usable reference.
        depth: Ranks kept per query in the reference.
        note: Why the reference is unusable (``None`` when it is usable or
            simply does not exist).
    """

    path: str | None = None
    queries: dict[str, tuple[str, ...]] | None = None
    depth: int = REFERENCE_DEPTH
    note: str | None = None


def rank_of(document: str, ranked: tuple[str, ...] | list[str]) -> int | None:
    """Return the 1-based rank of ``document`` in ``ranked``, or ``None``."""
    for position, candidate in enumerate(ranked, start=1):
        if candidate == document:
            return position
    return None


def _in_top_k(rank: int | None, k: int) -> bool:
    return rank is not None and rank <= k


def _string_list(value: Any) -> tuple[str, ...] | None:
    """Return ``value`` as a tuple of strings, or ``None`` when it is not one."""
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        return None
    return tuple(value)


def extract_run(results: Any) -> tuple[dict[str, QueryRun], int]:
    """Pick the per-query document ids of the production arm out of a results file.

    The retrieval runner writes every arm under ``arms`` and names the one the
    contract reads in ``production_arm`` (the top-level ``overall`` mirrors
    it), so the report follows the same arm.

    Args:
        results: The parsed retrieval results JSON.

    Returns:
        ``(queries, skipped)``: the document ids per query id, in file order,
        and the number of records that carry no document ids.

    Raises:
        ValueError: The file has no per-query records for the production arm,
            or none of them carries document ids.
    """
    if not isinstance(results, dict):
        raise ValueError("the results file is not a JSON object")
    arms = results.get("arms")
    arm_name = results.get("production_arm")
    block = arms.get(arm_name) if isinstance(arms, dict) and isinstance(arm_name, str) else None
    records = block.get("per_query") if isinstance(block, dict) else None
    if not isinstance(records, list) or not records:
        raise ValueError("the results file has no per-query records for the production arm")

    queries: dict[str, QueryRun] = {}
    skipped = 0
    for record in records:
        query_id = record.get("query_id") if isinstance(record, dict) else None
        expected = _string_list(record.get("expected")) if isinstance(record, dict) else None
        retrieved = _string_list(record.get("retrieved")) if isinstance(record, dict) else None
        if not isinstance(query_id, str) or expected is None or retrieved is None:
            skipped += 1
            continue
        queries[query_id] = QueryRun(expected=expected, retrieved=retrieved)
    if not queries:
        raise ValueError(
            "the per-query records carry no document ids "
            "(a results file from before #3341, or a corpus with splits)"
        )
    return queries, skipped


def parse_reference(reference: Any) -> tuple[dict[str, tuple[str, ...]], int]:
    """Validate a parsed reference file.

    Args:
        reference: The parsed reference JSON.

    Returns:
        ``(queries, depth)``: the ranked ids per query id and the number of
        ranks the file keeps per query.

    Raises:
        ValueError: The file does not have the documented shape.
    """
    if not isinstance(reference, dict):
        raise ValueError("the reference is not a JSON object")
    raw_queries = reference.get("queries")
    if not isinstance(raw_queries, dict):
        raise ValueError('the reference has no "queries" object')
    depth = reference.get("k", REFERENCE_DEPTH)
    if isinstance(depth, bool) or not isinstance(depth, int) or depth <= 0:
        raise ValueError('the reference "k" is not a positive integer')
    queries: dict[str, tuple[str, ...]] = {}
    for query_id, ranked in raw_queries.items():
        ranked_ids = _string_list(ranked)
        if ranked_ids is None:
            raise ValueError(f"the reference row of query {query_id!r} is not a list of ids")
        queries[query_id] = ranked_ids[:depth]
    return queries, depth


def find_missed(run: dict[str, QueryRun], k: int) -> list[Missed]:
    """List the relevant documents outside the top ``k`` of the run.

    Args:
        run: Document ids per query id.
        k: The cut-off.

    Returns:
        One entry per missed document, in the run's query order.
    """
    missed: list[Missed] = []
    for query_id, query in run.items():
        for document in query.expected:
            rank = rank_of(document, query.retrieved)
            if not _in_top_k(rank, k):
                missed.append(Missed(query_id=query_id, document=document, rank=rank))
    return missed


def compare(run: dict[str, QueryRun], reference: dict[str, tuple[str, ...]], k: int) -> Comparison:
    """Compare a run with a reference, relevant document by relevant document.

    A document that stays inside the top ``k`` at another rank is neither lost
    nor gained. Queries only one side knows are listed and left out of the
    totals.

    Args:
        run: Document ids per query id.
        reference: Ranked ids per query id from the reference file.
        k: The cut-off.

    Returns:
        The changes and totals over the queries both sides know.
    """
    changes: list[Change] = []
    compared = relevant_total = reference_hits = run_hits = 0
    worse = better = mixed = 0
    for query_id, query in run.items():
        if query_id not in reference:
            continue
        compared += 1
        lost = gained = 0
        for document in query.expected:
            reference_rank = rank_of(document, reference[query_id])
            run_rank = rank_of(document, query.retrieved)
            was_in = _in_top_k(reference_rank, k)
            is_in = _in_top_k(run_rank, k)
            relevant_total += 1
            reference_hits += was_in
            run_hits += is_in
            if was_in == is_in:
                continue
            kind = "lost" if was_in else "gained"
            lost += was_in
            gained += is_in
            changes.append(
                Change(
                    query_id=query_id,
                    kind=kind,
                    document=document,
                    reference_rank=reference_rank,
                    run_rank=run_rank,
                )
            )
        if lost and gained:
            mixed += 1
        elif lost:
            worse += 1
        elif gained:
            better += 1
    return Comparison(
        k=k,
        changes=tuple(changes),
        compared=compared,
        relevant_total=relevant_total,
        reference_hits=reference_hits,
        run_hits=run_hits,
        worse=worse,
        better=better,
        mixed=mixed,
        only_in_run=tuple(q for q in run if q not in reference),
        only_in_reference=tuple(q for q in reference if q not in run),
    )


def build_reference(results: Any, source: str) -> dict[str, Any]:
    """Build the reference file content from a retrieval results file.

    Args:
        results: The parsed retrieval results JSON.
        source: Where the rows come from (the results file's name).

    Returns:
        The reference as a JSON-serializable dict.

    Raises:
        ValueError: The results file carries no document ids per query.
    """
    run, _ = extract_run(results)
    run_date = results.get("run_date")
    arm = results.get("production_arm")
    return {
        "_meta": {
            "issue": "#3341",
            "governance": GOVERNANCE,
            "source": f"{source} (run_date {run_date}, arm {arm})",
        },
        "k": REFERENCE_DEPTH,
        "queries": {
            query_id: list(query.retrieved[:REFERENCE_DEPTH]) for query_id, query in run.items()
        },
    }


def _cell(value: str) -> str:
    """Make ``value`` safe inside a markdown table cell."""
    return value.replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def _rank_text(rank: int | None) -> str:
    return NOT_RETURNED if rank is None else str(rank)


def _id_list(query_ids: tuple[str, ...]) -> str:
    return ", ".join(_cell(q) for q in query_ids)


def _ratio(hits: int, total: int) -> str:
    return f"{hits / total:.4f} ({hits}/{total})" if total else f"n/a ({hits}/{total})"


def render_missed(missed: list[Missed], k: int) -> list[str]:
    """Render the "missed" part of the section as markdown lines."""
    lines = [f"### Missed in this run (top {k})", ""]
    if not missed:
        lines.append(f"Every relevant document is in the top {k}.")
        return lines
    queries = len({m.query_id for m in missed})
    lines += [
        f"{len(missed)} relevant document(s) of {queries} query(ies) are outside the top {k}.",
        "",
        "| query | document | rank in this run |",
        "|---|---|---|",
    ]
    lines += [
        f"| {_cell(m.query_id)} | {_cell(m.document)} | {_rank_text(m.rank)} |" for m in missed
    ]
    return lines


def render_comparison(comparison: Comparison) -> list[str]:
    """Render the "compared with the reference" part as markdown lines."""
    k = comparison.k
    lines = [
        f"### Compared with the reference (top {k})",
        "",
        (
            f"recall@{k} of relevant documents: "
            f"{_ratio(comparison.reference_hits, comparison.relevant_total)} -> "
            f"{_ratio(comparison.run_hits, comparison.relevant_total)}; "
            f"queries worse {comparison.worse}, better {comparison.better}, "
            f"mixed {comparison.mixed} (of {comparison.compared} compared)."
        ),
    ]
    if comparison.changes:
        lines += [
            "",
            "| query | change | document | reference rank | rank in this run |",
            "|---|---|---|---|---|",
        ]
        lines += [
            (
                f"| {_cell(c.query_id)} | {c.kind} | {_cell(c.document)} | "
                f"{_rank_text(c.reference_rank)} | {_rank_text(c.run_rank)} |"
            )
            for c in comparison.changes
        ]
    else:
        lines += ["", f"No relevant document entered or left the top {k}."]
    if comparison.only_in_run:
        lines += [
            "",
            f"Queries the reference does not know (not compared): "
            f"{_id_list(comparison.only_in_run)}.",
        ]
    if comparison.only_in_reference:
        lines += [
            "",
            f"Queries only the reference knows (not compared): "
            f"{_id_list(comparison.only_in_reference)}.",
        ]
    return lines


def render_report(
    run: dict[str, QueryRun],
    k: int,
    reference: ReferenceState,
    skipped: int = 0,
) -> str:
    """Render the whole markdown section.

    Args:
        run: Document ids per query id of this run.
        k: The cut-off.
        reference: The reference, or why there is none.
        skipped: Per-query records of the run without document ids.

    Returns:
        The markdown section, without a trailing newline.
    """
    lines = [HEADING, "", "Informational: this section never fails the job.", ""]
    lines += render_missed(find_missed(run, k), k)
    if skipped:
        lines += ["", f"{skipped} per-query record(s) carry no document ids and are left out."]
    lines.append("")
    if reference.queries is not None and k > reference.depth:
        lines.append(
            f"The reference keeps the top {reference.depth} per query, fewer than "
            f"--k {k}; comparison skipped."
        )
    elif reference.queries is not None:
        lines += render_comparison(compare(run, reference.queries, k))
    elif reference.note is not None:
        lines.append(f"The reference could not be used ({reference.note}); comparison skipped.")
    elif reference.path is not None:
        lines.append(
            f"No reference is recorded yet (`{reference.path}`). To add one, run "
            "`python -m tests.eval.lost_documents --retrieval <results.json> "
            "--print-reference` on a real nightly run's results file and commit the "
            "output as that file through a normal PR."
        )
    else:
        lines.append("No reference file was given (`--reference`); nothing to compare with.")
    return "\n".join(lines)


def render_unavailable(reason: str) -> str:
    """Render the section for a run whose document ids cannot be read."""
    return "\n".join([HEADING, "", f"Report unavailable: {reason}. This never fails the job."])


def _read_json(path: str, what: str) -> Any:
    """Read a JSON file.

    Raises:
        ValueError: The file is missing, unreadable or not JSON. The message
            is a one-line reason fit for the report.
    """
    p = Path(path)
    if not p.is_file():
        raise ValueError(f"{what} file not found: {p}")
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"{what} file unreadable: {p} ({type(exc).__name__})") from exc


def load_reference(path: str | None) -> ReferenceState:
    """Load the reference file; every problem becomes a note, never an error.

    Args:
        path: The ``--reference`` path, or ``None``.

    Returns:
        The reference state for :func:`render_report`.
    """
    if path is None:
        return ReferenceState()
    if not Path(path).is_file():
        return ReferenceState(path=path)
    try:
        queries, depth = parse_reference(_read_json(path, "reference"))
    except ValueError as exc:
        return ReferenceState(path=path, note=str(exc))
    return ReferenceState(path=path, queries=queries, depth=depth)


def _build_section(args: argparse.Namespace) -> str:
    if args.k <= 0:
        raise ValueError(f"--k must be a positive integer, got {args.k}")
    run, skipped = extract_run(_read_json(args.retrieval, "retrieval results"))
    return render_report(run, args.k, load_reference(args.reference), skipped=skipped)


def _print_reference(args: argparse.Namespace) -> None:
    results = _read_json(args.retrieval, "retrieval results")
    reference = build_reference(results, source=Path(args.retrieval).name)
    print(json.dumps(reference, indent=2, ensure_ascii=False))


def main(argv: list[str] | None = None) -> int:
    """Write the lost-document section; the exit code is always 0."""
    ap = argparse.ArgumentParser(
        description="Report golden documents lost in a retrieval run (#3341, never fails)"
    )
    ap.add_argument("--retrieval", required=True, help="retrieval-runner results JSON")
    ap.add_argument(
        "--reference",
        help="reference JSON (fixtures/golden_reference.json); it may not exist yet",
    )
    ap.add_argument("--k", type=int, default=DEFAULT_K, help=f"top-k cut-off (default {DEFAULT_K})")
    ap.add_argument(
        "--print-reference",
        action="store_true",
        help="print a reference file built from --retrieval to stdout and stop",
    )
    try:
        args = ap.parse_args(argv)
    except SystemExit:
        # argparse already printed the usage; a bad flag must not fail the job.
        return EXIT_OK

    # Informational step: nothing here may turn the job red, so every failure
    # (unreadable input, unexpected shape, unwritable summary) becomes a note.
    try:
        if args.print_reference:
            _print_reference(args)
            return EXIT_OK
        try:
            section = _build_section(args)
        except ValueError as exc:
            section = render_unavailable(str(exc))
        # The summary first, and each write on its own: a stdout that cannot
        # take the text must not cost the run summary, and the other way round.
        step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if step_summary:
            try:
                with open(step_summary, "a", encoding="utf-8") as fh:
                    fh.write(section + "\n")
            except OSError as exc:
                _note(exc)
        print(section)
        # Flushed here: an error at interpreter shutdown would exit 120.
        sys.stdout.flush()
    except Exception as exc:
        _note(exc)
        _silence_stdout()
    return EXIT_OK


def _note(exc: BaseException) -> None:
    print(f"lost-documents: report unavailable ({type(exc).__name__}: {exc})", file=sys.stderr)


def _silence_stdout() -> None:
    """Point stdout at the null device so a failed write cannot resurface at exit."""
    try:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
    except OSError:
        pass


if __name__ == "__main__":
    raise SystemExit(main())
