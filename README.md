# Biomedical Evidence Retrieval Benchmark

[![CI](https://github.com/gabrielepecchi/biomedical-evidence-retrieval/actions/workflows/ci.yml/badge.svg)](https://github.com/gabrielepecchi/biomedical-evidence-retrieval/actions/workflows/ci.yml)

---

## Overview

This project builds and evaluates a hybrid retrieval system over clinical trial records, with the primary goal of understanding how different retrieval methods perform against a carefully designed benchmark. It indexes Parkinson's disease trials from [ClinicalTrials.gov](https://clinicaltrials.gov) into a local SQLite database and ranks results using a tunable hybrid formula:

```
hybrid_score = alpha × bm25_score + (1 − alpha) × semantic_score
```

The retrieval backend is exposed via FastAPI; a Streamlit frontend provides an interactive interface. The core work is in the benchmark design, evaluation methodology, qualitative error analysis, and the controlled interpretation of results.

---

## What This Project Demonstrates

- **Benchmark design** — a 46-query graded relevance benchmark with explicit methodology, candidate-pool documentation, and honest disclosure of its limitations
- **AI evaluation practice** — systematic comparison across retrieval methods (BM25, semantic, hybrid) using five metrics: Precision@5, Hit@5, Recall@10, MRR, and nDCG@10
- **Structured reasoning** — a controlled experimental framework that isolates variables (alpha weighting, model choice, reranker) and reports results for each
- **Qualitative error analysis** — 15 documented failure cases across seven named failure modes, with explicit reasoning about why each method failed and how hybrid scoring corrects it
- **Disciplined limitation handling** — the benchmark caveat is stated prominently and not buried; the candidate-pool bias problem is named, quantified where possible, and flagged for future mitigation
- **Careful written analysis** — findings are interpreted with appropriate caveats; high scores are not overclaimed, and negative experiment results (BioLORD, CrossEncoder) are reported fully rather than omitted
- **End-to-end ML pipeline** — data ingestion, index construction, retrieval, evaluation, and UI in a single reproducible project

---

## Problem

Searching clinical trial records is difficult because queries use varying vocabulary — medical synonyms, paraphrases, abbreviated terms — while trial records use precise clinical language. Neither keyword search nor semantic search alone handles the full range of query types. This project evaluates whether a hybrid approach improves over each individual method and documents where each one fails.

---

## Benchmark Design

- **46 graded queries** covering the range of clinical trial search patterns relevant to Parkinson's disease research
- **Three relevance grades** (0/1/2) assigned manually per query-document pair
- **Candidate-based labeling**: relevance labels were assigned by reviewing the top-10 results per query using the hybrid retriever. This is a known methodological limitation — the judge and retriever share a candidate pool — and is disclosed explicitly throughout the project documentation
- **Five metrics reported**: Precision@5, Hit@5, Recall@10, MRR, nDCG@10 — chosen to capture both precision-oriented and recall-oriented retrieval quality at different cutoffs
- **Separate controlled experiments** for biomedical embeddings (BioLORD) and CrossEncoder reranking, each run against the same benchmark and reported honestly

---

## Method / Workflow

```
ClinicalTrials.gov API
        │
   scripts/download.py       ← raw JSON pages
   scripts/ingest.py          ← SQLite (db/trials.db)
   scripts/build_bm25_index.py
   scripts/build_embeddings.py
        │
   app/retrieval/
   ├── bm25_retriever.py
   ├── semantic_retriever.py
   └── hybrid_scorer.py
        │
   app/api/  (FastAPI)  ←→  ui/streamlit_app.py
        │
   eval/
   ├── evaluate.py            ← Precision@5, Hit@5, Recall@10, MRR, nDCG@10
   ├── compare_retrievers.py  ← BioLORD comparison
   ├── compare_reranker.py    ← CrossEncoder experiment
   ├── trial_matching_lite.py ← synthetic patient cases
   └── error_analysis.json    ← qualitative failure modes
```

---

## Evaluation Approach

Retrieval quality is measured across three configurations — BM25-only (α=1.0), semantic-only (α=0.0), and hybrid (α=0.5) — using the same 46-query graded benchmark. Each configuration is evaluated with the same five metrics. Controlled experiments for alternative embedding models and a reranker are kept as standalone scripts, not integrated into the main pipeline, to preserve clean separation.

Error analysis is conducted qualitatively: 15 failure cases are documented in `eval/error_analysis.json`, each tagged with a failure mode, the method that failed, and the mechanism of failure. A summary table can be printed via `python -m eval.summarize_error_analysis`.

---

## Findings

### Benchmark Results (V3.1 — 46-query graded benchmark)

| Method | Precision@5 | Hit@5 | Recall@10 | MRR | nDCG@10 |
|---|---:|---:|---:|---:|---:|
| BM25-only (α=1.0) | 0.8391 | 0.9783 | 0.7709 | 0.9303 | 0.7556 |
| Semantic-only (α=0.0) | 0.6652 | 1.0000 | 0.5656 | 0.8931 | 0.6268 |
| **Hybrid (α=0.5)** | **0.9913** | **1.0000** | **0.9976** | **1.0000** | **0.9453** |

> **Benchmark caveat:** Relevance labels were assigned by reviewing the top-10 results per query using the same retriever. Scores are high partly because the judge and the retriever share the same candidate pool. These results should not be interpreted as a definitive clinical benchmark.

### Interpretation

Hybrid α=0.5 outperformed both single-method baselines across all five metrics. The pattern is interpretable: BM25 provides strong precision on exact clinical terminology — drug names, anatomical targets, phase vocabulary — while semantic retrieval adds recall for synonym-heavy or paraphrase-based queries. Neither method alone is sufficient. The error analysis documents 15 cases where one method fails and identifies the failure mode; in most cases, hybrid scoring corrects the failure by combining exact token matching with semantic context.

### Negative Results

**BioLORD biomedical embeddings** did not improve retrieval on this benchmark. The most plausible explanation is that the relevance labels were derived from general-model candidates, and the corpus contains short search-text fields rather than full clinical prose — the domain the biomedical model was optimized for.

**CrossEncoder reranking** (`cross-encoder/ms-marco-MiniLM-L-6-v2` over top-50 hybrid candidates) also did not improve metrics; scores dropped across all four reported metrics versus the hybrid standard. Both experiments are preserved as standalone scripts and are not enabled by default.

### Error Analysis

Seven failure mode categories were identified across 15 qualitative entries: `synonym_mismatch`, `semantic_drift`, `lexical_overmatch`, `biomarker_vs_treatment_confusion`, `nonmotor_symptom_ambiguity`, `field_specificity_gap`, and `candidate_pool_bias`. These categories are specific enough to be actionable for future label auditing and benchmark expansion.

---

## Limitations

- **Candidate-pool bias**: relevance labels were assigned from within the retriever's own top-10 output, which inflates all metrics and particularly benefits the hybrid method used to generate the candidate pool. The benchmark card documents this explicitly.
- **Domain scope**: data is limited to Parkinson's disease trials from ClinicalTrials.gov. Findings may not generalise to other clinical domains or query distributions.
- **Embedding model**: `all-MiniLM-L6-v2` is a general-purpose model, not optimised for biomedical text. The BioLORD experiment suggests this may not be the binding constraint for this corpus, but the question is not fully resolved.
- **Label quality**: relevance grades were manually assigned by a single annotator without independent validation. Expanding to multi-annotator labels with inter-rater agreement reporting would strengthen the benchmark considerably.
- **Summaries are template-based**: no language generation is involved. Summary quality is bounded by the template structure, not retrieval quality.
- **No authentication, cloud deployment, or persistent user sessions.**

---

## Transferable Skills Demonstrated

| Skill | Where demonstrated |
|---|---|
| Benchmark design | 46-query graded benchmark with explicit methodology; candidate-pool bias named and documented |
| AI evaluation | Five-metric framework; controlled alpha experiments; negative results reported fully |
| Structured reasoning | Separate controlled experiments for each variable; clear separation between main pipeline and research scripts |
| Qualitative error analysis | 15 entries, 7 named failure modes, mechanistic explanations per case |
| Nuanced results interpretation | High scores not overclaimed; benchmark caveat stated prominently; negative experiments not omitted |
| Limitation handling | Limitations section is specific and actionable, not generic; future mitigations proposed per limitation |
| Written analysis | Findings section distinguishes between what the numbers show and what they mean |

---

## Tech Stack

Python 3.12 · FastAPI · Streamlit · SQLite · rank-bm25 · sentence-transformers · pytest

---

## Usage

### Setup

```bash
git clone <repo-url>
cd biomedical-evidence-retrieval
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

### Run Order

```bash
# 1. Download raw trial data
python -m scripts.download

# 2. Parse and load into SQLite
python -m scripts.ingest

# 3. Build BM25 index
python -m scripts.build_bm25_index

# 4. Build sentence embeddings (slowest step)
python -m scripts.build_embeddings

# 5. Start FastAPI backend (keep terminal open)
python -m uvicorn app.api.main:app --reload

# 6. Start Streamlit frontend (new terminal)
python -m streamlit run ui/streamlit_app.py
```

- FastAPI docs: [http://localhost:8000/docs](http://localhost:8000/docs)
- Streamlit app: [http://localhost:8501](http://localhost:8501)

### Evaluation

```bash
python -m eval.evaluate --alpha 0.5   # hybrid
python -m eval.evaluate --alpha 1.0   # BM25-only
python -m eval.evaluate --alpha 0.0   # semantic-only
```

> The FastAPI backend must be running before running the evaluation script.

```bash
pytest
```

---

## Reproducibility Notes

- Tested with **Python 3.12**. All dependencies pinned in `requirements.txt`.
- `data/raw/`, `db/trials.db`, and `indexes/` are git-ignored; regenerate locally via steps 1–4 above.
- Biomedical embeddings (`indexes/biomedical_embeddings.npy`) are optional — only needed for `eval/compare_retrievers.py` and `eval/collect_unlabeled_candidates.py`. The main app and benchmark use `all-MiniLM-L6-v2` only.

---

## Future Improvements

- **Label audit**: manually review `eval/unlabeled_candidates_alpha_0_5.json` to reduce candidate-pool bias and produce more reliable benchmark scores
- **Benchmark expansion**: add queries beyond Parkinson's disease and source independent relevance judgments to validate retrieval across a broader clinical domain
- **LLM-based summaries**: replace template summaries with a lightweight LLM call for more readable, context-aware trial descriptions
- **Cloud deployment**: containerise with Docker and deploy the FastAPI backend and Streamlit frontend to a public URL

---

---

## Positioning Note (for Mercor Generalist Expert application)

**What changed:**

- The title and opening section now lead with evaluation and benchmarking rather than the biomedical domain. The retrieval system is described as a vehicle for the evaluation work, not the other way around.
- A "What This Project Demonstrates" section was added near the top, with each bullet mapped to a transferable skill — evaluation practice, benchmark design, structured reasoning, error analysis, limitation handling. This is the first substantive section a reviewer reads.
- The findings section was split into positive results, negative results (now explicitly named and given their own subsection), and error analysis. Keeping negative results visible signals evaluation discipline rather than result cherry-picking.
- The limitations section was made specific and actionable — each limitation has a mechanism and a proposed mitigation — rather than a generic disclaimer list.
- A "Transferable Skills Demonstrated" table was added before the tech stack, mapping each skill to a concrete location in the project. This makes the evaluation value legible without requiring a reviewer to infer it from the technical sections.
- The benchmark caveat was promoted to a named callout in both the findings table and the benchmark design section, rather than appearing once as a footnote.

**Why this supports a Mercor Generalist Expert application:**

Generalist Expert roles typically involve reviewing and evaluating AI outputs — assessing quality, identifying failure modes, interpreting results in context, and communicating findings with appropriate confidence. This README now signals exactly those capabilities: careful benchmark design, honest reporting of both positive and negative results, structured qualitative analysis, and a clear-eyed account of what the numbers do and don't mean. The biomedical context is preserved accurately but no longer dominates the framing.
