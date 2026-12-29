# WordPI

WordPI is a document rewriting assistant that adapts text to a specific author's voice while preserving meaning and avoiding unchanged wording.

## Features

- Rewrites pasted text or uploaded files (`.docx`, `.pdf`) in the author's voice
- Sentence-level rewriting with a similarity check: sentences too close to the original are regenerated
- Keeps headings, paragraphs and document structure intact for `.docx` output
- Rejoins sentences that were split across paragraphs (e.g. a continuation paragraph starting lowercase after one that doesn't end with punctuation)
- RAG retrieval over an embedded document library (ChromaDB + sentence-transformers)
- Gemini, FreeModel, and Groq can each be selected as the primary provider in Local API settings
- GPT-OSS 120B is the default Groq model, with streamed output and configurable reasoning effort
- Automatic Groq fallback remains available when Gemini reports a model or server error
- FastAPI service with auto-generated Swagger docs at `/docs`

## Setup

```bash
python -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

Create a `.env` file:

```
GEMINI_API_KEY=your_gemini_key
GROQ_API_KEY=your_groq_key
GHOSTWRITER_CHUNK_SIZE=8
```

The style prompt lives in `data/style_prompt.txt` and the RAG vector DB in `data/vector_db/`. If the DB is missing, build it from `data/dataset/`:

```bash
python scripts/embed.py
```

## Run

```bash
uvicorn api.main:app --reload --port 8000
```

- Web UI: http://localhost:8000
- Swagger docs: http://localhost:8000/docs
- Health check: http://localhost:8000/health

## API

### `POST /rewrite`

Submits a rewrite **job** and returns `202` with a `job_id` immediately. The rewrite
runs in the background, so the request never hangs past Cloudflare-style gateway timeouts.
Poll `GET /rewrite/{job_id}` until `status` is `done` or `error`, then download the result.

Accepts `multipart/form-data`. Provide exactly one of `draft` or `file`.

| Field | Type | Required | Description |
|---|---|---|---|
| `draft` | string | if no `file` | Document text to rewrite |
| `file` | file | if no `draft` | A `.docx` or `.pdf` file to rewrite |
| `system_prompt_override` | string | no | Replaces the default author-style prompt |

- **`POST /rewrite`** → `202 { "job_id": "...", "status": "running" }`
- **`GET /rewrite/{job_id}`** → `{ "status": "pending" | "running" | "done" | "error", ... }`
  - `draft` jobs: when `done`, includes `{ "rewritten": "..." }`
  - `file` jobs: when `done`, includes `{ "download_url": "/rewrite/{job_id}/download" }`
- **`GET /rewrite/{job_id}/download`** → the rewritten `.docx` (attachment named `<original>_rewritten.docx`)

Examples:

```bash
# submit a text job
curl -X POST http://localhost:8000/rewrite \
  -F 'draft=The quick brown fox jumps over the lazy dog.'
# -> 202 {"job_id":"abc123","status":"running"}
curl http://localhost:8000/rewrite/abc123
# -> {"job_id":"abc123","status":"done","rewritten":"..."}

# submit a file job
curl -X POST http://localhost:8000/rewrite -F 'file=@draft.docx'
# -> 202 {"job_id":"def456","status":"running"}
curl http://localhost:8000/rewrite/def456
# -> {"job_id":"def456","status":"done","download_url":"/rewrite/def456/download"}
curl -O http://localhost:8000/rewrite/def456/download
```

Errors return JSON with a `detail` field: `400` for missing/empty input or unsupported file types, `404` for unknown/expired jobs, `500` if the rewrite pipeline fails.

## Configuration (environment variables)

| Variable | Default | Description |
|---|---|---|
| `GEMINI_API_KEY` | — | Gemini API key |
| `GROQ_API_KEY` | — | Groq API key for direct use or Gemini fallback |
| `GROQ_MODEL` | `openai/gpt-oss-120b` | Groq chat model used when Groq is selected as the active provider |
| `GROQ_REASONING_EFFORT` | `medium` | GPT-OSS reasoning level when Groq is selected |
| `GROQ_MAX_COMPLETION_TOKENS` | `2048` | Maximum completion tokens requested per Groq call |
| `GROQ_TEMPERATURE` | `1` | Sampling temperature for direct Groq requests |
| `GHOSTWRITER_PROVIDER` | `gemini` | Primary provider (`gemini`, `freemodel`, or `groq`) |
| `GEMINI_MODEL` | `gemini-3.6-flash` | Gemini model name |
| `FREEMODEL_API_KEY` | — | FreeModel API key for its OpenAI-compatible endpoint |
| `FREEMODEL_BASE_URL` | `https://freemodel.in/v1` | FreeModel API base URL |
| `FREEMODEL_MODEL` | `gemini-3.8-flash` | Model ID available to the FreeModel key |
| `FREEMODEL_OUTPUT_LIMIT` | `4096` | Maximum requested output tokens per call, including reasoning if counted by the provider |
| `FREEMODEL_INPUT_CHAR_LIMIT` | `16000` | Reject larger requests locally before sending them |
| `FREEMODEL_REASONING_EFFORT` | `minimal` | Gemini 3 reasoning level sent through FreeModel's chat-completions endpoint |
| `GHOSTWRITER_CHUNK_SIZE` | `8` | Maximum sentences per rewrite request |
| `GHOSTWRITER_MAX_WORKERS` | `4` | Chunks rewritten in parallel (one LLM call per worker) |
| `GHOSTWRITER_KEEP_RATIO` | `0` | Fraction of sentences kept verbatim |
| `GHOSTWRITER_TEMPERATURE` | `0.8` | Sampling temperature |

To use Gemini through FreeModel, set `GHOSTWRITER_PROVIDER=freemodel` and provide
`FREEMODEL_API_KEY`. The model ID must be available to your key in FreeModel's
`/v1/models` catalogue.

Groq can be selected in Local API settings, where you can paste a key, load the
models available to it, test the selected model, and save it for local rewrites.
The saved key is stored in the local settings file with owner-only permissions.
You can also use `GROQ_API_KEY` and the Groq environment settings above.

## Passage feedback

In the review workspace, highlight text in the rewrite and select **Flag selection**. Add a note or preferred wording, then save the feedback or request a new version of the selection. The rest of the section stays in place.

The local backend stores feedback in data/review_memory.sqlite3. A requested repair compares the draft with the source section and records a diagnosis. When you approve a changed passage, relevant reviewed corrections can guide later rewrites using the same voice guide. Saved notes can also help identify mistakes to avoid.

This uses stored examples in model prompts. It does not change the model's weights. The database contains document text and feedback, so keep it with your private project data. The file is excluded from Git.

## Performance / timeouts

The full author voice guide is included with rewrite calls. Batches contain up to eight sentences, and near-copies may receive one extra voice-difference pass. A completed first-pass draft is kept if an optional refinement cannot run. A failed job is not automatically restarted in full. Parallel workers reduce elapsed time without reducing tokens.

The workspace footer displays locally recorded, provider-reported FreeModel usage for the current UTC day. Click it to refresh. For a breakdown, run

```sh
python -m ghostwriter.usage
python -m ghostwriter.usage --day 2026-12-24
```

Records in `data/token_usage.jsonl` contain request metadata and token counts, without document text or API keys. Calls without provider usage are listed as unreported. Earlier calls cannot be reconstructed from this log. FreeModel's dashboard remains the billing reference.

Use **API settings** in the local workspace to save Gemini and FreeModel keys and choose the active provider. Key values are kept in the owner-readable `data/local_settings.json` file and are never sent back to the browser after saving. Approved examples and saved feedback are opt-in for each rewrite.

## Optional prepaid Naira wallet

The workspace includes a wallet screen, section-level usage meter, Korapay checkout, and server-side wallet ledger. Wallet checkout stays off by default, so the local BYOK workflow continues unchanged. To enable a deployed shared-key service, set these server environment values

```env
WORDPI_BILLING_ENABLED=true
KORAPAY_SECRET_KEY=your_korapay_secret_key
WORDPI_FREEMODEL_API_KEY=your_server_owned_freemodel_key
WORDPI_PUBLIC_URL=https://your-wordpi-domain.example
WORDPI_USD_NGN_RATE=1397.46
WORDPI_BILLING_MODEL=gemini-3.8-flash
WORDPI_SESSION_SECRET=use-a-long-random-secret
```

The server must use HTTPS in a public deployment. The dedicated `WORDPI_FREEMODEL_API_KEY` is used for prepaid calls and is never returned to the browser. Customer top-ups are credited only after server-side Korapay transaction verification. The signed webhook is configured as `https://your-wordpi-domain.example/billing/korapay/webhook`. Minimum top-up is ₦1,000. Credits follow the selected WordPI price of $11 per 30 million FreeModel plan units. Korapay's merchant-borne transaction fees reduce WordPI's proceeds and do not increase the user's credited amount.

Naira top-ups are converted into PI-token balance using the configured WordPI price, and the wallet displays both the remaining PI tokens and their Naira value. The live meter distinguishes raw provider-reported tokens from model-weighted plan units. WordPI displays PI, with 1 PI equal to 1,000 weighted plan units. The section meter works in local mode even when Korapay is off, without deducting a balance. If FreeModel omits token usage for a successful response, WordPI uses an explicitly marked text-length estimate. Prepaid users can choose GPT-6 Luna, Gemini 3.8 Flash, or Gemini 4 Carbon. GPT-6 Luna uses 1× input and 4× output plan-token rates. `WORDPI_BILLING_MODEL` supplies the configured default when a model choice is unavailable. Model-weighted plan-token rates differ by choice. API-key settings and model tests are disabled while prepaid service mode is active so customers cannot change the shared provider or run unmetered test calls.

WordPI account passwords and email confirmation are handled by Supabase Auth. WordPI assigns a stable `WP-...` account ID and uses revocable server-side sessions. Creating an account links the wallet already open in that browser. Sign-in resolves the Supabase user to the same WordPI wallet record, so its PI balance and ledger remain together across browser sessions. New top-ups require a signed-in account. If someone signs in while a different browser wallet still has PI or a payment in progress, WordPI blocks the switch and leaves both balances untouched.

Add the Supabase project URL and public client key to `.env`, then restart WordPI.

```dotenv
SUPABASE_URL=https://your-project-ref.supabase.co
SUPABASE_ANON_KEY=your-anon-or-publishable-key
# Alternatively, set SUPABASE_PUBLISHABLE_KEY instead of SUPABASE_ANON_KEY.
```

Use the anon or publishable key here. Do not put a Supabase service-role or secret key in the browser. Supabase email confirmation follows the project Auth settings. If confirmation is enabled, a new user confirms the email first, then signs in to establish the WordPI session. WordPI account sessions last up to 30 days. Password reset is not wired into the app yet. Wallets, account-to-wallet mappings, and WordPI sessions live in `data/billing.sqlite3`, so back up that file and the session secret together and use persistent storage for a deployed service. The Supabase Auth user is remote, while wallet balances remain in the WordPI SQLite database.

## Project layout

```
api/               FastAPI app
ghostwriter/       core rewrite engine (config, llm, rag, parse, style)
scripts/           data pipeline: extract, split, clean, embed
data/              style prompt, vector DB, inputs and rewritten output
```

## Deployment

Containerized deployment (Docker / Railway) docs coming soon. Note `data/vector_db` and `data/dataset/` are gitignored — rebuild or restore them on the server.
