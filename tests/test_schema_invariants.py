"""The constraints that carry design decisions, exercised against Postgres.

Each test here corresponds to a decision in PLAN.md. If one of these fails,
a decision has been silently reversed.
"""

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

pytestmark = pytest.mark.postgres


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def insert_trial(conn, nct_id="NCT00000001", **overrides) -> str:
    row = {
        "nct_id": nct_id,
        "title": "A Study of Levodopa",
        "url": f"https://clinicaltrials.gov/study/{nct_id}",
        "brief_summary": "Investigating wearing off in advanced disease.",
        "eligibility_criteria": "Inclusion: ambulatory adults with dyskinesia.",
        "conditions": ["Parkinson Disease"],
        "interventions": '[{"intervention_type": "DRUG", "intervention_name": "Entacapone"}]',
        "phases": ["PHASE2", "PHASE3"],
    }
    row.update(overrides)
    conn.execute(
        text(
            """
            INSERT INTO trials (
                nct_id, title, url, brief_summary, eligibility_criteria,
                conditions, interventions, phases
            ) VALUES (
                :nct_id, :title, :url, :brief_summary, :eligibility_criteria,
                :conditions, CAST(:interventions AS jsonb), :phases
            )
            """
        ),
        row,
    )
    return row["nct_id"]


def insert_search(conn, method="rrf", origin="eval", embedding_model="minilm", **kw) -> int:
    params = {
        "query_text": "levodopa wearing off",
        "method": method,
        "origin": origin,
        "embedding_model": embedding_model,
        "top_n": 10,
        **kw,
    }
    return conn.execute(
        text(
            """
            INSERT INTO searches (query_text, method, origin, embedding_model, top_n)
            VALUES (:query_text, :method, :origin, :embedding_model, :top_n)
            RETURNING id
            """
        ),
        params,
    ).scalar_one()


def insert_result(conn, search_id, nct_id, rank=1, **kw) -> None:
    row = {
        "search_id": search_id,
        "nct_id": nct_id,
        "rank": rank,
        "lexical_rank": kw.get("lexical_rank", 1),
        "semantic_rank": kw.get("semantic_rank", 2),
        "lexical_score": kw.get("lexical_score", 0.9),
        "semantic_score": kw.get("semantic_score", 0.7),
        "fused_score": kw.get("fused_score", 0.8),
    }
    conn.execute(
        text(
            """
            INSERT INTO search_results (
                search_id, nct_id, rank, lexical_rank, semantic_rank,
                lexical_score, semantic_score, fused_score
            ) VALUES (
                :search_id, :nct_id, :rank, :lexical_rank, :semantic_rank,
                :lexical_score, :semantic_score, :fused_score
            )
            """
        ),
        row,
    )


# ---------------------------------------------------------------------------
# D2 / D3 / D4 — what the system retrieves over
# ---------------------------------------------------------------------------


def test_search_tsv_covers_the_four_baseline_fields(conn):
    """title, brief_summary, conditions and intervention names all index."""
    insert_trial(conn)
    tsv = conn.execute(text("SELECT search_tsv::text FROM trials")).scalar_one()

    assert "levodopa" in tsv  # title
    assert "wear" in tsv  # brief_summary, stemmed
    assert "parkinson" in tsv  # conditions
    assert "entacapon" in tsv  # intervention name, stemmed


def test_search_tsv_excludes_eligibility_criteria(conn):
    """D4: eligibility_criteria is stored but deliberately not indexed."""
    insert_trial(conn)
    tsv = conn.execute(text("SELECT search_tsv::text FROM trials")).scalar_one()

    assert "dyskinesia" not in tsv
    assert "ambulatori" not in tsv


def test_search_tsv_is_unweighted(conn):
    """D3: no setweight, so ts_rank vs BM25 is the only variable that moves."""
    insert_trial(conn)
    # Weighted positions render as 'word':1A; unweighted ones are bare digits.
    weighted = conn.execute(
        text(r"SELECT search_tsv::text ~ ':\d+[A-D]' FROM trials")
    ).scalar_one()

    assert weighted is False


def test_search_tsv_tracks_updates(conn):
    """A generated column cannot drift from its source row."""
    insert_trial(conn)
    conn.execute(text("UPDATE trials SET conditions = ARRAY['Dystonia']"))
    tsv = conn.execute(text("SELECT search_tsv::text FROM trials")).scalar_one()

    assert "dystonia" in tsv
    assert "parkinson" not in tsv


def test_embedding_ingestion_reads_the_same_text_as_the_index(conn):
    """D2: one definition. The function the tsvector uses is callable directly,
    so phase 2 embeds exactly the string that phase 3 searches."""
    insert_trial(conn)
    row = conn.execute(
        text(
            """
            SELECT trial_search_text(title, brief_summary, conditions, interventions)
                     AS embed_input,
                   to_tsvector('english', trial_search_text(
                       title, brief_summary, conditions, interventions)) = search_tsv
                     AS agrees
            FROM trials
            """
        )
    ).one()

    assert row.agrees is True
    assert row.embed_input.startswith("A Study of Levodopa")
    assert "Entacapone" in row.embed_input
    assert "dyskinesia" not in row.embed_input


# ---------------------------------------------------------------------------
# The multi-phase filtering bug the SQLite schema had
# ---------------------------------------------------------------------------


def test_multi_phase_trial_matches_a_single_phase_filter(conn):
    """The old schema stored 'PHASE2, PHASE3' as text, so this returned nothing."""
    insert_trial(conn, phases=["PHASE2", "PHASE3"])
    found = conn.execute(
        text("SELECT count(*) FROM trials WHERE phases @> ARRAY['PHASE2']")
    ).scalar_one()

    assert found == 1


# ---------------------------------------------------------------------------
# searches
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "column,value",
    [("method", "bm25"), ("origin", "smoke-test")],
)
def test_unknown_method_or_origin_is_rejected(conn, column, value):
    with pytest.raises(IntegrityError):
        insert_search(conn, **{column: value})


def test_lexical_search_must_not_claim_an_embedding_model(conn):
    with pytest.raises(IntegrityError):
        insert_search(conn, method="lexical", embedding_model="minilm")


def test_semantic_search_must_record_an_embedding_model(conn):
    with pytest.raises(IntegrityError):
        insert_search(conn, method="rrf", embedding_model=None)


def test_lexical_search_without_an_embedding_model_is_accepted(conn):
    assert insert_search(conn, method="lexical", embedding_model=None) > 0


# ---------------------------------------------------------------------------
# search_results
# ---------------------------------------------------------------------------


def test_one_trial_cannot_occupy_two_ranks(conn):
    nct_id = insert_trial(conn)
    search_id = insert_search(conn)
    insert_result(conn, search_id, nct_id, rank=1)

    with pytest.raises(IntegrityError):
        insert_result(conn, search_id, nct_id, rank=2)


def test_one_rank_cannot_hold_two_trials(conn):
    first = insert_trial(conn, "NCT00000001")
    second = insert_trial(conn, "NCT00000002")
    search_id = insert_search(conn)
    insert_result(conn, search_id, first, rank=1)

    with pytest.raises(IntegrityError):
        insert_result(conn, search_id, second, rank=1)


def test_a_result_from_only_one_retriever_is_accepted(conn):
    """The missing-component case that fusion has to handle."""
    nct_id = insert_trial(conn)
    search_id = insert_search(conn)
    insert_result(
        conn, search_id, nct_id, semantic_rank=None, semantic_score=None
    )

    stored = conn.execute(
        text("SELECT semantic_rank, lexical_rank FROM search_results")
    ).one()
    assert stored.semantic_rank is None
    assert stored.lexical_rank == 1


@pytest.mark.parametrize(
    "kwargs",
    [
        {"semantic_rank": 3, "semantic_score": None},
        {"semantic_rank": None, "semantic_score": 0.4},
        {"lexical_rank": 2, "lexical_score": None},
        {"lexical_rank": None, "lexical_score": 0.4},
    ],
)
def test_a_component_is_recorded_in_full_or_not_at_all(conn, kwargs):
    """Half a component is always a writer bug."""
    nct_id = insert_trial(conn)
    search_id = insert_search(conn)

    with pytest.raises(IntegrityError):
        insert_result(conn, search_id, nct_id, **kwargs)


def test_a_real_search_result_must_carry_a_fused_score(conn):
    nct_id = insert_trial(conn)
    search_id = insert_search(conn)

    with pytest.raises(IntegrityError):
        insert_result(conn, search_id, nct_id, fused_score=None)


def test_a_reconstructed_result_may_record_rank_alone(conn):
    """Phase 1b: the imported pool knows the order shown, not the scores.

    Fabricating component ranks to satisfy a constraint would put invented
    numbers next to real ones with nothing to tell them apart.
    """
    nct_id = insert_trial(conn)
    search_id = insert_search(conn, origin="import", method="linear")
    insert_result(
        conn,
        search_id,
        nct_id,
        rank=4,
        lexical_rank=None,
        lexical_score=None,
        semantic_rank=None,
        semantic_score=None,
        fused_score=None,
    )

    stored = conn.execute(text("SELECT rank, fused_score FROM search_results")).one()
    assert stored.rank == 4
    assert stored.fused_score is None


# ---------------------------------------------------------------------------
# relevance_labels — D7
# ---------------------------------------------------------------------------


def test_cannot_label_a_trial_that_was_never_shown(conn):
    """The invariant that justifies search_results existing as a table."""
    nct_id = insert_trial(conn)
    search_id = insert_search(conn)  # no search_results row

    with pytest.raises(IntegrityError):
        conn.execute(
            text(
                """
                INSERT INTO relevance_labels (search_id, nct_id, relevance, label_source)
                VALUES (:search_id, :nct_id, 2, 'collected')
                """
            ),
            {"search_id": search_id, "nct_id": nct_id},
        )


def test_labelling_a_shown_trial_is_accepted(conn):
    nct_id = insert_trial(conn)
    search_id = insert_search(conn)
    insert_result(conn, search_id, nct_id)

    conn.execute(
        text(
            """
            INSERT INTO relevance_labels (search_id, nct_id, relevance, note, label_source)
            VALUES (:search_id, :nct_id, 1, 'partially on topic', 'collected')
            """
        ),
        {"search_id": search_id, "nct_id": nct_id},
    )

    assert conn.execute(text("SELECT count(*) FROM relevance_labels")).scalar_one() == 1


@pytest.mark.parametrize("grade", [-1, 3, 5])
def test_relevance_is_graded_zero_one_two(conn, grade):
    """A boolean column would have made nDCG@10 unreproducible."""
    nct_id = insert_trial(conn)
    search_id = insert_search(conn)
    insert_result(conn, search_id, nct_id)

    with pytest.raises(IntegrityError):
        conn.execute(
            text(
                """
                INSERT INTO relevance_labels (search_id, nct_id, relevance, label_source)
                VALUES (:search_id, :nct_id, :grade, 'collected')
                """
            ),
            {"search_id": search_id, "nct_id": nct_id, "grade": grade},
        )


def test_grade_zero_is_a_legitimate_label(conn):
    """Explicit negatives are the point of collecting labels live."""
    nct_id = insert_trial(conn)
    search_id = insert_search(conn)
    insert_result(conn, search_id, nct_id)

    conn.execute(
        text(
            """
            INSERT INTO relevance_labels (search_id, nct_id, relevance, label_source)
            VALUES (:search_id, :nct_id, 0, 'collected')
            """
        ),
        {"search_id": search_id, "nct_id": nct_id},
    )

    assert conn.execute(text("SELECT relevance FROM relevance_labels")).scalar_one() == 0


def test_label_population_must_be_declared(conn):
    """Phase 5 has to report collected and synthetic labels separately."""
    nct_id = insert_trial(conn)
    search_id = insert_search(conn)
    insert_result(conn, search_id, nct_id)

    with pytest.raises(IntegrityError):
        conn.execute(
            text(
                """
                INSERT INTO relevance_labels (search_id, nct_id, relevance, label_source)
                VALUES (:search_id, :nct_id, 2, 'whatever')
                """
            ),
            {"search_id": search_id, "nct_id": nct_id},
        )


def test_deleting_a_search_removes_its_results_and_labels(conn):
    nct_id = insert_trial(conn)
    search_id = insert_search(conn)
    insert_result(conn, search_id, nct_id)
    conn.execute(
        text(
            """
            INSERT INTO relevance_labels (search_id, nct_id, relevance, label_source)
            VALUES (:search_id, :nct_id, 2, 'collected')
            """
        ),
        {"search_id": search_id, "nct_id": nct_id},
    )

    conn.execute(text("DELETE FROM searches WHERE id = :id"), {"id": search_id})

    assert conn.execute(text("SELECT count(*) FROM search_results")).scalar_one() == 0
    assert conn.execute(text("SELECT count(*) FROM relevance_labels")).scalar_one() == 0


# ---------------------------------------------------------------------------
# D5 / D6 — the embedding column
# ---------------------------------------------------------------------------


def test_embedding_column_is_384_dimensional(conn):
    declared = conn.execute(
        text(
            """
            SELECT format_type(atttypid, atttypmod)
            FROM pg_attribute
            WHERE attrelid = 'trials'::regclass AND attname = 'embedding'
            """
        )
    ).scalar_one()

    assert declared == "vector(384)"


def test_settings_embedding_dim_matches_the_column(conn):
    """D6: the migration hardcodes 384; this is what keeps settings honest."""
    pytest.importorskip("pydantic_settings")
    from app.config import Settings

    declared = conn.execute(
        text(
            """
            SELECT format_type(atttypid, atttypmod)
            FROM pg_attribute
            WHERE attrelid = 'trials'::regclass AND attname = 'embedding'
            """
        )
    ).scalar_one()

    assert declared == f"vector({Settings.model_fields['embedding_dim'].default})"
