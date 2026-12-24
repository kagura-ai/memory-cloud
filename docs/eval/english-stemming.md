# English stemming for keyword search (Issue #3308)

Does stemming the English tokens of keyword search improve retrieval when it is
combined with semantic search? The sections from "What is compared" to
"Order of work" were committed before the held-out queries were run; the
commits show the order.

**Decision (2026-12-24): do not adopt.** A guard bucket went down
(`hiragana-only` on the keyword arm). Keyword search tokens stay as they are.
See [Result](#result).

## What is compared

| Item | Value |
|---|---|
| T0 | keyword tokens of v0.217.1 (before the consistent ASCII tokenization, #3307) |
| T1 | keyword tokens of v0.218.0, the baseline |
| T2 | T1, with English tokens stemmed on the document and the query side, also inside mixed-language text |
| Arms | `keyword`, `hybrid`; `semantic` as a control |
| Corpus | `backend/tests/eval/fixtures/kagura_l.yaml` (300 documents) |
| Held-out set | its 240 `heldout` queries, unchanged |
| Tuning set | its 40 `public` queries (the dev split) |
| Extra queries | `backend/tests/eval/fixtures/stemming_queries.yaml`: 40 in a new bucket, `english-stemming` |
| Search settings | the harness defaults (`tests/eval/_provisioning.py`): 60/40, no rerank, neural layer off, `recall k=10` |
| Embeddings | `qwen3-embedding:8b` (4096 dimensions), self-hosted |
| Metric | nDCG@10, binary relevance |

All variants of one run search the same stored points: the corpus is embedded
once per run, and only the keyword vectors are rebuilt between variants. The
query embeddings are reused in the same way. The `semantic` arm must therefore
return the same rankings for every variant; if it does not, the run is invalid
and nothing is decided from it.

The embedding model was fixed after the rule and before any variant was run.
The harness default (`text-embedding-3-small`, 512 dimensions) could not be
called from the measuring environment. The one used is in the harness's
registry, and smaller models of its family measured this corpus before
(`results/day4-*.json`). It affects the `hybrid` arm: the better the semantic
half is, the less a change of the keyword half can move it.

## Statistics

- 3 runs, each with its own ingest and its own embeddings.
- A query's value is the mean of its nDCG@10 over the 3 runs. The difference is
  taken per query, T2 − T1.
- 95% interval: `paired_bca_ci` of `backend/tests/eval/stats.py`, 10,000
  resamples, seed 3308.
- **Primary:** T2 − T1 on the `hybrid` arm over the 240 held-out queries.
- **Secondary:** the same on the `keyword` arm.

## Decision rule

"Hybrid" and "keyword" are the mean differences T2 − T1 over the 240 held-out
queries. The rule is read from top to bottom; the first line that holds decides.

1. **Do not adopt** when a guard bucket goes down: the mean difference of
   `retrieval-exact` (30 held-out queries) or `hiragana-only` (35) is below 0 on
   the `hybrid` or on the `keyword` arm. There is no tolerance.
2. **Adopt** when the lower bound of the 95% interval on `hybrid` is above 0.
3. **Adopt as opt-in** when hybrid is at least −0.01 and keyword is at least
   +0.02 (both the mean difference).
4. **Do not adopt** otherwise.

No default changes with this measurement, whatever it decides.

The 40 extra queries do not enter the rule: they were chosen for stemming, so
their mix says nothing about how often it matters. They are reported on their
own, the two halves apart:

- `word-form` (20): the query has another inflection of a word than its document
  (`debounced` / `debounce`). Four of them are in mixed-language text.
- `stem-risk` (20): 12 where the query word shares a stem with a different word
  of another document (`custom` / `customer`), and 8 that are one identifier
  (`merge_contexts`).

Also reported without a role in the rule: T1 − T0, and hybrid − semantic for
each variant (the hybrid weights were chosen on the T0 tokens).

## Choosing T2 on the dev split

"Stemming" leaves two choices open. These four candidates are compared on the
40 `public` queries only (3 runs, as above):

| Candidate | Stemmer | Tokens |
|---|---|---|
| `porter2` | Snowball English (Porter2) | the stem replaces the token |
| `porter2-both` | Snowball English (Porter2) | the token and, where it differs, its stem |
| `plural` | plural endings only (Harman's S-stemmer) | the stem replaces the token |
| `plural-both` | plural endings only (Harman's S-stemmer) | the token and, where it differs, its stem |

The candidate with the highest `hybrid` nDCG@10 becomes T2. Within 0.001 of the
highest, the higher `keyword` nDCG@10 decides; if those are within 0.001 as
well, the one listed first. The dev split has no `hiragana-only` and no
`cross-source` query, so it cannot say anything about those.

**Chosen on 2026-12-24: `porter2-both`** (`results/stemming-dev-2026-12-24.json`,
nDCG@10 over the 40 dev queries):

| | keyword | semantic | hybrid |
|---|---|---|---|
| T0 | 0.4788 | 0.8165 | 0.7458 |
| T1 | 0.4694 | 0.8165 | 0.7395 |
| `porter2` | 0.6633 | 0.8165 | 0.7637 |
| **`porter2-both`** | 0.5955 | 0.8165 | **0.7741** |
| `plural` | 0.5285 | 0.8165 | 0.7224 |
| `plural-both` | 0.5090 | 0.8165 | 0.7013 |

A token is English when it consists of three or more ASCII letters. Everything
else (`k8s`, `python3`, `c#`, Japanese) stays as it is in T1.

## Order of work

1. This rule and the extra queries.
2. The variant harness, and the choice of T2 on the dev split.
3. The held-out set and the extra queries, once: one command with all 3 runs. It
   writes its results file only when all of them finished, and refuses to run
   when that file exists. An attempt that stops before (an unreachable service)
   prints no metric and may be started again; it is mentioned in the result.

## Result

Run on 2026-12-24, one attempt, 3 runs:
[`stemming-heldout-2026-12-24.json`](../../backend/tests/eval/results/stemming-heldout-2026-12-24.json).
T2 is `porter2-both`. The control held: in every run the `semantic` arm returned
the same rankings for all variants.

nDCG@10 over the 240 held-out queries:

| | keyword | semantic | hybrid |
|---|---|---|---|
| T0 | 0.4595 | 0.7047 | 0.6475 |
| T1 | 0.4787 | 0.7047 | 0.6721 |
| T2 | 0.5184 | 0.7047 | 0.6823 |

T2 − T1:

| Queries | n | hybrid | keyword |
|---|---|---|---|
| **all held-out** | 240 | **+0.0102** [−0.0112, +0.0327] | **+0.0397** [+0.0191, +0.0631] |
| `retrieval-exact` (guard) | 30 | +0.0123 [0.0000, +0.0615] | 0.0000 |
| `hiragana-only` (guard) | 35 | 0.0000 | **−0.0140** [−0.0477, 0.0000] |
| `cross-source` | 60 | +0.0249 [−0.0124, +0.0660] | +0.0669 [+0.0304, +0.1133] |
| `retrieval-semantic` | 40 | +0.0088 [−0.0673, +0.0954] | +0.0674 [+0.0224, +0.1212] |
| `resource-only` | 35 | +0.0219 [−0.0154, +0.0862] | +0.0465 [−0.0335, +0.1404] |
| `memory-only` | 40 | −0.0131 [−0.0846, +0.0556] | +0.0422 [−0.0165, +0.1160] |
| extra: `word-form` | 20 | +0.1654 [+0.0774, +0.3226] | +0.2360 [+0.1243, +0.3920] |
| extra: `stem-risk` | 20 | −0.0219 [−0.1107, 0.0000] | −0.0075 [−0.0374, 0.0000] |

### Decision by the rule

1. Guard buckets: `hiragana-only` is down on the keyword arm (−0.0140; 2 of 35
   queries worse, none better). This line holds, so: **do not adopt**.

The lines after it did not get to decide, but this is how they read. "Adopt"
does not hold: the lower bound on hybrid is −0.0112. "Adopt as opt-in" would
hold: hybrid is +0.0102 and keyword +0.0397.

**The outcome depends on where the guard is read.** The issue asks that the guard
buckets do not go down and names no arm; this file fixed both arms and no
tolerance before the measurement. Read on the hybrid arm only, no guard went
down and the rule would have given "adopt as opt-in". The rule was not changed
after the fact. Whoever takes this up again should know that the decision rests
on two queries.

### What it says

- Stemming does what it is meant to do for keyword search, clearly when only the
  word form differs. In hybrid search most of that gain disappears: 49 queries
  got better and 46 worse.
- The feared harm is small: 2 of 20 `stem-risk` queries got worse on hybrid
  (`engine` / `engineer`, `custom` / `customer`), and no identifier lookup did.
- The hiragana queries have the same tokens in T1 and T2: with the `-both`
  candidates only the words of the query are stemmed, and the synonyms added to
  it keep their original form (with `porter2` and `plural` they are stemmed
  too). What changed is the rest of the index. The two that got worse carry an English synonym (`search`,
  `finish`), which now also matches the inflected words of English documents,
  and keeping token and stem makes English documents about a third longer, which
  moves the average length that every document is weighted with.

### Without a role in the rule

T1 − T0, the consistent ASCII tokenization itself: hybrid +0.0246
[+0.0048, +0.0472], keyword +0.0191 [−0.0001, +0.0415].

Hybrid − semantic, over the same 240 queries:

| | nDCG@10 | P@5 |
|---|---|---|
| T0 | −0.0572 [−0.1031, −0.0086] | −0.0333 [−0.0483, −0.0183] |
| T1 | −0.0326 [−0.0762, +0.0141] | −0.0233 [−0.0392, −0.0083] |
| T2 | −0.0224 [−0.0671, +0.0236] | −0.0200 [−0.0333, −0.0058] |

The new tokens narrow the gap, but on this corpus and with this embedding model
hybrid search is still not better than semantic search alone, as in
[`retrieval-benchmark.md`](retrieval-benchmark.md#reconsidering-the-6040-hybrid-default-on-knowledge-base-corpora-1404).
The router thresholds were not re-measured.

### Limits

- One corpus of 300 documents, mostly English, with one embedding model. A
  weaker one leaves more for the keyword half to add, so the hybrid numbers may
  differ with the default model.
- The 3 runs are nearly identical (one query differed in one of them): the
  embeddings are close to deterministic. The interval covers the choice of
  queries, not much else.
- T2 was picked on 40 queries, none of them in hiragana.
- The held-out set is used up for this question. Trying another candidate
  (`porter2`, which does not lengthen documents, or synonyms that match only the
  original word and not a stem) needs new queries.

## Reproduce

It needs Postgres, Redis, an embedding provider and a Qdrant instance **of its
own**: the runner recreates the collection for every variant and refuses to start
when it holds points. T0 is read from the git tag `v0.217.1`; T1 is the
tokenizer of the checkout, so a later tokenizer change makes it another T1.

```bash
cd backend && uv sync --locked --extra dev && alembic upgrade head
export EMBEDDING_MODEL=qwen3-embedding:8b EMBEDDING_PROVIDER=self_hosted
PYTHONPATH=src:. python -m tests.eval.stemming_runner dev
PYTHONPATH=src:. python -m tests.eval.stemming_runner heldout \
    --dev-result tests/eval/results/stemming-dev-2026-12-24.json
```

The second command refuses to run while a held-out result is in `results/`.
