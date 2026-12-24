# English stemming for keyword search (Issue #3308)

Does stemming the English tokens of keyword search improve retrieval when it is
combined with semantic search? This file holds the decision rule, committed
before any variant was run, and later the result.

**Status: T2 chosen on the dev split; the held-out set is not measured yet.**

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
