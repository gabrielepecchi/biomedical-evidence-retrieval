"""The historical judgment import: faithful where it can be, explicit where it cannot."""

import json
from pathlib import Path

import pytest
from sqlalchemy import text

from scripts.import_v1_labels import (
    LABEL_SOURCE,
    MissingTrialsError,
    import_labels,
    load_queries,
    source_digest,
)

pytestmark = pytest.mark.postgres

REPO_ROOT = Path(__file__).resolve().parents[1]
REAL_QUERIES_FILE = REPO_ROOT / "eval" / "queries.json"

SAMPLE = [
    {
        "query_id": "Q01",
        "category": "treatment",
        "query": "levodopa carbidopa motor fluctuations",
        "judgments": [
            {"nct_id": "NCT00000001", "relevance": 2, "note": "directly on topic"},
            {"nct_id": "NCT00000002", "relevance": 1, "note": "broader"},
        ],
    },
    {
        "query_id": "Q02",
        "category": "device",
        "query": "deep brain stimulation subthalamic nucleus",
        "judgments": [
            {"nct_id": "NCT00000002", "relevance": 2, "note": "device trial"},
        ],
    },
]


def seed_trials(conn, nct_ids) -> None:
    for nct_id in nct_ids:
        conn.execute(
            text(
                """
                INSERT INTO trials (nct_id, title, url)
                VALUES (:nct_id, :title, :url)
                """
            ),
            {
                "nct_id": nct_id,
                "title": f"Trial {nct_id}",
                "url": f"https://clinicaltrials.gov/study/{nct_id}",
            },
        )


def run_import(conn, queries=SAMPLE, **kwargs):
    return import_labels(
        conn,
        queries,
        source_file="eval/queries.json",
        digest="0" * 64,
        **kwargs,
    )


# ---------------------------------------------------------------------------
# Reading the source file
# ---------------------------------------------------------------------------


def test_the_real_judgment_file_is_readable_and_intact():
    """Guards the numbers the published benchmark was computed from."""
    queries = load_queries(REAL_QUERIES_FILE)
    judgments = [j for q in queries for j in q["judgments"]]

    assert len(queries) == 46
    assert len(judgments) == 430
    assert {j["relevance"] for j in judgments} == {1, 2}
    assert all(j.get("nct_id") for j in judgments)


def test_the_real_judgment_file_imports_end_to_end(conn):
    """46 queries, 430 judgments, no losses, against a stubbed corpus."""
    queries = load_queries(REAL_QUERIES_FILE)
    seed_trials(conn, {j["nct_id"] for q in queries for j in q["judgments"]})

    report = import_labels(
        conn,
        queries,
        source_file=str(REAL_QUERIES_FILE),
        digest=source_digest(REAL_QUERIES_FILE),
    )

    assert (report.searches, report.results, report.labels) == (46, 430, 430)
    assert report.missing_nct_ids == []

    grades = dict(
        conn.execute(
            text(
                """
                SELECT relevance, count(*) FROM relevance_labels
                WHERE label_source = 'imported_v1'
                GROUP BY relevance ORDER BY relevance
                """
            )
        ).all()
    )
    assert grades == {1: 154, 2: 276}


def test_digest_changes_when_the_source_changes(tmp_path):
    path = tmp_path / "queries.json"
    path.write_text(json.dumps(SAMPLE), encoding="utf-8")
    before = source_digest(path)

    path.write_text(json.dumps(SAMPLE[:1]), encoding="utf-8")

    assert source_digest(path) != before


# ---------------------------------------------------------------------------
# Importing
# ---------------------------------------------------------------------------


def test_import_creates_one_search_per_query(conn):
    seed_trials(conn, ["NCT00000001", "NCT00000002"])
    report = run_import(conn)

    assert (report.searches, report.results, report.labels) == (2, 3, 3)

    rows = conn.execute(
        text("SELECT method, origin, embedding_model, params FROM searches ORDER BY id")
    ).all()
    assert [r.origin for r in rows] == ["import", "import"]
    assert [r.method for r in rows] == ["linear", "linear"]
    assert rows[0].params["alpha"] == 0.5
    assert rows[0].params["query_id"] == "Q01"
    assert rows[0].params["reconstructed"] is True
    assert rows[0].params["source_sha256"] == "0" * 64


def test_grades_and_notes_survive_the_import(conn):
    seed_trials(conn, ["NCT00000001", "NCT00000002"])
    run_import(conn)

    labels = conn.execute(
        text(
            """
            SELECT l.relevance, l.note, l.label_source, s.params->>'query_id' AS query_id
            FROM relevance_labels l
            JOIN searches s ON s.id = l.search_id
            ORDER BY query_id, l.relevance DESC
            """
        )
    ).all()

    assert [(l.query_id, l.relevance) for l in labels] == [
        ("Q01", 2),
        ("Q01", 1),
        ("Q02", 2),
    ]
    assert {l.label_source for l in labels} == {LABEL_SOURCE}
    assert labels[0].note == "directly on topic"


def test_the_same_trial_can_be_judged_under_two_queries(conn):
    """Labels key on (search, trial), so this is not a conflict."""
    seed_trials(conn, ["NCT00000001", "NCT00000002"])
    run_import(conn)

    count = conn.execute(
        text("SELECT count(*) FROM relevance_labels WHERE nct_id = 'NCT00000002'")
    ).scalar_one()

    assert count == 2


def test_imported_results_record_no_scores_they_did_not_have(conn):
    """The reconstruction is visible in the data rather than papered over."""
    seed_trials(conn, ["NCT00000001", "NCT00000002"])
    run_import(conn)

    rows = conn.execute(
        text(
            """
            SELECT rank, lexical_rank, semantic_rank,
                   lexical_score, semantic_score, fused_score
            FROM search_results
            """
        )
    ).all()

    assert all(r.rank >= 1 for r in rows)
    assert all(
        (r.lexical_rank, r.semantic_rank, r.lexical_score, r.semantic_score, r.fused_score)
        == (None, None, None, None, None)
        for r in rows
    )


# ---------------------------------------------------------------------------
# Re-runnability
# ---------------------------------------------------------------------------


def test_running_twice_leaves_the_same_rows(conn):
    seed_trials(conn, ["NCT00000001", "NCT00000002"])
    run_import(conn)

    def counts():
        return tuple(
            conn.execute(text(f"SELECT count(*) FROM {table}")).scalar_one()
            for table in ("searches", "search_results", "relevance_labels")
        )

    first = counts()
    second_report = run_import(conn)

    assert counts() == first
    assert second_report.replaced_searches == 2


def test_reimport_does_not_disturb_labels_collected_live(conn):
    """The imported population is replaceable; collected labels are not."""
    seed_trials(conn, ["NCT00000001", "NCT00000002"])
    live_search = conn.execute(
        text(
            """
            INSERT INTO searches (query_text, method, embedding_model, top_n, origin)
            VALUES ('a real search', 'rrf', 'minilm', 10, 'user')
            RETURNING id
            """
        )
    ).scalar_one()
    conn.execute(
        text(
            """
            INSERT INTO search_results (search_id, nct_id, rank, lexical_rank,
                                        lexical_score, fused_score)
            VALUES (:s, 'NCT00000001', 1, 1, 0.9, 0.8)
            """
        ),
        {"s": live_search},
    )
    conn.execute(
        text(
            """
            INSERT INTO relevance_labels (search_id, nct_id, relevance, label_source)
            VALUES (:s, 'NCT00000001', 0, 'collected')
            """
        ),
        {"s": live_search},
    )

    run_import(conn)
    run_import(conn)

    survivors = conn.execute(
        text("SELECT search_id, relevance FROM relevance_labels WHERE label_source = 'collected'")
    ).all()

    assert [(row.search_id, row.relevance) for row in survivors] == [(live_search, 0)]


# ---------------------------------------------------------------------------
# Missing corpus
# ---------------------------------------------------------------------------


def test_import_refuses_a_partial_corpus_by_default(conn):
    """Silently shrinking the pool would corrupt every recall figure."""
    seed_trials(conn, ["NCT00000001"])

    with pytest.raises(MissingTrialsError) as excinfo:
        run_import(conn)

    assert excinfo.value.missing == ["NCT00000002"]


def test_skip_missing_imports_what_it_can_and_reports_the_rest(conn):
    seed_trials(conn, ["NCT00000001"])
    report = run_import(conn, skip_missing=True)

    assert report.missing_nct_ids == ["NCT00000002"]
    assert report.skipped_judgments == 2
    assert (report.searches, report.results, report.labels) == (1, 1, 1)

    # Q02's only judged trial is absent, so no empty search is left behind.
    query_ids = conn.execute(
        text("SELECT params->>'query_id' FROM searches ORDER BY id")
    ).scalars().all()
    assert query_ids == ["Q01"]
