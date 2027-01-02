# HumanAI Phase 1 research workspace

This directory is separate from the WordPI production code. Experiments here must not change production prompts, routes, billing, or document handling.

## Current machine and runtime

- MacBook Pro with Apple M1 Max and 64 GB unified memory
- `llama.cpp` 1.2.0 is installed through Homebrew
- The shell currently resolves `python3` to 3.9.6. The benchmark scripts use only the standard library.
- Both Q4_K_M GGUFs are downloaded and their 100-passage, three-run public smoke tests completed.
- Model artifacts and private test files are excluded by this directory's `.gitignore`.

## Initial source review

### GoHumanize Open Humanizer

The model is a Qwen3-4B fine-tune for turning AI-styled English into more natural prose. Its 2,629 training pairs use public-domain book and US federal prose targets. Its dataset is marked CC BY 4.0 and its model card says Apache 2.0.

Its published evaluation is a useful warning for this project. It reports near-unchanged output on 29 percent of modern held-out passages and a lost number on 22.1 percent of modern rewrites. The target style is generic human prose rather than one selected author.

Sources include the [repository](https://github.com/GoHumanize-ai/gohumanize-open-humanizer), [model card](https://huggingface.co/gohumanize/gohumanize-open-humanizer), [dataset card](https://huggingface.co/datasets/gohumanize/gohumanize-open-humanizer-dataset), and [published results](https://github.com/GoHumanize-ai/gohumanize-open-humanizer/blob/main/docs/paper.md).

### Open Humanizer 4B

This is a Qwen3-4B-Instruct LoRA rewrite model. Its model card marks the weights Apache 2.0 and lists a 2.5 GB Q4_K_M GGUF. The model is English-only and aims to remove generic LLM phrasing. It is not trained for a particular author's voice. The card reports a 383-pair evaluation but does not provide blind author-voice results.

Its training combines the GoHumanize dataset with a dataset whose licenses are mixed by row. The card also warns that the AI-generated sides of its training data may be subject to the source providers' terms. This needs a separate commercial rights review before reuse in training.

Sources include the [model card](https://huggingface.co/akhaliq/open-humanizer-4b) and [training dataset card](https://huggingface.co/datasets/jialinyyzz/humanizer-data).

### ITDA

ITDA is the closest fit to author-specific transfer. Its method generates neutral-to-stylized pairs from a target author's examples, then trains a separate compact model for that style. The paper reports tests across four author or persona styles. The public repository describes a BART-base implementation and an older CUDA-oriented setup. No code license is visible in the repository root, so this workspace will use the paper as a research reference and will not copy the implementation into a commercial product without clearance.

Sources include the [paper](https://www.sciencedirect.com/science/article/pii/S2666651024000135) and [repository](https://github.com/Vicky-Shao/ITDA).

## Evaluation data

No private project documents have been copied into this workspace. The 100-sample author-voice evaluation needs consented reference texts and held-out rewrite inputs. The included schema records source/consent provenance, user approval, reviewer corrections, feedback categories, and model/prompt versions. Public GoHumanize test data can support a generic rewriting smoke test, but it cannot establish fidelity to a particular author or cover all requested categories.

Keep private samples and raw outputs in `data/` and `results/`. Both directories are ignored by Git. Do not put keys or account credentials in experiment files.

The public GoHumanize test split has 254 rows with three source categories: fiction (142), nonfiction (58), and modern (54). Passage lengths range from 75 to 412 words, so it is suitable for short/chunk-level smoke tests. It does not test 10k–50k-word document recovery and does not meet the six-category author-voice dataset requirement. It is a smoke-test set for generic rewriting and mechanics only. Do not treat its reference outputs as evidence that a model can reproduce a selected author's voice.

### GoHumanize public smoke-test result

100 samples were selected across fiction, nonfiction, and modern prose and run three times each with the same prompt, temperature 0.7, top-p 0.9, and 700-token output cap. All 300 calls returned non-empty outputs with a `stop` finish reason and no request errors. Mean per-call latency was 3.70 seconds for fiction passages (mean 144 input words), 4.14 seconds for nonfiction (mean 166 words), and 6.57 seconds for modern passages (mean 300 words). These are local M1 Max measurements for this quantization and llama.cpp build.

The character-level similarity between repeated outputs for the same passage averaged 0.25–0.44 by category, which signals substantial wording variation at this temperature. It is only a consistency diagnostic and does not establish meaning drift. Citation retention was unmeasurable because the selected public passages had no citation anchors. Number-anchor coverage was sparse in fiction and absent in nonfiction, so those results should not be treated as a broad fact-preservation score. Blind semantic and voice ratings remain required.

At the measured modern-passage rate, a serial local run estimates about 3.6, 7.3, 14.6, and 18.2 minutes for 10k, 20k, 40k, and 50k input words at roughly 300 words per chunk. This excludes model startup, retries, review, formatting work, and failures. It is a local generic-model throughput estimate, not a prediction for Gemini, WordPI production, or author-voice quality.

## Running the local POC

Download the public Q4_K_M files into `models/` and start one model at a time. The files are large, so the first download may take several minutes.

```bash
cd research/humanai_phase1
mkdir -p models
curl -fL 'https://huggingface.co/gohumanize/gohumanize-open-humanizer/resolve/main/gguf/gohumanize-open-humanizer-Q4_K_M.gguf?download=true' \
  -o models/gohumanize-open-humanizer-Q4_K_M.gguf
llama-server -m models/gohumanize-open-humanizer-Q4_K_M.gguf --host 127.0.0.1 --port 19032 --ctx-size 4096 --n-gpu-layers all
```

To switch to the other local baseline after stopping the first server, download and start its Q4_K_M file:

```bash
curl -fL 'https://huggingface.co/akhaliq/open-humanizer-4b/resolve/main/gguf/open-humanizer-4b-q4_k_m.gguf?download=true' \
  -o models/open-humanizer-4b-q4_k_m.gguf
llama-server -m models/open-humanizer-4b-q4_k_m.gguf --host 127.0.0.1 --port 19032 --ctx-size 4096 --n-gpu-layers all
```

In another terminal, run a small smoke test before scaling it up:

```bash
python3 run_local_benchmark.py \
  --dataset data/gohumanize_test.jsonl \
  --system-prompt prompts/gohumanize.txt \
  --model gohumanize-open-humanizer-Q4_K_M \
  --output results/gohumanize.jsonl \
  --limit 12 --runs 3
python3 score_outputs.py results/gohumanize.jsonl \
  --output results/gohumanize-diagnostics.csv \
  --summary-output results/gohumanize-summary.csv
python3 make_review_packet.py results/gohumanize.jsonl \
  --output results/gohumanize-blind-review.csv \
  --key-output results/gohumanize-review-key.csv
```

The runner appends results and skips successful model/sample/run combinations when rerun, so an interrupted benchmark can resume. Failed calls are retried on the next run. Use `--fresh` to replace an output file. The review key must stay private while reviewers rate the blind CSV.

The CSV diagnostics are not quality scores. Character similarity can reveal a near-copy or a large edit, while number and citation retention only catch simple exact-pattern cases. Semantic preservation, author voice, readability, repeatability and coherence need blinded human ratings. The rating columns follow the weighted rubric from the concept note.

## Plain-text document recovery POC

`document_poc.py` is separate from production. It chunks a `.txt` file near 300 words, prefers paragraph and sentence boundaries, writes each completed chunk to JSONL, and exports a partial file that keeps the original text from the first unprocessed chunk onward. Re-running with the same document, model, prompt hash, and settings skips successful chunks. A changed model or prompt gets a different configuration ID. Three unit tests cover source reconstruction, interruption, retry, and resume. A synthetic 35,070-word test created 120 chunks no larger than 300 words and reassembled the exact original text. That test made no model calls.

```bash
python3 document_poc.py data/private_document.txt \
  --system-prompt prompts/gohumanize.txt \
  --model gohumanize-open-humanizer-Q4_K_M \
  --results results/document-chunks.jsonl \
  --partial-output results/document-partial.txt \
  --status-output results/document-status.json \
  --target-words 300 --max-new-chunks 3
```

Remove `--max-new-chunks 3` on the next invocation to resume. The chunker and resume/export behavior have local unit tests. This POC currently handles plain text only. It does not read or preserve DOCX images, diagrams, tables, styles, or embedded media, and it does not validate meaning or author voice.

Validate a private author-voice dataset before using it:

```bash
python3 validate_dataset.py data/author_voice_evaluation.jsonl
```

For private samples, pass `--split evaluation` to the benchmark runner and keep train/prompt-development data in separate runs. Never include held-out text in prompt examples or a fine-tuning input.

## Experiment matrix

| ID | Experiment | Current status |
|---|---|---|
| A | Existing Gemini HumanAI engine | Not run. It uses the configured paid provider, so no calls will be made without an explicit test budget and authorized evaluation samples. |
| B | GoHumanize standalone | 100 public samples × 3 runs completed locally. Results are generic short-passage diagnostics only. |
| C | Open Humanizer 4B standalone | 100 public samples × 3 runs completed locally. Results are generic short-passage diagnostics only. |
| D | Specialized model followed by Gemini author conditioning | Not run. Depends on B/C results, private style data, and an approved Gemini test budget. |
| E | Gemini with approved examples and a fixed style rubric | Not run. Depends on consented style references and an approved Gemini test budget. |
| F | ITDA method replication or adaptation | Paper review started. Code reuse is not cleared. |

Run every eligible input three times with fixed settings. Preserve each output and latency. Keep training, prompt-development, and final evaluation sets separate. Use blind human ratings for voice and meaning. Automated measures are diagnostic only.

The public dataset can help compare B and C on generic rewriting behavior. For the actual author-voice claim and the other requested genres, prepare a consented dataset of at least 100 source passages and held-out target-author references, assigned to `train`, `prompt_dev`, or `evaluation` before any model run. Keep evaluation targets hidden from prompt construction and fine-tuning.

See [`phase1_report.md`](phase1_report.md) for the comparative findings, license review, throughput estimate, and current go/no-go decision.

## Commercial and production boundary

This is research-only. No model is approved for production. A go decision requires measured improvement on the same held-out samples, verified fact and citation preservation, a rights review, and a sustainable cost estimate.
