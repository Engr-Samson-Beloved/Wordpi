# HumanAI Phase 1 report

## Executive result

The isolated local POC is runnable. Two public 4-bit models were tested on the same 100 public short passages, three times each, for 300 generations per model. Neither model was tested against your author profile, and the existing Gemini engine was not called. The user requested no paid Gemini calls.

The current result is **no-go for production selection**. The tests provide throughput and basic repeatability diagnostics for generic rewriting. They do not establish author-voice fidelity, semantic safety, long-document output quality, commercial fitness, or advantage over WordPI's Gemini path.

## Local conditions and result

| Measure | GoHumanize Open Humanizer Q4_K_M | Open Humanizer 4B Q4_K_M |
|---|---:|---:|
| Public samples | 100 | 100 |
| Runs per sample | 3 | 3 |
| Non-empty successful outputs | 300/300 | 300/300 |
| Empty/request failures | 0 | 0 |
| Finish reason `stop` | 300/300 | 300/300 |
| Mean latency, 144-word fiction passages | 3.70 s | 4.48 s |
| Mean latency, 166-word nonfiction passages | 4.14 s | 5.16 s |
| Mean latency, 300-word modern passages | 6.57 s | 8.29 s |
| Character-level repeatability, fiction | 0.252 | 0.257 |
| Character-level repeatability, nonfiction | 0.278 | 0.250 |
| Character-level repeatability, modern | 0.440 | 0.482 |

Both models used llama.cpp 1.2.0 on an Apple M1 Max with 64 GB unified memory. Each used its published prompt, temperature 0.7, top-p 0.9, and a 700-token output cap. They were quantized Q4_K_M GGUFs of about 2.5 GB each. B and C were sequential local runs. Raw rows preserve source text, outputs, settings, prompt hashes, runtime labels, finish reasons, token usage when returned, and latency.

llama.cpp emitted repeated non-fatal slot warnings while serving both batches. All 600 calls still completed with non-empty output and a `stop` finish reason. Treat that as a runtime diagnostic to watch in further testing.

Open Humanizer was roughly 26% slower than GoHumanize on the modern passages. Its character-level repeatability score was a little higher on modern prose and similar or lower on the other two groups. These values are not quality scores. String similarity can fall when two rewrites use different wording while preserving meaning, or stay high while meaning changes.

The selected set had no citation anchors, so citation retention was not measured. Only 23 of 100 unique inputs contained numeric anchors. Across repeated runs, numeric retention was 99.64% for GoHumanize and 98.78% for Open Humanizer on the modern group. This sparse diagnostic is not proof of factual preservation. Human review is still needed for names, meaning, facts, and citations.

## Long-document mechanics

The separate `document_poc.py` is plain-text only. It chunks near 300 words, prioritizes sentence and paragraph boundaries, writes one JSONL record per completed chunk, resumes successful chunks for the same document/configuration, and updates a partial export that leaves the original text from the first missing chunk onward.

Three unit tests pass for exact source reassembly, simulated interruption, failed-chunk reporting, retry, and resume. A synthetic 35,070-word input split into 120 chunks, with no chunk larger than 300 words, then reassembled byte-for-byte. This was a chunker test without model inference. No real 40k/50k document was rewritten. DOCX images, diagrams, tables, styles, and embedded media are outside this POC.

Using the observed local modern-passage rates as a simple serial extrapolation gives about 14.6 minutes for 40k input words and 18.2 minutes for 50k with GoHumanize. Open Humanizer estimates about 18.4 minutes and 23.0 minutes respectively. These estimates exclude model startup, retries, review, export formatting, and failures. They do not apply to Gemini or the production service. Local API cost is zero, while electricity and hardware depreciation were not measured.

## Existing source review and reuse

- **GoHumanize** is a general rewrite model, not a chosen-author model. Its model card marks the model Apache-2.0 and its dataset card marks the public dataset CC BY 4.0. The published test notes unchanged passages and number-loss cases, so factual anchors need explicit checks. Review the [model card](https://huggingface.co/gohumanize/gohumanize-open-humanizer), [dataset card](https://huggingface.co/datasets/gohumanize/gohumanize-open-humanizer-dataset), and [published evaluation](https://github.com/GoHumanize-ai/gohumanize-open-humanizer/blob/main/docs/paper.md).
- **Open Humanizer 4B** is also a general English humanizer, not a target-author model. Its model card marks the weights Apache-2.0 and describes 7,806 training rows and 383 evaluation rows. Its training data includes a dataset with mixed row-level rights and AI-generated sides that may be restricted by provider terms. The weights were used for inference only here. Do a rights review before using its datasets or outputs for commercial training. See the [model card](https://huggingface.co/akhaliq/open-humanizer-4b) and [training dataset card](https://huggingface.co/datasets/jialinyyzz/humanizer-data).
- **ITDA** is the closest research method to target-author style transfer because it creates neutral-to-style pairs and trains style-specific models. It requires enough rights-cleared author examples and careful held-out evaluation. The public repo does not show a clear root code license, so this POC did not copy its code. See the [paper](https://www.sciencedirect.com/science/article/pii/S2666651024000135) and [repository](https://github.com/Vicky-Shao/ITDA).

## Recommendation

Keep the current Gemini path as the reference condition because it is the approach already reported to work for this author profile. The best next experiment is E, using the same Gemini engine with a compact set of author-approved examples, structured style rules, and a post-rewrite preservation check. D can be tested later to see whether a generic local humanizer before Gemini helps or weakens the author voice. B and C should remain optional research baselines until held-out author samples show a real benefit. F is a longer research path and needs data and licensing clearance.

Do not fine-tune from every accepted rewrite automatically. Store the original input, generated output, user's final correction or approval, feedback category, model/prompt version, consent status, and a train/prompt-development/evaluation split. First use curated approved examples as retrieval context. Only evaluate fine-tuning after there is enough reviewed data and a held-out result showing improvement without fact or voice regression.

## Experiment status

| Condition | Result |
|---|---|
| A. Existing Gemini engine | Not run. No paid calls were made. |
| B. GoHumanize alone | Completed on public generic test data. |
| C. Open Humanizer 4B alone | Completed on the same public generic test data. |
| D. Local model then Gemini | Not run. |
| E. Gemini with approved examples and validation | Not run. |
| F. ITDA | Paper/method review only. No code copied or model trained. |

The project still needs a rights-cleared, author-specific dataset before it can answer whether any condition reproduces the target voice. The concept note's requested six writing categories are not represented in the public smoke-test split.
