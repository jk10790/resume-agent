# Resume Agent

An AI-powered resume tailoring and job application assistant that helps you:

- **Tailor your resume** to match specific job descriptions
- **Evaluate job fit** to determine if you're a good match
- **Extract job descriptions** from job listing URLs
- **Track applications** and manage your job search

## Features

- **Resume tailoring** – AI customizes your resume from job descriptions while keeping content honest
- **Job fit evaluation** – Fit score (1–10) and recommendations
- **Job description extraction** – Scrape and clean JDs from URLs
- **Google Docs integration** – Read/write resumes via Google Docs (OAuth or file-based auth)
- **Application tracking** – SQLite-backed application tracker
- **Change logging** – Markdown diffs of resume changes
- **Multiple LLM providers** – Ollama, Groq, OpenAI, Anthropic (Claude), optional taut
- **Job search** – not in this app. Finding jobs, and fit checks and tailoring inside a Claude Code session, are a separate plugin: [jk10790/job-search-mcp](https://github.com/jk10790/job-search-mcp)
- **Prompt library** – one Markdown file per LLM task, each declaring its model tier ([docs/ARCHITECTURE.md](docs/ARCHITECTURE.md))

## Quick Start

**How it works:** see [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

### Prerequisites

- Python 3.10+
- An LLM provider: **Ollama**, **Groq**, **OpenAI**, or **Anthropic**
- Google account (Drive + Docs) for the web app's resume storage
- Node.js for the React frontend (if using Web UI)

### Installation

```bash
git clone <repo-url>
cd resume-agent
python3 -m venv venv   # or: python3 -m venv .venv
source venv/bin/activate   # or: source .venv/bin/activate   (Windows: venv\Scripts\activate)
pip install -r requirements.txt
pip install -e .
```

On macOS with an externally-managed Python:

```bash
pip install --break-system-packages -r requirements.txt
```

### LLM configuration

Pick one provider and add to `.env`:

**Groq (recommended)**  
`LLM_PROVIDER=groq`  
`GROQ_API_KEY=<your_key>`  
`GROQ_MODEL=llama-3.3-70b-versatile`

**Ollama (local)**  
`LLM_PROVIDER=ollama`  
`OLLAMA_MODEL=llama2`  
Run: `ollama serve` and `ollama pull llama2`

**OpenAI**  
`LLM_PROVIDER=openai`  
`OPENAI_API_KEY=<your_key>`  
`OPENAI_MODEL=gpt-4o-mini`

**Anthropic (Claude)**  
`LLM_PROVIDER=anthropic`  
`ANTHROPIC_API_KEY=<your_key>`  
`ANTHROPIC_MODEL=claude-sonnet-4-20250514`

**Taut (optional)**  
`LLM_PROVIDER=taut` routes calls through the taut middleware (tiered models, cost accounting). taut is not on PyPI: it needs a local editable install (`pip install -e ../taut`; see `requirements.txt`).

A more capable model generally follows edit instructions more reliably. Switching providers needs only `.env` changes, e.g. `OPENAI_MODEL=gpt-4o`.

### Google API (web app only)

1. In [Google Cloud Console](https://console.cloud.google.com/), create a project and enable **Drive API** and **Docs API**.
2. Create **OAuth 2.0** credentials (Web application).
3. Add redirect URI: `http://localhost:8000/api/auth/google/callback`.
4. In **OAuth consent screen**, add scopes: `drive`, `documents`, `userinfo.email`, `userinfo.profile`. Add test users if the app is in Testing mode.
5. In `.env`:
   ```env
   GOOGLE_OAUTH_CLIENT_ID=your_client_id.apps.googleusercontent.com
   GOOGLE_OAUTH_CLIENT_SECRET=your_client_secret
   SESSION_SECRET_KEY=your-random-secret-key
   ```

No `credentials.json` or manual doc IDs needed for the Web UI.

Google Drive and Docs are available only through the web app's Google sign-in. The CLI cannot use file-based Google auth.

### Interactive env setup (optional)

```bash
make setup    # runs scripts/setup_env.py
```

### Validate setup

```bash
python validate_app.py
```

## Usage

### Web UI (recommended)

Start backend and React frontend together:

```bash
make ui
```

Then open **http://localhost:3000**.  
To run them separately: `make api` (port 8000) and `make frontend` (port 3000).

**Alternative UI:**  
- CLI only: see below.

### Command line

The CLI only reads the application tracker. The `evaluate`, `tailor` and `apply` subcommands exist but exit with status 1 after printing "Google Drive/Docs are available only via the web app." (no resume work is done); use the web UI for those.

```bash
# List / search / stats
python main.py list
python main.py stats
python main.py search "company name"
```

## Configuration

### Environment variables

**LLM**  
- `LLM_PROVIDER` – `ollama` | `groq` | `openai` | `anthropic` | `taut` (tiered routing + per-call cost accounting)  
- Groq: `GROQ_API_KEY`, `GROQ_MODEL`, `GROQ_TEMPERATURE`, `GROQ_TOP_P`, `GROQ_MAX_TOKENS`  
- Ollama: `OLLAMA_MODEL`  
- OpenAI: `OPENAI_API_KEY`, `OPENAI_MODEL`, `OPENAI_TEMPERATURE`, `OPENAI_TOP_P`, `OPENAI_MAX_TOKENS`  
- Anthropic: `ANTHROPIC_API_KEY`, `ANTHROPIC_MODEL`, `ANTHROPIC_TEMPERATURE`, `ANTHROPIC_MAX_TOKENS`

**Google (optional for Web UI)**  
- `GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET`  
- `GOOGLE_OAUTH_REDIRECT_URI` (default: `http://localhost:8000/api/auth/google/callback`)  
- `SESSION_SECRET_KEY`

**Chrome extension**  
- To use the [Chrome extension](chrome_extension/README.md) (evaluate fit from any job page), add your extension origin to CORS:  
  `API_CORS_ORIGINS=http://localhost:3000,chrome-extension://YOUR_EXTENSION_ID`  
  (Get the ID from `chrome://extensions` after loading the unpacked extension.)

**Other**  
- `APPLICATION_DB_PATH`, `MEMORY_FILE`, `LOG_FILE`  
- `LLM_CACHE_SIZE`, `LLM_MAX_RETRIES`, `LLM_RETRY_DELAY`  
- `JD_EXTRACTION_TIMEOUT`, `JD_TEXT_LIMIT`
- `TAILORING_VALIDATION_MODE` – `rules` (default) | `full` | `off`  
- `GOOGLE_API_TIMEOUT`

## Testing

```bash
pytest tests/ -v
```

**Test layout**

- **Decisions, not just behaviour:** `test_task_registry.py` (model-tier policy over every task), `test_validation.py` (grounding rules), `test_pipelines.py` (step ordering and cost)
- `test_taut_provider.py` is skipped when taut is not installed

`make test` runs all tests (`make test-all` is equivalent).

## Project structure

```
resume-agent/
├── api/                    # FastAPI app
│   ├── main.py
│   └── routers/            # health, auth, applications, google_drive
├── resume_agent/
│   ├── agents/             # Parser, JD analyzer, fit evaluator, tailor, quality, ATS scorer
│   ├── agent/              # Claude Agent SDK tools (scripts/run_resume_agent.py)
│   ├── models/             # Pydantic models
│   ├── llm/                # Task registry, pipeline engine
│   ├── prompts/library/    # One Markdown file per LLM task (tier declared in frontmatter)
│   ├── pipelines/          # Fit/tailor/publish
│   ├── validation/         # Deterministic grounding rules
│   ├── review/             # Review bundles, ATS parsing
│   ├── services/           # LLM, strategy briefs, resume source
│   ├── storage/, tracking/, utils/, config.py
├── docs/ARCHITECTURE.md    # The design doc
├── frontend/                # React (Vite) UI
├── chrome_extension/        # Fit evaluation from any job page
├── scripts/                 # setup_env, prune_cache, run_resume_agent
├── tests/
├── main.py                 # CLI entry
├── validate_app.py
├── requirements.txt
└── Makefile
```

## Troubleshooting

**Google OAuth**  
- *redirect_uri_mismatch* – Use exactly `http://localhost:8000/api/auth/google/callback` in Cloud Console and `.env`.  
- *Access blocked / invalid request* – Add test users in OAuth consent screen; add required scopes.  

**LLM**  
- *Missing API key* – Set the key for your provider (`GROQ_API_KEY`, `OPENAI_API_KEY`, or `ANTHROPIC_API_KEY`).  
- *Provider not found* – Set `LLM_PROVIDER` to `groq`, `ollama`, `openai`, `anthropic`, or `taut`.

**General**  
- `.env` must be in project root. Paths in config resolve relative to project root.

## License

MIT. See [LICENSE](LICENSE).
