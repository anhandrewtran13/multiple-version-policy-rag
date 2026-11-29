"""Unified HTTP app: Change Tracker site + Chroma ask/search API."""

from __future__ import annotations

import base64
import os
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from document_rag.answer import ask
from document_rag.config import CHAT_MODEL, HF_CHAT_MODEL, RagError, configured_provider
from document_rag.index import Index, resolve_files
from document_rag.models import ApiModels
from document_rag.retrieve import Retriever
from document_rag.section_ask import ask_document, document_folder, load_library
from document_rag.versions import is_change_question, scope_for_question

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_INDEX = ROOT / "index"
DEFAULT_SITE = ROOT / "site"
DEFAULT_BHIN_FILES = ROOT / "data" / "bhin"
# Anything else is treated as network-facing, which requires a password.
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
ProviderName = Literal["anthropic", "huggingface"]
CorpusName = Literal["auto", "tracker", "index"]


def _index_dir() -> Path:
    raw = os.environ.get("INDEX_DIR", "").strip()
    return Path(raw) if raw else DEFAULT_INDEX


def _site_dir() -> Path:
    raw = os.environ.get("SITE_DIR", "").strip()
    return Path(raw) if raw else DEFAULT_SITE


def _bhin_files_dir() -> Path:
    raw = os.environ.get("BHIN_FILES_DIR", "").strip()
    return Path(raw) if raw else DEFAULT_BHIN_FILES


def _site_password() -> str:
    return os.environ.get("SITE_PASSWORD", "").strip()


def _password_ok(header: str | None, password: str) -> bool:
    """True when an HTTP Basic header carries the shared password.

    The username is ignored: there is one secret to hand round, not two.
    """
    scheme, _, encoded = (header or "").partition(" ")
    if scheme.lower() != "basic":
        return False
    try:
        decoded = base64.b64decode(encoded, validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return False
    _, _, supplied = decoded.partition(":")
    return secrets.compare_digest(supplied, password)


def _public_source(source: dict[str, Any]) -> dict[str, Any]:
    """Stable citation fields for API clients (drop internal chunk offsets)."""
    return {
        "source_id": source.get("source_id"),
        "title": source.get("title"),
        "filename": source.get("filename"),
        "family": source.get("family"),
        "version": source.get("version") or "",
        "version_date": source.get("version_date") or "",
        "section_id": source.get("section_id") or "",
        "page": source.get("page"),
        "text": source.get("text") or "",
        "rank": source.get("rank"),
        "kind": source.get("kind") or "content",
        "is_latest": source.get("is_latest"),
        "href": source.get("href") or "",
        "document_id": source.get("document_id") or "",
    }


def _chat_models(provider: ProviderName | None) -> ApiModels:
    """The configured model for a provider.

    The model is deliberately not a request field: every ask spends tokens on
    the server's own API key, so the caller picks the provider, not what it
    costs. Set CHAT_MODEL or HF_CHAT_MODEL to change it.
    """
    provider = provider or configured_provider()  # type: ignore[assignment]
    chat_model = HF_CHAT_MODEL if provider == "huggingface" else CHAT_MODEL
    return ApiModels(chat_model, provider=provider)


def _tracker_available(site_data: Path, document_id: str | None) -> bool:
    if not document_id:
        return bool(load_library(site_data))
    folder = document_folder(site_data, document_id)
    return folder is not None and (folder / "history.json").is_file()


def resolve_corpus(
    corpus: CorpusName,
    document_id: str | None,
    site_data: Path,
    *,
    question: str = "",
) -> CorpusName:
    """The corpus to search, honoring the request except where it cannot answer.

    A change question ("what changed between ...") is answered from the tracker's
    section history. The Chroma index carries change notes only where
    ``document-rag diff`` indexed them, which does not apply to BHIN notices, so
    asking the index for one used to fail outright. The reply states the corpus
    actually used.
    """
    if is_change_question(question) and _tracker_available(site_data, document_id):
        return "tracker"
    if corpus in {"tracker", "index"}:
        return corpus
    if _tracker_available(site_data, document_id):
        return "tracker"
    return "index"


class SearchRequest(BaseModel):
    question: str = Field(..., min_length=1)
    files: list[str] = Field(default_factory=list)
    top_k: int = Field(default=6, ge=1, le=20)
    provider: ProviderName | None = None

    @field_validator("question")
    @classmethod
    def strip_question(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("question must not be empty")
        return text


class AskRequest(BaseModel):
    question: str = Field(..., min_length=1)
    files: list[str] = Field(default_factory=list)
    provider: ProviderName | None = None

    @field_validator("question")
    @classmethod
    def strip_question(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("question must not be empty")
        return text


class SiteAskRequest(BaseModel):
    """Body shape used by ``site/index.html`` Ask panel."""

    question: str = Field(..., min_length=1)
    document_id: str | None = None
    provider: ProviderName | None = None
    corpus: CorpusName = "auto"
    files: list[str] = Field(default_factory=list)

    @field_validator("question")
    @classmethod
    def strip_question(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("question must not be empty")
        return text

    @field_validator("document_id")
    @classmethod
    def strip_document_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        text = value.strip()
        return text or None


def get_index(request: Request) -> Index:
    index = getattr(request.app.state, "index", None)
    if index is None:
        detail = getattr(request.app.state, "index_error", None) or "Index is not loaded."
        raise HTTPException(status_code=503, detail=detail)
    return index


@asynccontextmanager
async def lifespan(app: FastAPI):
    index_dir = _index_dir()
    site_dir = _site_dir()
    app.state.site_dir = site_dir
    app.state.site_data = site_dir / "data"
    app.state.index_dir = str(index_dir)
    try:
        app.state.index = Index(index_dir)
        app.state.index_error = None
    except RagError as exc:
        app.state.index = None
        app.state.index_error = str(exc)
    try:
        yield
    finally:
        index = getattr(app.state, "index", None)
        if index is not None:
            index.close()


def create_app() -> FastAPI:
    app = FastAPI(
        title="document-rag",
        description="Change Tracker UI plus ask/search over the local Chroma index.",
        version="0.1.0",
        lifespan=lifespan,
    )

    @app.middleware("http")
    async def no_cache_site_assets(request: Request, call_next):
        """Avoid sticky browser cache of library.json / index.html after rebuilds."""
        response = await call_next(request)
        path = request.url.path
        if path == "/" or path.endswith(".html") or path.startswith("/data/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    password = _site_password()
    if password:

        # Registered after the cache middleware, so it wraps it and runs
        # first. Nothing is exempt, /health included: this is the app's only
        # access control, and every question it answers spends tokens.
        @app.middleware("http")
        async def require_password(request: Request, call_next):
            if not _password_ok(request.headers.get("authorization"), password):
                return JSONResponse(
                    {"detail": "Not authenticated"},
                    status_code=401,
                    headers={"WWW-Authenticate": 'Basic realm="Change Tracker"'},
                )
            return await call_next(request)

    @app.get("/health")
    def health(request: Request):
        index = getattr(request.app.state, "index", None)
        error = getattr(request.app.state, "index_error", None)
        site_dir = Path(getattr(request.app.state, "site_dir", _site_dir()))
        payload = {
            "status": "ok" if index is not None else "degraded",
            "index_dir": getattr(request.app.state, "index_dir", None),
            "site_dir": str(site_dir),
            "tracker_documents": [
                item.get("id") for item in load_library(site_dir / "data")
            ],
        }
        if index is None:
            payload["error"] = error or "Index is not loaded."
            return payload
        payload.update(
            {
                "generation": index.manifest.get("generation")
                or Path(index.directory).name,
                "chunks": index.manifest.get("chunks"),
                "documents": index.manifest.get("documents"),
                "embedding_model": index.manifest.get("embedding_model"),
            }
        )
        return payload

    @app.post("/v1/search")
    def search_endpoint(body: SearchRequest, index: Index = Depends(get_index)):
        started = time.perf_counter()
        try:
            models = _chat_models(body.provider)
            file_ids, where = scope_for_question(
                body.question, resolve_files(index.db, body.files)
            )
            sources = Retriever(index, models).search(
                body.question, file_ids=file_ids, where=where, top_k=body.top_k
            )
        except RagError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        return {
            "question": body.question,
            "sources": [_public_source(source) for source in sources],
            "elapsed_seconds": round(time.perf_counter() - started, 3),
        }

    @app.post("/v1/ask")
    def ask_endpoint(body: AskRequest, index: Index = Depends(get_index)):
        started = time.perf_counter()
        try:
            models = _chat_models(body.provider)
            result = ask(
                index,
                models,
                body.question,
                file_ids=resolve_files(index.db, body.files),
            )
        except RagError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        return {
            "question": body.question,
            "answer": result.get("answer") or "",
            "supported": bool(result.get("supported")),
            "corpus": "index",
            "chat_model": result.get("chat_model"),
            "chat_provider": result.get("chat_provider"),
            "embedding_model": result.get("embedding_model"),
            "sources": [
                _public_source(source) for source in (result.get("sources") or [])
            ],
            "elapsed_seconds": round(time.perf_counter() - started, 3),
        }

    @app.post("/api/ask")
    def site_ask_endpoint(body: SiteAskRequest, request: Request):
        """Ask used by the Change Tracker UI.

        ``corpus=tracker`` searches ``site/data/<document_id>`` sections.
        ``corpus=index`` searches the Chroma PDF index (BHINs, etc.).
        ``corpus=auto`` picks tracker when the open document has history.json.
        """
        started = time.perf_counter()
        site_data = Path(request.app.state.site_data)
        corpus = resolve_corpus(
            body.corpus, body.document_id, site_data, question=body.question
        )
        models = _chat_models(body.provider)
        try:
            if corpus == "tracker":
                result = ask_document(
                    site_data,
                    models,
                    body.question,
                    document_id=body.document_id,
                    cache_dir=Path(request.app.state.index_dir),
                )
            else:
                index = get_index(request)
                result = ask(
                    index,
                    models,
                    body.question,
                    file_ids=resolve_files(index.db, body.files),
                )
        except HTTPException:
            raise
        except RagError as exc:
            # UI reads payload.error (same shape as the old site server).
            return JSONResponse(
                {
                    "error": str(exc),
                    "corpus": corpus,
                    "elapsed_seconds": round(time.perf_counter() - started, 3),
                },
                status_code=400,
            )
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

        return {
            "answer": result.get("answer") or "",
            "supported": bool(result.get("supported")),
            "corpus": corpus,
            "chat_model": result.get("chat_model"),
            "chat_provider": result.get("chat_provider"),
            "embedding_model": result.get("embedding_model"),
            "sources": [
                _public_source(source) for source in (result.get("sources") or [])
            ],
            "elapsed_seconds": round(time.perf_counter() - started, 3),
        }

    bhin_files = _bhin_files_dir()
    if bhin_files.is_dir():
        bhin_root = bhin_files.resolve()

        # Before the site catch-all so /files/bhin/<pdf> resolves to data/bhin.
        # A route rather than StaticFiles: the data directory also holds the
        # scraper's catalog, logs and cached page text, and only the notices
        # themselves are meant to be served.
        @app.get("/files/bhin/{filename:path}")
        def bhin_file(filename: str):
            if not filename.lower().endswith(".pdf"):
                raise HTTPException(status_code=404, detail="Not found")
            path = (bhin_root / filename).resolve()
            if path.parent != bhin_root or not path.is_file():
                raise HTTPException(status_code=404, detail="Not found")
            return FileResponse(path, media_type="application/pdf")

    site_dir = _site_dir()
    if site_dir.is_dir():
        index_html = site_dir / "index.html"

        @app.get("/")
        def site_root():
            if not index_html.is_file():
                raise HTTPException(status_code=404, detail="site/index.html missing")
            return FileResponse(
                index_html,
                headers={"Cache-Control": "no-store"},
            )

        # Registered last so /health, /api/*, /v1/*, /files/bhin, /docs win.
        app.mount(
            "/",
            StaticFiles(directory=site_dir, html=False),
            name="site",
        )

    return app


app = create_app()


def main(*, default_port: int = 8080) -> None:
    import uvicorn

    host = os.environ.get("HOST", "127.0.0.1").strip() or "127.0.0.1"
    port = int(os.environ.get("PORT", str(default_port)))
    if host not in LOOPBACK_HOSTS and not _site_password():
        raise SystemExit(
            f"HOST={host} serves the network but SITE_PASSWORD is unset. Every "
            "question answered spends Anthropic tokens, so refusing to start "
            "unprotected. Set SITE_PASSWORD in .env, or bind HOST=127.0.0.1."
        )
    uvicorn.run(
        "document_rag.api:app",
        host=host,
        port=port,
        reload=os.environ.get("RELOAD", "").strip() in {"1", "true", "yes"},
    )


if __name__ == "__main__":
    main()
