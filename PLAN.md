# Rebuild plan

The V1 system kept trials in SQLite, a BM25 index in a pickle, and embeddings
in a `.npy` file, with relevance judgments in a JSON file that referenced
`(query_text, nct_id)`. That works until you want to know *why* a label was
given: the ranking it was assigned against no longer exists anywhere.

This rebuild puts trials, searches, what each search showed, and the labels
collected on top of it in one Postgres database, so that labels stay
interpretable after the retriever changes.

Phases run in dependency order. Tests are written inside each phase; a phase
that ends without tests is not finished.

---

## Phase 1 — Schema and migrations (this commit)

Postgres with pgvector, Alembic from the first commit.

Done when `alembic upgrade head` builds the schema from nothing and
`alembic downgrade base` removes it completely — verified by
`tests/test_migration_roundtrip.py`, which runs a full cycle twice.

### Decisions

**D1 — `conditions` and `interventions` are denormalised.**
`text[]` and `jsonb` on `trials`, not child tables. This removes the N+1 read
the SQLite layer had (`get_all_trials` issued two extra queries per trial) and
makes filtering a containment test against a GIN index. Facet counts remain
available through `unnest(conditions) + GROUP BY`.

The ceiling is known: if a controlled vocabulary is ever needed — MeSH codes,
synonym normalisation — the way in is a lookup table alongside these columns,
mapping raw strings to canonical concepts. Not re-normalising `trials`.

**D2 — `trial_search_text()` is the single definition of the retrievable text.**
The generated `search_tsv` is built by calling it, and phase 2 embeds the
result of calling it. There is deliberately no stored `search_text` column:
two copies of the same concatenation in DDL is a divergence waiting to
happen. A test asserts that
`to_tsvector('english', trial_search_text(...)) = search_tsv`, so the two
consumers cannot drift apart even in principle.

The field order matches the V1 `search_text` exactly — title, brief_summary,
conditions, intervention names — so that replacing BM25 with `ts_rank`
changes the scoring function and nothing else.

**D3 — the tsvector is unweighted.**
`setweight()` would be a second variable moving at the same time as the
BM25 → `ts_rank` substitution. Field weighting is a later experiment,
measured on its own.

**D4 — `eligibility_criteria` is stored but not indexed into `search_tsv`.**
It is not in the V1 BM25 input either. Adding it is a third isolated step.

**D5 — one embedding model, `vector(384)`.**
Matching `all-MiniLM-L6-v2`. Changing the model is a migration plus a full
re-ingestion, by design. A second dimension would mean two query paths, two
indexes, and two populations of searches to keep apart during evaluation —
for a comparison that is an experiment, not a feature. BioLORD stays a
benchmark script that writes a report, not a column of the service.

**D6 — the migration hardcodes `vector(384)`; settings do not feed it.**
A migration is a historical record. If it read `settings.embedding_dim`,
replaying it later would reconstruct a schema that never existed. The link is
kept honest by a test asserting the live column still matches
`Settings.embedding_dim`. This is the one deliberate exception to "no
hardcoded constants".

**D7 — `relevance_labels` has a composite foreign key into `search_results`.**
`(search_id, nct_id)` references `search_results (search_id, nct_id)`, so a
trial can only be labelled for a search that actually showed it. This is the
reason `search_results` exists as its own table, and the constraint makes the
invariant structural instead of conventional.

**D8 — relevance is graded `0/1/2`, not boolean.**
nDCG@10 is a headline metric in `BENCHMARK_CARD.md` and it exists only
because grade 2 outranks grade 1. A boolean column would make every published
nDCG number unreproducible. Grade 0 is a first-class value: the imported label
set contains none (it was candidate-based and only recorded positives), and
capturing explicit negatives is most of the value of collecting labels live.

**D9 — `searches` records `method` + `params`, not `alpha`.**
Linear fusion is parameterised by alpha and RRF by `k`; one numeric column
cannot describe both. Evaluation reports group by `(method, params)`.

**D10 — `searches.origin` separates traffic populations.**
One evaluation sweep is 46 queries times N methods. Without `origin`, that
traffic is indistinguishable from real use and phase 5 cannot say which
population a number came from. Patient-case matching keeps its cases in
`eval/patient_cases.json` — they are inputs, not system state — and is
recorded in the database as searches with `origin = 'patient_case'`.

**D11 — `phases` is `text[]`.**
The V1 ingestion joined the API's phase array with `", "`, and the API filter
did an exact string match, so a `["PHASE2","PHASE3"]` trial never matched a
`PHASE2` filter. The bug is covered by a test.

**D12 — `nct_id` is the primary key.**
A stable natural key that every evaluation artefact and every API path
already uses. A surrogate id would add a lookup to each of those and return
nothing.

**D13 — `searches.embedding_model` is NULL exactly when no embedding was used.**
Enforced by a CHECK against `method`. Recording a model for a purely lexical
search would be a lie that later reads cannot detect.

**D14 — a retrieval component is recorded in full or not at all.**
`(lexical_rank, lexical_score)` are both present or both absent, likewise for
the semantic pair; a half-recorded component is always a writer bug. Both
components absent is legal and means one specific thing: a reconstructed pool
where the order shown is known but the scores behind it are not. Such a row
must not claim a `fused_score` either.

This constraint is the shape it is because of phase 1b. The first version
required every result to carry at least one component rank and a non-null
`fused_score`, which would have forced the historical import to invent
numbers — putting fabricated ranks beside measured ones with nothing to tell
them apart. The schema now distinguishes "measured" from "reconstructed"
rather than making them look alike.

---

## Phase 1b — Importing the historical label set (next commit)

The 430 existing judgments across 46 queries were collected against a ranking
that no longer exists. They are migrated as one synthetic `searches` row per
query — `origin = 'import'`, `method = 'linear'`, `params = {"alpha": 0.5}`,
`embedding_model = 'all-MiniLM-L6-v2'` — with `search_results` reconstructed
from the order the judgments appear in, and labels attached as
`label_source = 'imported_v1'`.

Kept as a separate commit from the DDL so that a mistake in the rank
reconstruction can be redone without touching the schema. The script is
idempotent: it replaces the `origin = 'import'` population and leaves labels
collected through the API alone.

**Sequencing note.** The import is written in phase 1b but cannot *run* until
phase 2 has loaded the corpus: `search_results` references `trials`, so a
judged trial has to exist first. Run against an empty or partial corpus it
refuses and names the missing trials, rather than importing a silently
smaller pool — recall denominators computed from a truncated pool would be
wrong with nothing to reveal it. `--skip-missing` overrides that knowingly
and reports what it dropped.

The reconstruction is lossy in two specific ways, both worth stating plainly.

The recorded ranks are the order the judgments were *written down*, which is
not guaranteed to be the order they were *shown in*. And only positively
judged trials were ever written down — the unjudged remainder of each top-10
is gone, so an imported result list is shorter than the list the reviewer
actually saw. The imported searches therefore carry no component ranks and no
scores at all.

They are good enough to recompute metrics against a labelled pool; they are
not a record of a real ranking. `label_source = 'imported_v1'` keeps them
separable from anything collected afterwards, and every imported search
records the SHA-256 of the file it was built from, so a later reader can tell
whether the labels still correspond to the file in the repo.

## Phase 2 — Ingestion

Separate from the app: load ClinicalTrials.gov records, compute embeddings
once, write them to `trials.embedding`. Idempotent — running it twice does not
change row counts. The app computes nothing at startup; it opens a connection
pool.

## Phase 3 — Retrieval

Lexical search moves into Postgres (`tsvector` + `ts_rank`, GIN). Measured in
three separate steps so each change is attributable:

1. BM25 → `ts_rank` under linear fusion, fields identical to today — the only
   step that touches the reproducibility of the published numbers, and the one
   that gets re-measured and declared in the README.
2. RRF as the new default, measured.
3. `eligibility_criteria` added to `search_tsv`, measured.

Only step 1 is required for continuity with the existing benchmark. If step 3
falls out of scope the service is still complete.

Note on step 1: RRF consumes ranks, not scores, so the `ts_rank`-vs-BM25 scale
difference barely reaches the fused output. Under linear fusion it does. That
is why the substitution is measured under linear fusion, where it is visible.

## Phase 4 — API

`schemas.py`, `routes.py`, structured 404/422 instead of 500, structured logs
carrying the search id. Endpoints: `POST /searches`, `GET /searches/{id}`,
`POST /searches/{id}/labels`, `GET /trials/{nct_id}`, `GET /health`.
Integration tests against a containerised Postgres, not mocks.

## Phase 5 — Evaluation, reconnected

The existing metrics pipeline, reading labels from `relevance_labels`. The
report states how many labels of each `label_source` it used; mixing
populations would invalidate both.

## Phase 6 — Deploy and CI

Multi-stage Dockerfile, compose with app plus Postgres, GitHub Actions against
a service container, README rewritten.

Streamlit stays outside the service. If it is kept, it becomes a client that
talks to the API over HTTP, so there is only one data access path to maintain.

---

## Running phase 1

```sh
cp .env.example .env
docker compose up -d db
pip install -e ".[dev]"
alembic upgrade head
```

Tests need a throwaway database; `docker compose` creates `trials_test`
alongside the main one:

```sh
TEST_DATABASE_URL=postgresql+psycopg://trials:trials@localhost:5432/trials_test \
  pytest tests/test_migration_roundtrip.py tests/test_schema_invariants.py
```

They run against a real server on purpose. Generated columns, GIN and HNSW
indexes, composite foreign keys and CHECK constraints are the thing under
test, and none of them exist outside Postgres.
