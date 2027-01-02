# Phase 1 validation protocol

## Dataset

Use 120 consented or rights-cleared source passages, balanced across academic, technical, business, conversational, creative/editorial, and Nigerian English/regional writing. Aim for 20 passages per category. Split by source document and author before any runs so adjacent passages from one document cannot appear in both development and evaluation.

- 60 training/reference examples, 10 per category.
- 24 prompt-development examples, 4 per category.
- 36 held-out evaluation examples, 6 per category.
- Keep evaluation rewrites and evaluation-only references out of prompts, adapters, retrieval indexes, and training.
- Include factual anchors such as names, dates, numbers, citations, headings, lists, and formatting markers in the evaluation sample metadata.
- Record consent or license, provenance, and retention/deletion decision for every sample.

The public GoHumanize test split is a separate generic smoke test. It does not substitute for this dataset because it lacks author-conditioned references and several requested genres.

## Controlled runs

For every held-out source, send the same input to each eligible condition. Keep model version, prompt, temperature, top-p, maximum output, and context window fixed within a condition. Run each condition three times. Store raw outputs, wall-clock time, token counts, finish reason, model/version, and settings. Do not silently discard failed or truncated outputs.

Conditions are A through F in `README.md`. Do not use the paid Gemini route for A, D, or E until a small token budget is explicitly approved. B and C can be measured locally without provider charges. Keep production prompts and routes unchanged during the experiment.

## Human evaluation

Generate a shuffled blind review CSV with `make_review_packet.py`. Have at least two reviewers independently rate each output from 1 to 5 for meaning preservation, target-author voice similarity, naturalness/readability, factual/citation preservation, repeatability, and grammar/coherence. Average each criterion, then calculate the weighted score from the concept note: 25%, 25%, 20%, 15%, 10%, and 5% respectively. Preserve notes and report disagreement. Do not use AI-detector scores as an acceptance criterion.

Automated diagnostics in `score_outputs.py` cover simple number/citation retention, output change, latency, and run-to-run string similarity. They are screening signals. They do not establish semantic preservation or author-voice similarity.

## Long-document and operational checks

After a short-input condition passes the blind review, test a held-out long document with 10k, 20k, 40k, and 50k words. Preserve document structure and evaluate all chunks, including the last chunk after simulated interruption/resume. Record completion rate, missing/duplicated text, chunk time, total wall-clock time, peak memory, retry count, and whether a failed run resumes without losing completed work. Keep output format and attachment handling as a separate document-fidelity test.

Estimate local inference cost from measured throughput and hardware use. Estimate hosted cost from actual provider token usage and current published pricing. Report both separately, and include setup/maintenance costs. Do not extrapolate quality from throughput.

## Decision rule

Advance an approach only if it improves the weighted blind score over A on held-out author data, has no material meaning/fact/citation regression, performs across all six categories and repeated runs, passes long-document recovery checks, and has commercially compatible licenses and sustainable operating costs. If the author-specific dataset or paid-call budget is missing, report those conditions as untested rather than filling gaps with synthetic scores.
