"""Initial schema: trials, searches, search_results, relevance_labels.

Revision ID: 0001
Revises:
Create Date: 2026-08-17

Design notes are in PLAN.md; the decisions that are hard to reverse are
repeated here because a migration should be readable on its own.

D1  conditions and interventions are denormalised (text[] / jsonb) rather
    than child tables. This removes the N+1 read pattern the SQLite layer
    had. If a controlled vocabulary is ever needed (MeSH, synonym
    normalisation), the way in is a lookup table alongside these columns —
    NOT re-normalising trials. Facet counts remain available through
    unnest(conditions) + GROUP BY against the GIN index.

D2  trial_search_text() is the single definition of "the text this system
    retrieves over". The generated tsvector is built from it, and the
    embedding ingestion (phase 2) calls the same function. There is
    deliberately no stored search_text column: two definitions of the same
    concatenation in DDL is a future divergence.

D3  The tsvector is unweighted. Today's BM25 baseline scores a flat
    concatenation, so introducing setweight() here would change two
    variables at once when BM25 is replaced by ts_rank. Field weighting is
    a later, separately measured experiment.

D4  eligibility_criteria is stored but NOT indexed into search_tsv. It is
    not part of today's BM25 input either; adding it is a third, isolated
    measurement step.

D5  embedding is vector(384), matching all-MiniLM-L6-v2. A different model
    means a migration plus a full re-ingestion, by design: a second
    dimension would mean two query paths and two populations of searches to
    keep apart during evaluation.

D6  vector(384) is hardcoded on purpose. A migration is a historical record
    and must not read from application settings — otherwise replaying old
    migrations reconstructs a schema that never existed. A test asserts
    that settings.embedding_dim still agrees with the live column.

D7  relevance_labels carries a composite foreign key to search_results, so
    a trial can only be labelled for a search that actually showed it. This
    is the reason search_results exists as its own table, and making it
    structural rather than conventional is the point.
"""

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")

    # -- The one definition of the retrievable text (D2) ---------------------
    #
    # Declared IMMUTABLE so it can back a generated column. It is genuinely
    # pure: same inputs, same output, no catalog or locale lookups beyond
    # what to_tsvector('english', ...) already does at the call site.
    #
    # The field order matches the SQLite-era search_text exactly
    # (title, brief_summary, conditions, intervention names) so that
    # replacing BM25 with ts_rank changes the scoring function and nothing
    # else.
    op.execute(
        """
        CREATE FUNCTION trial_search_text(
            title         text,
            brief_summary text,
            conditions    text[],
            interventions jsonb
        ) RETURNS text
        LANGUAGE sql
        IMMUTABLE
        PARALLEL SAFE
        AS $$
            SELECT concat_ws(
                ' ',
                nullif(title, ''),
                nullif(brief_summary, ''),
                nullif(array_to_string(conditions, ' '), ''),
                nullif(
                    (
                        SELECT string_agg(item->>'intervention_name', ' ')
                        FROM jsonb_array_elements(interventions) AS item
                        WHERE item->>'intervention_name' IS NOT NULL
                    ),
                    ''
                )
            )
        $$
        """
    )

    # -- trials -------------------------------------------------------------
    #
    # nct_id is the primary key: it is a stable natural key, and it is what
    # every evaluation artefact and every API path already uses. A surrogate
    # id would add a lookup to each of those with nothing in return.
    #
    # phases is text[], not text. The SQLite ingestion joined the API's
    # phase array with ", ", which silently broke exact-match filtering for
    # every multi-phase trial (a ["PHASE2","PHASE3"] study never matched a
    # PHASE2 filter).
    op.execute(
        """
        CREATE TABLE trials (
            nct_id               text PRIMARY KEY,
            title                text NOT NULL,
            url                  text NOT NULL,
            brief_summary        text,
            overall_status       text,
            phases               text[] NOT NULL DEFAULT '{}',
            study_type           text,
            sponsor_name         text,
            start_date           date,
            eligibility_criteria text,
            minimum_age          text,
            maximum_age          text,
            sex                  text,
            conditions           text[] NOT NULL DEFAULT '{}',
            interventions        jsonb  NOT NULL DEFAULT '[]'::jsonb,
            search_tsv           tsvector GENERATED ALWAYS AS (
                to_tsvector(
                    'english',
                    trial_search_text(title, brief_summary, conditions, interventions)
                )
            ) STORED,
            embedding            vector(384),
            ingested_at          timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT trials_interventions_is_array
                CHECK (jsonb_typeof(interventions) = 'array')
        )
        """
    )

    op.execute("CREATE INDEX trials_search_tsv_idx ON trials USING gin (search_tsv)")
    op.execute("CREATE INDEX trials_conditions_idx ON trials USING gin (conditions)")
    op.execute("CREATE INDEX trials_phases_idx ON trials USING gin (phases)")
    op.execute(
        """
        CREATE INDEX trials_embedding_idx ON trials
        USING hnsw (embedding vector_cosine_ops)
        """
    )

    # -- searches -----------------------------------------------------------
    #
    # method + params rather than a bare alpha column: linear fusion is
    # parameterised by alpha and RRF by k, so a single numeric column cannot
    # describe both. Evaluation reports group by (method, params).
    #
    # origin keeps benchmark traffic separable from real traffic. Without
    # it, one evaluation sweep (46 queries x N methods) drowns the table and
    # phase 5 cannot say which population a number came from.
    #
    # embedding_model is NULL exactly when no embedding was used. Recording
    # a model for a purely lexical search would be a lie that later reads
    # cannot detect.
    op.execute(
        """
        CREATE TABLE searches (
            id              bigserial PRIMARY KEY,
            query_text      text NOT NULL,
            filters         jsonb NOT NULL DEFAULT '{}'::jsonb,
            method          text NOT NULL,
            params          jsonb NOT NULL DEFAULT '{}'::jsonb,
            embedding_model text,
            top_n           integer NOT NULL,
            origin          text NOT NULL,
            lexical_ms      integer,
            semantic_ms     integer,
            total_ms        integer,
            created_at      timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT searches_method_known
                CHECK (method IN ('lexical', 'semantic', 'linear', 'rrf')),
            CONSTRAINT searches_origin_known
                CHECK (origin IN ('user', 'eval', 'import', 'patient_case')),
            CONSTRAINT searches_top_n_positive
                CHECK (top_n >= 1),
            CONSTRAINT searches_embedding_model_matches_method
                CHECK (
                    (method =  'lexical' AND embedding_model IS NULL)
                 OR (method <> 'lexical' AND embedding_model IS NOT NULL)
                ),
            CONSTRAINT searches_params_is_object
                CHECK (jsonb_typeof(params) = 'object'),
            CONSTRAINT searches_filters_is_object
                CHECK (jsonb_typeof(filters) = 'object')
        )
        """
    )

    op.execute("CREATE INDEX searches_created_at_idx ON searches (created_at DESC)")
    op.execute("CREATE INDEX searches_origin_method_idx ON searches (origin, method)")

    # -- search_results -----------------------------------------------------
    #
    # The component ranks are stored, not just the component scores: RRF is
    # computed from ranks, and a NULL component rank is precisely the "this
    # retriever returned nothing for this trial" case that fusion has to
    # handle. Debugging fusion without them is guesswork.
    #
    # PRIMARY KEY (search_id, nct_id) stops the same trial appearing twice
    # in one result list, and gives relevance_labels something to point at.
    #
    # A component is recorded as a (rank, score) pair or not at all — a half
    # recorded component is always a writer bug. Both components absent is
    # legal and means exactly one thing: a reconstructed pool, where the
    # order shown is known but the scores behind it are not (see phase 1b in
    # PLAN.md). Such a row must not claim a fused_score either, which is
    # what the last constraint enforces. Anything produced by an actual
    # search has both.
    op.execute(
        """
        CREATE TABLE search_results (
            search_id      bigint NOT NULL
                REFERENCES searches (id) ON DELETE CASCADE,
            nct_id         text NOT NULL
                REFERENCES trials (nct_id) ON DELETE CASCADE,
            rank           integer NOT NULL,
            lexical_rank   integer,
            semantic_rank  integer,
            lexical_score  real,
            semantic_score real,
            fused_score    real,
            PRIMARY KEY (search_id, nct_id),
            CONSTRAINT search_results_rank_positive
                CHECK (rank >= 1),
            CONSTRAINT search_results_lexical_rank_positive
                CHECK (lexical_rank IS NULL OR lexical_rank >= 1),
            CONSTRAINT search_results_semantic_rank_positive
                CHECK (semantic_rank IS NULL OR semantic_rank >= 1),
            CONSTRAINT search_results_lexical_recorded_in_full
                CHECK ((lexical_rank IS NULL) = (lexical_score IS NULL)),
            CONSTRAINT search_results_semantic_recorded_in_full
                CHECK ((semantic_rank IS NULL) = (semantic_score IS NULL)),
            CONSTRAINT search_results_scored_unless_reconstructed
                CHECK (
                    fused_score IS NOT NULL
                 OR (lexical_rank IS NULL AND semantic_rank IS NULL)
                ),
            CONSTRAINT search_results_unique_rank
                UNIQUE (search_id, rank) DEFERRABLE INITIALLY IMMEDIATE
        )
        """
    )

    op.execute("CREATE INDEX search_results_nct_id_idx ON search_results (nct_id)")

    # -- relevance_labels ---------------------------------------------------
    #
    # relevance is graded 0/1/2, not boolean: nDCG@10 is a headline metric
    # and it exists only because 2 outranks 1. A boolean column would make
    # every published nDCG number unreproducible.
    #
    # Grade 0 is a first-class value. The imported label set has none — it
    # was candidate-based and only ever recorded positives — and capturing
    # explicit negatives is most of the value of collecting labels live.
    #
    # label_source is enumerated in a CHECK so that adding a population is a
    # visible migration: phase 5 has to report collected and synthetic
    # labels separately, and mixing them would invalidate both.
    op.execute(
        """
        CREATE TABLE relevance_labels (
            search_id    bigint NOT NULL,
            nct_id       text NOT NULL,
            relevance    smallint NOT NULL,
            note         text,
            label_source text NOT NULL,
            created_at   timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (search_id, nct_id),
            CONSTRAINT relevance_labels_grade_known
                CHECK (relevance IN (0, 1, 2)),
            CONSTRAINT relevance_labels_source_known
                CHECK (label_source IN ('imported_v1', 'collected', 'synthetic')),
            CONSTRAINT relevance_labels_shown_first
                FOREIGN KEY (search_id, nct_id)
                REFERENCES search_results (search_id, nct_id)
                ON DELETE CASCADE
        )
        """
    )

    op.execute(
        "CREATE INDEX relevance_labels_source_idx ON relevance_labels (label_source)"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS relevance_labels")
    op.execute("DROP TABLE IF EXISTS search_results")
    op.execute("DROP TABLE IF EXISTS searches")
    op.execute("DROP TABLE IF EXISTS trials")
    op.execute(
        "DROP FUNCTION IF EXISTS trial_search_text(text, text, text[], jsonb)"
    )
    # Dropped because this migration created it. If the database is ever
    # shared with something else that needs pgvector, remove this line.
    op.execute("DROP EXTENSION IF EXISTS vector")
