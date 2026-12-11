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
- **Multiple LLM providers** – Ollama, Groq, OpenAI, Anthropic (Claude)
- **Discover roles** – Search public ATS feeds across a tracked company catalog, review candidates in a persistent inbox, shortlist/dismiss with feedback (`DISCOVER_ENABLED=true`, `DISCOVER_PROVIDER=ats_api`; see [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md))
- **Agentic discovery from a Claude Code session** – A stdio MCP server (`northstar-jobs`) exposes brief-driven search, triage, fit and tailoring so judgement runs under your own Claude subscription instead of a hosted API key ([docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)). Fit and tailoring answers are checked by code: every must-have in the posting must be answered with a verbatim resume quote, years are counted from your resume's dates, the score is capped when a hard requirement is not shown, and drafts get a recruiter-search check (no ATS score)
- **Prompt library** – one Markdown file per LLM task, each declaring its model tier ([docs/ARCHITECTURE.md](docs/ARCHITECTURE.md))

## Quick Start

**How it works:** see [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

### Prerequisites

- Python 3.10+
- An LLM provider: **Ollama**, **Groq**, **OpenAI**, or **Anthropic**
- Google account (Drive + Docs) for the web app's resume storage (not needed for the Claude/MCP path below)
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

**Model choice**  
Yes – a more capable model generally follows instructions more reliably (e.g. “replace this word”, “break these sentences”) and can improve resume quality and tailoring. You’re already on Groq’s strongest option (`llama-3.3-70b-versatile`). For even more consistent instruction-following you can switch to OpenAI:

- **OpenAI `gpt-4o`** – Best instruction-following and nuance; higher cost.  
  In `.env`: `LLM_PROVIDER=openai`, `OPENAI_API_KEY=<key>`, `OPENAI_MODEL=gpt-4o`
- **OpenAI `gpt-4o-mini`** – Good balance of cost and quality (default if you only set `LLM_PROVIDER=openai`).

So: **better LLM → better understanding and more reliable edits**; the app supports Groq (current) and OpenAI so you can switch via `.env` without code changes.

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

No `credentials.json` or manual doc IDs needed for the Web UI. The `northstar-jobs` MCP server does not use any of this.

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

### Using it from Claude (MCP)

No Google project, login or OAuth is involved.

```bash
claude mcp add northstar-jobs -- /path/to/.venv/bin/python -m resume_agent.agent.mcp_discovery
```

Then, in a Claude session, give it your resume once: upload or point to a `.pdf`, `.docx`, `.txt` or `.md` file, paste the text, or (for a Google Doc) let Claude read it with your Google Drive connector. Claude saves it with `resume_save`; check it with `resume_show`. The copy lives in `.northstar_resume/` (git-ignored, owner-only; override with `NORTHSTAR_RESUME_DIR`). It does not follow the original, so ask Claude to save it again after you edit your resume. A fresh install needs no sign-in: a local user is created on first use. Once you approve a tailored draft, `tailor_export` writes it as `.docx` and/or `.pdf` into `exports/` (git-ignored; override with `NORTHSTAR_EXPORT_DIR`); Claude can then offer to put the files on your Drive using your own Drive connector.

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

The CLI only reads the application tracker. The `evaluate`, `tailor` and `apply` subcommands exist but exit immediately with "Google Drive/Docs are available only via the web app"; use the web UI for those.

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

**Discover roles** (optional)
- `DISCOVER_ENABLED` – `true`/`false` (default `false`)
- `DISCOVER_PROVIDER` – `ats_api` for the curated public-ATS catalog (default `none`)
- `RESUME_AGENT_USER_EMAIL` – disambiguates the local user for the `northstar-jobs` MCP server when more than one exists
- `NORTHSTAR_EXPORT_DIR` – where `tailor_export` writes files (default `exports/`)
- `NORTHSTAR_RESUME_DIR` – where the MCP server keeps its saved resume (default `.northstar_resume/`)
- See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)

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

- **Decisions, not just behaviour:** `test_task_registry.py` (model-tier policy over every task), `test_validation.py` (grounding rules), `test_pipelines.py` (step ordering and cost), `test_brief_service.py` (a brief clause removes roles)
- **E2E (real APIs):** `test_northstar_e2e.py`, `test_integration_e2e.py` – needs provider credentials
- **React UI (Playwright):** `test_frontend_playwright.py` – start backend and frontend (`make api`, `make frontend`), then:  
  `UI_TESTS=true pytest tests/test_frontend_playwright.py -v`

**Make targets**

- `make test` – all tests  
- `make test-integration` – E2E with real APIs  
- `make test-frontend-playwright` – React Playwright (checks that servers are up)  
- `make test-backend-api` – backend API integration suite  

## Project structure

```
resume-agent/
├── api/                    # FastAPI app
│   ├── main.py
│   └── routers/            # health, auth, applications, google_drive, discover
├── resume_agent/
│   ├── agents/             # Parser, JD analyzer, fit evaluator, tailor, quality, ATS scorer
│   ├── agent/              # mcp_discovery.py (northstar-jobs MCP server)
│   ├── models/             # Pydantic models
│   ├── llm/                # Task registry, pipeline engine, session executor
│   ├── prompts/library/    # One Markdown file per LLM task (tier declared in frontmatter)
│   ├── pipelines/          # Fit/tailor/publish, session suspend/resume (resumable.py)
│   ├── validation/         # Deterministic grounding rules
│   ├── review/             # Review bundles, ATS parsing
│   ├── services/           # LLM, brief, discovery (services/discovery/)
│   ├── storage/, tracking/, utils/, config.py
├── docs/ARCHITECTURE.md    # The design doc
├── frontend/                # React (Vite) UI
├── chrome_extension/        # Fit evaluation from any job page
├── config/                  # discovery_sources.yml (tracked company catalog)
├── scripts/                 # setup_env, build_sponsors, prune_discovery_cache, run_resume_agent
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
- *deleted_client* – Remove `token.json` and re-run file-based auth if using legacy flow.

**LLM**  
- *Missing API key* – Set the key for your provider (`GROQ_API_KEY`, `OPENAI_API_KEY`, or `ANTHROPIC_API_KEY`).  
- *Provider not found* – Set `LLM_PROVIDER` to `groq`, `ollama`, `openai`, or `anthropic`.

**General**  
- `.env` must be in project root. Paths in config resolve relative to project root.

## License

MIT. See [LICENSE](LICENSE).
