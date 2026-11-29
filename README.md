# Multiple-version Policy RAG (DHCS BHIN Example)

A local reader for California DHCS **Behavioral Health Information Notices (BHINs)**. The Change Tracker compares notices along supersession chains. Ask answers from the indexed BHIN PDFs (and optionally from the open chain’s sections).

This is a reading aid. It is not legal advice and does not replace the notices themselves.

## Document model

BHIN PDFs live in `data/bhin/` with filenames like `BHIN-26-023-V.26.23.0-20260623.pdf` (`family-V.x.y.z-YYYYMMDD`).

Supersession (which notice replaces which) comes from each PDF’s page-1 `SUPERSEDES:` line, cross-checked against the DHCS table of contents (`bhin_supersession.py` → `data/bhin/supersession.json` and `chains.csv`).

The Change Tracker lists **every primary BHIN PDF** under `data/bhin/`: multi-edition supersession chains where they exist, and single-notice pages otherwise. Ask can also search the full Chroma index (including attachments).

## What you can do

**Change Tracker.** `site/index.html` loads extracted chain text from `site/data/bhin-*/` and marks additions, deletions, and edits between two notices. Search the header picker to open a chain.

**Ask.** Default corpus is **All indexed PDFs (BHIN)** (Chroma under `index/`). Switch to **Open chain** to search only the tracker sections for the family on screen. Questions about what changed are answered from the open chain's sections whichever corpus is selected, because the PDF index holds no change notes; the reply names the corpus it used.

**Command line.** `document-rag` ingests PDFs, searches, asks with citations, and can summarize a file.

## Requirements

- Python 3.13 or newer
- [uv](https://docs.astral.sh/uv/)
- [Ollama](https://ollama.com/), for the local embedding model
- An Anthropic API key, unless you generate text with a local Hugging Face model

Embeddings always run locally (`embeddinggemma:300m` through Ollama). Answers use Claude Opus 5.5 by default.

`CHAT_MODEL`, `EMBED_MODEL` and `OLLAMA_HOST` override the defaults, so a deployment can point at Ollama in a sidecar or a different model. The chat model is not a request field: every ask spends the server's own API key. Changing `EMBED_MODEL` without re-ingesting fails the index check.

## Setup

```sh
uv sync
ollama pull embeddinggemma:300m
uv run playwright install chromium
```

Create a `.env` file in the project root (gitignored):

```sh
ANTHROPIC_API_KEY=your-key
```

Optional local generator:

```sh
uv sync --extra local
```

```sh
CHAT_PROVIDER=huggingface
```

## Download BHINs and build the tracker

```sh
uv run python file_download.py
uv run python bhin_supersession.py
uv run python build_bhin_site_data.py --clean
uv run python build_bhin_judgments.py
uv run document-rag ingest --data-dir data/bhin
```

`build_bhin_site_data.py` writes `site/data/library.json` and one folder per primary notice (`history.json`, `config.json`, `judgments.json`). Use `--chains-only` to rebuild just multi-edition families.

`build_bhin_judgments.py` fills `judgments.json` for multi-edition chains (AI draft notes: substantive vs minor, plus a short “why”). That powers the Change Tracker summary of differences. Re-run after rebuilding site data; `--default-pair-only` is cheaper if you only need the latest hop.

## Run the app

One FastAPI process serves the UI, tracker Ask, PDF files, and the Chroma API:

```sh
uv run document-rag-site
```

Open http://127.0.0.1:8765 (`HOST`, `PORT`, `INDEX_DIR`, `SITE_DIR`, `BHIN_FILES_DIR`, `RELOAD=1` override).

`/files/bhin/` serves the notice PDFs only; the rest of `data/bhin` (catalog, logs, cached page text) is not exposed.

PDFs for tracker links are served from `data/bhin` at `/files/bhin/...`.

`document-rag-api` is the same app with default port `8080`.

Ask needs Ollama for semantic ranking (keyword fallback if Ollama is down). Anthropic answers need `ANTHROPIC_API_KEY`.

Setting this up on another machine, from clone to published hostname: [deploy/SETUP-NEW-MACHINE.md](deploy/SETUP-NEW-MACHINE.md).

`SITE_PASSWORD` puts every route behind one shared password (HTTP Basic; the username is ignored). Unset it for localhost-only work. Binding `HOST` to anything but `127.0.0.1` requires it — the app refuses to start otherwise, since anyone who reaches the port spends the key. See [deploy/README.md](deploy/README.md) for serving it to other machines, on the local network or through a Cloudflare tunnel for people outside it.

## HTTP API

| Method | Path | Body |
| --- | --- | --- |
| `GET` | `/health` | — |
| `POST` | `/v1/search` | `{"question": "...", "files": [], "top_k": 6}` |
| `POST` | `/v1/ask` | `{"question": "...", "files": [], "provider": "anthropic"}` |
| `POST` | `/api/ask` | `{"question": "...", "document_id": "bhin-26-023", "corpus": "index\|tracker\|auto", "provider": "anthropic"}` |

OpenAPI: http://127.0.0.1:8765/docs

## Command-line index

```sh
uv run document-rag ingest --data-dir data/bhin
uv run document-rag search "peer support service function"
uv run document-rag ask "What service function code is used for peer support services?"
uv run document-rag summarize --file "BHIN-22-040-V.22.40.0-20220727"
uv run document-rag sync-bhin-latest --data-dir data/bhin
```

Default retrieval prefers **current** notices (`is_latest`) using `supersession.json`.

## Layout

```text
data/bhin/             BHIN PDFs, catalog.json, supersession.json, chains.csv
site/index.html        Change Tracker + Ask UI
site/data/             library.json and bhin-*/ history for supersession chains
src/document_rag/      ingest, retrieval, answers, FastAPI app
build_bhin_site_data.py  chains → site/data
index/                 local Chroma index (gitignored)
tests/                 pipeline tests (no live model APIs)
eval/                  quality pass and change-tracker probe
```

## Tests

```sh
uv run pytest
```

## License and source text

The notices are California DHCS policy documents. Keep them with their original wording when you share this project, and treat generated answers as a guide back to the cited page.
