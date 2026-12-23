# Resume Agent

A local web app that checks how well your resume fits a job posting, tailors the
resume for it, and tracks your applications. Resumes are read from and saved to
Google Drive.

- **Fit check:** a 1–10 score with matches, gaps and recommendations
- **Strategy first:** review and approve a plan for the role before the resume is rewritten
- **Tailoring:** numbers your resume does not support are taken out; other unsupported claims are flagged
- **Job description extraction** from a posting URL
- **Application tracker** with search and statistics
- **[Chrome extension](chrome_extension/README.md):** run the fit check from a job page

It does not search for jobs. For that, use the separate Claude Code plugin
[job-search-mcp](https://github.com/jk10790/job-search-mcp). The two share no data.

## Setup

You need Python 3.10+, Node.js, a Google account, and access to one LLM provider.

### 1. Install

```bash
git clone https://github.com/jk10790/resume-agent.git
cd resume-agent
python3 -m venv .venv
source .venv/bin/activate      # Windows: .venv\Scripts\activate
make install
npm install --prefix frontend
```

### 2. Choose an LLM provider

Create `.env` in the project root with one of these:

| Provider | `.env` settings |
|---|---|
| Groq | `LLM_PROVIDER=groq`, `GROQ_API_KEY=...` |
| OpenAI | `LLM_PROVIDER=openai`, `OPENAI_API_KEY=...` |
| Anthropic | `LLM_PROVIDER=anthropic`, `ANTHROPIC_API_KEY=...` |
| Ollama (local, default) | `LLM_PROVIDER=ollama`, `OLLAMA_MODEL=llama2`; run `ollama pull llama2` and `ollama serve` |

Anthropic uses `claude-sonnet-4-6` unless you set `ANTHROPIC_MODEL`. The app sends a
`temperature`, which Claude 4.7 and later reject, so newer models need a code change.

`LLM_PROVIDER=taut` routes calls through the taut middleware, which picks a model
per task and records cost. It is not on PyPI; see the note in `requirements.txt`.

### 3. Connect Google

1. In [Google Cloud Console](https://console.cloud.google.com/), create a project and enable the **Drive** and **Docs** APIs.
2. On the OAuth consent screen, add the scopes `drive`, `documents`, `userinfo.email` and `userinfo.profile`. While the app is in Testing mode, add yourself as a test user.
3. Create an OAuth client ID of type **Web application** with the redirect URI `http://localhost:8000/api/auth/google/callback`.
4. Add to `.env`:

```env
GOOGLE_OAUTH_CLIENT_ID=your_client_id.apps.googleusercontent.com
GOOGLE_OAUTH_CLIENT_SECRET=your_client_secret
SESSION_SECRET_KEY=a-long-random-string
```

### 4. Run

```bash
make ui
```

Open http://localhost:3000 and sign in with Google. `make stop` frees ports 8000
and 3000. `make api` and `make frontend` run each half on its own.

## Command line

The CLI reads the application tracker:

```bash
python main.py list
python main.py stats
python main.py search "company name"
```

`evaluate`, `tailor` and `apply` need a Google sign-in, so they only work in the web app.

## Other settings

All optional. The full list, with defaults, is in [`resume_agent/config.py`](resume_agent/config.py).

| Variable | Purpose |
|---|---|
| `TAILORING_VALIDATION_MODE` | `rules` (default), `full` (adds a model review) or `off` |
| `API_CORS_ORIGINS` | allowed origins; add your Chrome extension's here |
| `GOOGLE_OAUTH_REDIRECT_URI`, `FRONTEND_URL` | change these if you change ports |
| `APPLICATION_DB_PATH` | database location (default `applications.db`) |
| `LLM_CACHE_TTL_HOURS` | how long model answers are reused (default 168) |

## Development

```bash
make test
python validate_app.py                      # quick check of imports, settings and database
python -m scripts.prune_cache --vacuum      # drop expired cache entries and shrink the database
python scripts/run_resume_agent.py "..."    # Claude Agent SDK chat; needs ANTHROPIC_API_KEY
```

| Path | Contents |
|---|---|
| `api/` | FastAPI backend |
| `frontend/` | React (Vite) UI |
| `chrome_extension/` | fit check from a job page |
| `resume_agent/` | agents, pipelines, prompts, validation, storage |
| `tests/` | test suite |

[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) explains how it works and why.

## Troubleshooting

- **`redirect_uri_mismatch`:** the redirect URI in Cloud Console and `.env` must match exactly.
- **Google says access is blocked:** add yourself as a test user and check the scopes.
- **Missing API key:** set the key for the provider named in `LLM_PROVIDER`.
- **Model not found (404):** the model has been retired; set a current one in `.env`.

## License

MIT. See [LICENSE](LICENSE).
