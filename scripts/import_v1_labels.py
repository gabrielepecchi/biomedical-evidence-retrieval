"""
Import the V1 relevance judgments into searches / search_results / relevance_labels.

The 46 queries in eval/queries.json were judged against a ranking produced by
the SQLite-era hybrid retriever at alpha=0.5. That ranking no longer exists
anywhere, so the labels have nothing to attach to under the new schema, which
requires a label to point at a search that showed the trial.

This script reconstructs the minimum that makes them usable again: one
synthetic search per query, marked origin='import', with the judged trials as
its results.

What is faithfully preserved:
  - the graded relevance (0/1/2) and the reviewer's note for every judgment
  - which query each judgment belongs to
  - the retrieval configuration the judgments were collected under

What is NOT preserved, and is deliberately left NULL rather than invented:
  - the true rank each trial was shown at. The JSON records judgments, not
    result lists, and only positively-judged trials were written down — the
    unjudged remainder of each top-10 is simply gone. The stored rank is the
    order the judgments appear in, which is a reading order, not a ranking.
  - the component and fused scores. Nothing recorded them.

Those absences are visible in the data: an imported result row has NULL
component ranks and a NULL fused_score, which the schema permits only for a
reconstructed pool. Every label carries label_source='imported_v1' so that
evaluation reports can keep this population apart from anything collected
live. Mixing the two would invalidate both.

Idempotent: re-running replaces the imported population and leaves labels
collected through the API untouched.

Usage:
    python -m scripts.import_v1_labels                 # after ingestion
    python -m scripts.import_v1_labels --dry-run
    python -m scripts.import_v1_labels --skip-missing  # partial corpus
"""

from __future__ import annotations

import argparse
import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from sqlalchemy import text
from sqlalchemy.engine import Connection

# The retrieval configuration the V1 judgments were collected under, per
# BENCHMARK_CARD.md. These are historical facts about a system that no longer
# runs, so they are literals here rather than settings.
V1_METHOD = "linear"
V1_ALPHA = 0.5
V1_EMBEDDING_MODEL = "sentence-transformers/all-MiniLM-L6-v2"
V1_TOP_N = 10
LABEL_SOURCE = "imported_v1"

DEFAULT_QUERIES_FILE = Path("eval") / "queries.json"


@dataclass
class ImportReport:
    searches: int = 0
    results: int = 0
    labels: int = 0
    replaced_searches: int = 0
    missing_nct_ids: list[str] = field(default_factory=list)
    skipped_judgments: int = 0

    def render(self) -> str:
        lines = [
            f"searches created   : {self.searches}",
            f"results created    : {self.results}",
            f"labels created     : {self.labels}",
        ]
        if self.replaced_searches:
            lines.append(f"previous import removed: {self.replaced_searches} search(es)")
        if self.missing_nct_ids:
            lines.append(
                f"skipped {self.skipped_judgments} judgment(s) for "
                f"{len(self.missing_nct_ids)} trial(s) absent from the corpus"
            )
        return "\n".join(lines)


def load_queries(path: Path) -> list[dict[str, Any]]:
    """Read the judgment file, keeping only queries that carry judgments."""
    data = json.loads(path.read_text(encoding="utf-8"))
    return [entry for entry in data if entry.get("judgments")]


def source_digest(path: Path) -> str:
    """SHA-256 of the judgment file, recorded on every imported search.

    The import depends on a file that can be edited, so the searches carry
    the digest of what they were built from. A later reader can tell whether
    the labels in the database still correspond to the file in the repo.
    """
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _known_trials(conn: Connection, nct_ids: Iterable[str]) -> set[str]:
    wanted = sorted(set(nct_ids))
    if not wanted:
        return set()
    rows = conn.execute(
        text("SELECT nct_id FROM trials WHERE nct_id = ANY(:ids)"), {"ids": wanted}
    ).scalars()
    return set(rows)


def clear_previous_import(conn: Connection) -> int:
    """Remove the previously imported population. Cascades to results and labels.

    Scoped to origin='import', so labels collected through the API — which
    hang off searches with a different origin — are never touched.
    """
    return conn.execute(
        text("DELETE FROM searches WHERE origin = 'import'")
    ).rowcount


def import_labels(
    conn: Connection,
    queries: list[dict[str, Any]],
    *,
    source_file: str,
    digest: str,
    skip_missing: bool = False,
) -> ImportReport:
    report = ImportReport()
    report.replaced_searches = clear_previous_import(conn)

    all_nct_ids = {j["nct_id"] for entry in queries for j in entry["judgments"]}
    known = _known_trials(conn, all_nct_ids)
    missing = sorted(all_nct_ids - known)

    if missing and not skip_missing:
        raise MissingTrialsError(missing)

    report.missing_nct_ids = missing

    for entry in queries:
        judgments = [j for j in entry["judgments"] if j["nct_id"] in known]
        report.skipped_judgments += len(entry["judgments"]) - len(judgments)
        if not judgments:
            continue

        params = {
            "alpha": V1_ALPHA,
            "query_id": entry.get("query_id"),
            "category": entry.get("category"),
            "reconstructed": True,
            "source_file": source_file,
            "source_sha256": digest,
        }

        search_id = conn.execute(
            text(
                """
                INSERT INTO searches (
                    query_text, method, params, embedding_model, top_n, origin
                ) VALUES (
                    :query_text, :method, CAST(:params AS jsonb),
                    :embedding_model, :top_n, 'import'
                )
                RETURNING id
                """
            ),
            {
                "query_text": entry["query"],
                "method": V1_METHOD,
                "params": json.dumps(params),
                "embedding_model": V1_EMBEDDING_MODEL,
                "top_n": V1_TOP_N,
            },
        ).scalar_one()
        report.searches += 1

        for rank, judgment in enumerate(judgments, start=1):
            # Component ranks, component scores and fused_score are all left
            # NULL: nothing in the source recorded them, and the schema uses
            # their joint absence to mark a row as reconstructed.
            conn.execute(
                text(
                    """
                    INSERT INTO search_results (search_id, nct_id, rank)
                    VALUES (:search_id, :nct_id, :rank)
                    """
                ),
                {"search_id": search_id, "nct_id": judgment["nct_id"], "rank": rank},
            )
            report.results += 1

            conn.execute(
                text(
                    """
                    INSERT INTO relevance_labels (
                        search_id, nct_id, relevance, note, label_source
                    ) VALUES (
                        :search_id, :nct_id, :relevance, :note, :label_source
                    )
                    """
                ),
                {
                    "search_id": search_id,
                    "nct_id": judgment["nct_id"],
                    "relevance": judgment["relevance"],
                    "note": judgment.get("note"),
                    "label_source": LABEL_SOURCE,
                },
            )
            report.labels += 1

    return report


class MissingTrialsError(RuntimeError):
    """Judged trials are absent from the corpus.

    Importing anyway would silently shrink the labelled pool, and recall
    denominators computed from it would be wrong in a way no later reader
    could detect. Run ingestion first, or pass --skip-missing knowingly.
    """

    def __init__(self, missing: list[str]) -> None:
        self.missing = missing
        preview = ", ".join(missing[:5])
        more = "" if len(missing) <= 5 else f" (+{len(missing) - 5} more)"
        super().__init__(
            f"{len(missing)} judged trial(s) are not in the trials table: "
            f"{preview}{more}. Run the ingestion first, or pass --skip-missing "
            f"to import a partial pool."
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--queries-file", type=Path, default=DEFAULT_QUERIES_FILE)
    parser.add_argument(
        "--skip-missing",
        action="store_true",
        help="import judgments for trials present in the corpus and report the rest",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="roll back instead of committing, and print what would have happened",
    )
    args = parser.parse_args()

    from sqlalchemy import create_engine

    from app.config import get_settings

    queries = load_queries(args.queries_file)
    digest = source_digest(args.queries_file)
    print(
        f"{args.queries_file}: {len(queries)} query/queries, "
        f"{sum(len(q['judgments']) for q in queries)} judgment(s), sha256 {digest[:12]}"
    )

    engine = create_engine(get_settings().sync_database_url, future=True)
    with engine.connect() as conn:
        transaction = conn.begin()
        try:
            report = import_labels(
                conn,
                queries,
                source_file=str(args.queries_file),
                digest=digest,
                skip_missing=args.skip_missing,
            )
        except MissingTrialsError as exc:
            transaction.rollback()
            print(f"\nAborted: {exc}")
            return 1

        if args.dry_run:
            transaction.rollback()
            print("\n-- dry run, rolled back --")
        else:
            transaction.commit()

        print(report.render())

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
