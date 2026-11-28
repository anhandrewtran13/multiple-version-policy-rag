"""Model names, indexing defaults, and local environment loading."""

import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[2] / ".env")

# Deployments point these elsewhere: Ollama in a sidecar rather than on
# localhost, or a different model. EMBED_MODEL is recorded in the index
# manifest, so changing it without re-ingesting fails the check in Index().
CHAT_MODEL = os.environ.get("CHAT_MODEL", "claude-opus-5-5").strip()
HF_CHAT_MODEL = os.environ.get("HF_CHAT_MODEL", "Qwen/Qwen2.5-3B-Instruct").strip()
EMBED_MODEL = os.environ.get("EMBED_MODEL", "embeddinggemma:300m").strip()
OLLAMA_HOST = os.environ.get("OLLAMA_HOST", "http://localhost:11434").strip()
# EmbeddingGemma's context is about 2K tokens. Stay under a 1,900-byte input.
EMBED_INPUT_BYTES = 1900
CHUNK_BYTES = 1400
OVERLAP_BYTES = 250
# Thinking tokens count against max_tokens, so a reply budget tuned for a
# model that did not think now has to cover reasoning as well. Callers keep
# setting the length they want; this is the floor the API request gets.
ANTHROPIC_MAX_TOKENS_FLOOR = 8192
EVIDENCE_CHAR_BUDGET = 80_000
SUMMARY_CHAR_BUDGET = 80_000


class RagError(Exception):
    """An actionable error suitable for display without a traceback."""


def require_env(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise RagError(f"Missing {name}. Set it in document-rag/.env.")
    return value


def configured_provider():
    """Generation backend from CHAT_PROVIDER. Unknown values use the API model."""
    value = os.environ.get("CHAT_PROVIDER", "anthropic").strip().lower()
    if value in {"anthropic", "huggingface"}:
        return value
    return "anthropic"
