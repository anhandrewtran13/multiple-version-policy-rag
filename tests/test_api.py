"""HTTP API for Chroma ask/search — no live model or index required."""

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from document_rag import api
from document_rag.config import RagError


@pytest.fixture
def client(monkeypatch, tmp_path):
    fake_index = SimpleNamespace(
        manifest={
            "chunks": 12,
            "documents": 3,
            "embedding_model": "embeddinggemma:300m",
            "generation": "build-test",
        },
        directory="index/build-test",
        db=object(),
        close=lambda: None,
    )
    site = tmp_path / "site"
    (site / "data").mkdir(parents=True)
    (site / "index.html").write_text("<html>tracker</html>\n", encoding="utf-8")
    (site / "data" / "library.json").write_text(
        '{"documents":[{"id":"bhin-26-023","label":"BHIN-26-023"}]}',
        encoding="utf-8",
    )
    manual = site / "data" / "bhin-26-023"
    manual.mkdir()
    (manual / "history.json").write_text(
        '{"versions":["BHIN-26-015","BHIN-26-023"],"texts":["body"],"sections":[]}',
        encoding="utf-8",
    )

    @api.asynccontextmanager
    async def fake_lifespan(app):
        app.state.index = fake_index
        app.state.index_dir = str(tmp_path / "index")
        app.state.index_error = None
        app.state.site_dir = site
        app.state.site_data = site / "data"
        yield

    monkeypatch.setattr(api, "lifespan", fake_lifespan)
    monkeypatch.setattr(api, "_site_dir", lambda: site)
    app = api.create_app()
    with TestClient(app) as test_client:
        yield test_client, fake_index


def test_health_ok(client):
    test_client, _ = client
    response = test_client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["chunks"] == 12
    assert body["documents"] == 3


def test_search_returns_sources(client, monkeypatch):
    test_client, fake_index = client

    monkeypatch.setattr(api, "resolve_files", lambda db, files: ["doc-1"])
    monkeypatch.setattr(
        api, "scope_for_question", lambda question, file_ids: (file_ids, {"kind": "content"})
    )

    class FakeRetriever:
        def __init__(self, index, models):
            self.index, self.models = index, models

        def search(self, question, *, file_ids=None, where=None, top_k=6):
            assert question == "What is the fee?"
            assert file_ids == ["doc-1"]
            assert top_k == 4
            return [
                {
                    "source_id": "S1",
                    "title": "BHIN-26-004",
                    "filename": "BHIN-26-004-V.26.4.0-20260209.pdf",
                    "family": "BHIN-26-004",
                    "version": "26.4.0",
                    "version_date": "20260209",
                    "section_id": "",
                    "page": 2,
                    "text": "Fees increase fifteen percent.",
                    "rank": 1,
                    "kind": "content",
                    "is_latest": 1,
                    "start_char": 0,
                    "end_char": 10,
                    "chunk_id": "c1",
                    "document_id": "doc-1",
                }
            ]

    monkeypatch.setattr(api, "Retriever", FakeRetriever)
    monkeypatch.setattr(api, "_chat_models", lambda provider: object())

    response = test_client.post(
        "/v1/search",
        json={"question": "What is the fee?", "top_k": 4, "files": ["BHIN-26-004"]},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["question"] == "What is the fee?"
    assert len(body["sources"]) == 1
    assert body["sources"][0]["source_id"] == "S1"
    assert body["sources"][0]["text"].startswith("Fees increase")
    assert "start_char" not in body["sources"][0]
    assert "elapsed_seconds" in body


def test_ask_returns_answer(client, monkeypatch):
    test_client, _ = client
    monkeypatch.setattr(api, "resolve_files", lambda db, files: None)

    def fake_ask(index, models, question, *, file_ids=None):
        return {
            "answer": "Fees increase 15%. [S1]",
            "supported": True,
            "chat_model": "claude-opus-5-5",
            "chat_provider": "anthropic",
            "embedding_model": "embeddinggemma:300m",
            "sources": [
                {
                    "source_id": "S1",
                    "title": "BHIN-26-004",
                    "filename": "BHIN-26-004-V.26.4.0-20260209.pdf",
                    "page": 2,
                    "text": "fifteen percent",
                    "version": "26.4.0",
                }
            ],
        }

    monkeypatch.setattr(api, "ask", fake_ask)
    monkeypatch.setattr(api, "_chat_models", lambda provider: object())

    response = test_client.post(
        "/v1/ask", json={"question": "What is the current fee increase?"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["supported"] is True
    assert "15%" in body["answer"]
    assert body["sources"][0]["source_id"] == "S1"


def test_ask_maps_rag_error(client, monkeypatch):
    test_client, _ = client
    monkeypatch.setattr(api, "resolve_files", lambda db, files: None)
    monkeypatch.setattr(api, "_chat_models", lambda provider: object())

    def boom(*args, **kwargs):
        raise RagError("No indexed text matches the selected files.")

    monkeypatch.setattr(api, "ask", boom)
    response = test_client.post("/v1/ask", json={"question": "x", "files": ["missing"]})
    assert response.status_code == 400
    assert "No indexed text" in response.json()["detail"]


def test_empty_question_rejected(client):
    test_client, _ = client
    response = test_client.post("/v1/search", json={"question": "   "})
    assert response.status_code == 422


def test_site_root_serves_index(client):
    test_client, _ = client
    response = test_client.get("/")
    assert response.status_code == 200
    assert b"tracker" in response.content


def test_api_ask_routes_to_index(client, monkeypatch):
    test_client, _ = client
    monkeypatch.setattr(api, "resolve_files", lambda db, files: None)

    def fake_ask(index, models, question, *, file_ids=None):
        return {
            "answer": "Service Function 01. [S1]",
            "supported": True,
            "chat_model": "claude-opus-5-5",
            "chat_provider": "anthropic",
            "embedding_model": "embeddinggemma:300m",
            "sources": [
                {
                    "source_id": "S1",
                    "title": "BHIN-22-040",
                    "filename": "BHIN-22-040.pdf",
                    "page": 2,
                    "text": "Mode 15, Service Function 01",
                    "version": "22.40.0",
                }
            ],
        }

    monkeypatch.setattr(api, "ask", fake_ask)
    monkeypatch.setattr(api, "_chat_models", lambda provider: object())

    response = test_client.post(
        "/api/ask",
        json={
            "question": "peer support SFC?",
            "corpus": "index",
            "document_id": "bhin-26-023",
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["corpus"] == "index"
    assert "Service Function 01" in body["answer"]
    assert body["sources"][0]["filename"] == "BHIN-22-040.pdf"


def test_api_ask_routes_to_tracker(client, monkeypatch):
    test_client, _ = client

    def fake_ask_document(data_dir, models, question, document_id=None, cache_dir=None):
        assert document_id == "bhin-26-023"
        return {
            "answer": "From the chain. [S1]",
            "supported": True,
            "chat_model": "claude-opus-5-5",
            "chat_provider": "anthropic",
            "embedding_model": "embeddinggemma:300m",
            "sources": [
                {
                    "source_id": "S1",
                    "title": "POLICY",
                    "document_id": "bhin-26-023",
                    "version": "BHIN-26-023",
                    "section_id": "POLICY",
                    "page": 2,
                    "text": "Plans must certify",
                    "href": "#bhin-26-023/BHIN-26-015~BHIN-26-023~POLICY",
                }
            ],
        }

    monkeypatch.setattr(api, "ask_document", fake_ask_document)
    monkeypatch.setattr(api, "_chat_models", lambda provider: object())

    response = test_client.post(
        "/api/ask",
        json={
            "question": "What must plans certify?",
            "corpus": "auto",
            "document_id": "bhin-26-023",
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["corpus"] == "tracker"
    assert body["sources"][0]["href"].startswith("#bhin-26-023")


def test_bhin_files_serves_notices_but_nothing_else(tmp_path, monkeypatch):
    """The data directory also holds the scraper's catalog, logs and cache."""
    files = tmp_path / "bhin"
    (files / "cache").mkdir(parents=True)
    (files / "BHIN-26-004-V.26.4.0-20260209.pdf").write_bytes(b"%PDF-1.7\n")
    (files / "download.log").write_text("fetched ...", encoding="utf-8")
    (files / "catalog.json").write_text("{}", encoding="utf-8")
    (files / "cache" / "page1.txt").write_text("cached", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("not for serving", encoding="utf-8")
    monkeypatch.setattr(api, "_bhin_files_dir", lambda: files)

    with TestClient(api.create_app()) as client:
        ok = client.get("/files/bhin/BHIN-26-004-V.26.4.0-20260209.pdf")
        assert ok.status_code == 200
        assert ok.headers["content-type"] == "application/pdf"
        for blocked in [
            "download.log",
            "catalog.json",
            "cache/page1.txt",
            "../secret.txt",
            "../../etc/hosts",
        ]:
            assert client.get(f"/files/bhin/{blocked}").status_code == 404, blocked


def test_the_caller_cannot_choose_the_model(client, monkeypatch):
    """Every ask spends the server's own API key, so the model is not a request field."""
    seen = {}

    def fake_chat_models(provider=None):
        seen["provider"] = provider
        return SimpleNamespace(chat_model="configured-model", provider="anthropic")

    monkeypatch.setattr(api, "_chat_models", fake_chat_models)
    def fake_ask_document(data_dir, models, question, **kwargs):
        return {
            "answer": "ok",
            "supported": True,
            "sources": [],
            "chat_model": models.chat_model,
        }

    monkeypatch.setattr(api, "ask_document", fake_ask_document)
    test_client, _ = client
    response = test_client.post(
        "/api/ask",
        json={
            "question": "What is the fee?",
            "document_id": "bhin-26-023",
            "corpus": "tracker",
            "model": "some-expensive-model",
        },
    )
    assert response.status_code == 200
    assert response.json()["chat_model"] == "configured-model"
    # The field is gone from the schema, so a caller that sends one is ignored.
    assert "model" not in api.SiteAskRequest.model_fields
    assert "model" not in api.AskRequest.model_fields


def test_resolve_corpus_auto():
    from pathlib import Path

    site = Path("/tmp/does-not-exist-site-data")
    assert api.resolve_corpus("index", "bhin-26-023", site) == "index"
    assert api.resolve_corpus("tracker", None, site) == "tracker"


def test_change_questions_use_the_tracker_even_when_the_index_is_asked(tmp_path):
    """The index holds change notes only after document-rag diff, which BHINs never run."""
    site_data = tmp_path / "data"
    (site_data / "bhin-26-023").mkdir(parents=True)
    (site_data / "bhin-26-023" / "history.json").write_text("{}", encoding="utf-8")

    assert (
        api.resolve_corpus(
            "index", "bhin-26-023", site_data,
            question="What changed between BHIN 26-015 and BHIN 26-023?",
        )
        == "tracker"
    )
    # A content question still goes where it was asked.
    assert (
        api.resolve_corpus(
            "index", "bhin-26-023", site_data, question="What is the fee?"
        )
        == "index"
    )
    # With no tracker data there is nowhere else to send it.
    assert (
        api.resolve_corpus(
            "index", "bhin-26-023", tmp_path / "empty", question="What changed?"
        )
        == "index"
    )


def test_api_ask_rejects_a_document_id_outside_site_data(client):
    test_client, _ = client
    for escape in ["/etc", "../../../../etc", "../bhin-26-023"]:
        response = test_client.post(
            "/api/ask",
            json={
                "question": "What does this require?",
                "document_id": escape,
                "corpus": "tracker",
            },
        )
        assert response.status_code == 400, escape
        assert "document id" in response.json()["error"].casefold()


def test_no_password_leaves_the_app_open(client):
    """The default stays open so localhost development is unaffected."""
    test_client, _ = client
    assert test_client.get("/health").status_code == 200


def test_password_gates_every_route(monkeypatch, tmp_path):
    monkeypatch.setenv("SITE_PASSWORD", "shared-secret")

    @api.asynccontextmanager
    async def fake_lifespan(app):
        app.state.index = None
        app.state.index_error = "not loaded"
        app.state.site_dir = tmp_path
        app.state.site_data = tmp_path
        yield

    monkeypatch.setattr(api, "lifespan", fake_lifespan)
    monkeypatch.setattr(api, "_site_dir", lambda: tmp_path)

    with TestClient(api.create_app()) as test_client:
        unauthenticated = test_client.get("/health")
        assert unauthenticated.status_code == 401
        # Without this header a browser shows an error page, not a prompt.
        assert unauthenticated.headers["www-authenticate"].startswith("Basic ")

        assert test_client.get("/health", auth=("anyone", "shared-secret")).status_code == 200
        assert test_client.get("/health", auth=("anyone", "wrong")).status_code == 401
        assert test_client.post("/v1/ask", json={"question": "hi"}).status_code == 401


def test_password_header_parsing():
    import base64

    def header(raw: str) -> str:
        return "Basic " + base64.b64encode(raw.encode()).decode()

    assert api._password_ok(header("user:secret"), "secret")
    assert api._password_ok(header(":secret"), "secret")
    # A colon in the password survives the split on the first one.
    assert api._password_ok(header("user:se:cret"), "se:cret")
    assert not api._password_ok(header("user:secret"), "other")
    assert not api._password_ok(None, "secret")
    assert not api._password_ok("Bearer secret", "secret")
    assert not api._password_ok("Basic not-base64!", "secret")
    assert not api._password_ok("Basic " + base64.b64encode(b"\xff\xfe").decode(), "secret")


def test_refuses_to_serve_the_network_without_a_password(monkeypatch):
    monkeypatch.delenv("SITE_PASSWORD", raising=False)
    monkeypatch.setenv("HOST", "0.0.0.0")
    with pytest.raises(SystemExit) as caught:
        api.main()
    assert "SITE_PASSWORD" in str(caught.value)


def test_loopback_needs_no_password(monkeypatch):
    monkeypatch.delenv("SITE_PASSWORD", raising=False)
    monkeypatch.setenv("HOST", "127.0.0.1")
    started = {}
    monkeypatch.setitem(
        __import__("sys").modules,
        "uvicorn",
        type("FakeUvicorn", (), {"run": staticmethod(lambda *a, **k: started.update(k))}),
    )
    api.main()
    assert started["host"] == "127.0.0.1"
