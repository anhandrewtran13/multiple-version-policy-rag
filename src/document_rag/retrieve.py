"""Hybrid retrieval over Chroma and a BM25 retriever."""

import re

from langchain_classic.retrievers import EnsembleRetriever
from langchain_community.retrievers import BM25Retriever
from langsmith import tracing_context

from document_rag.config import RagError
from document_rag.versions import bhin_notice_id, is_change_question

ATTACHMENT_NAME = re.compile(
    r"(enclosure|exhibit|attachment|appendix)", re.IGNORECASE
)
ATTACHMENT_QUESTION = re.compile(
    r"\b(enclosure|exhibit|attachment|appendix|form|criteria|documented|where)\b",
    re.IGNORECASE,
)
NEWEST_QUESTION = re.compile(
    r"\b(newest|latest|most recent)\b", re.IGNORECASE
)
PRIMARY_BHIN = re.compile(
    r"^BHIN-\d{2}-\d{2,3}[ER]?-V\.\d+\.\d+\.\d+-", re.IGNORECASE
)


def lexical_tokens(text):
    return re.findall(r"\w+", text.casefold())


def source_record(document):
    text = document.page_content
    if "\n" in text:
        text = text.split("\n", 1)[1]
    return {
        **document.metadata,
        "id": document.metadata["chunk_id"],
        "text": text,
    }


def overlaps(left, right):
    if left["id"] == right["id"]:
        return True
    if left["document_id"] != right["document_id"] or left["page"] != right["page"]:
        return False
    intersection = max(
        0,
        min(left["end_char"], right["end_char"])
        - max(left["start_char"], right["start_char"]),
    )
    smaller = min(
        left["end_char"] - left["start_char"], right["end_char"] - right["start_char"]
    )
    return smaller > 0 and intersection > 0.5 * smaller


def is_attachment_filename(filename):
    return bool(ATTACHMENT_NAME.search(filename or ""))


def is_primary_bhin_filename(filename):
    name = filename or ""
    return bool(PRIMARY_BHIN.match(name)) and not is_attachment_filename(name)


def wants_attachments(question):
    return bool(ATTACHMENT_QUESTION.search(question or ""))


def wants_newest(question):
    return bool(NEWEST_QUESTION.search(question or ""))


def looks_like_letterhead(document):
    """Page-1 agency letterhead / recipient list without operative policy text."""
    meta = document.metadata or {}
    if int(meta.get("page") or 0) != 1:
        return False
    text = document.page_content or ""
    if "\n" in text:
        text = text.split("\n", 1)[1]
    head = text[:400].casefold()
    if not (
        head.startswith("california department")
        or "deputy director" in head
        or "state of california" in head
    ):
        return False
    body_markers = ("policy:", "purpose:", "background:", "shall ", "must ", "require")
    return not any(marker in head for marker in body_markers)


def version_date_value(document):
    raw = str((document.metadata or {}).get("version_date") or "")
    digits = re.sub(r"\D", "", raw)
    if len(digits) >= 8:
        return digits[:8]
    if len(digits) == 6:
        return digits + "01"
    return "00000000"


def boost_recency(documents):
    """Move the newest primary BHIN notice earlier (ignore enclosure dates)."""
    primaries = [
        doc
        for doc in documents
        if is_primary_bhin_filename((doc.metadata or {}).get("filename") or "")
    ]
    if not primaries:
        return documents
    best = max(version_date_value(doc) for doc in primaries)
    if best == "00000000":
        return documents
    newest_ids = {
        (doc.metadata or {}).get("chunk_id")
        for doc in primaries
        if version_date_value(doc) == best
    }
    newest = [
        doc for doc in documents if (doc.metadata or {}).get("chunk_id") in newest_ids
    ]
    older = [
        doc
        for doc in documents
        if (doc.metadata or {}).get("chunk_id") not in newest_ids
    ]
    return newest + older


def _bm25_pick(question, pool, limit):
    if not pool:
        return []
    retriever = BM25Retriever.from_documents(
        pool, k=min(limit, len(pool)), preprocess_func=lexical_tokens
    )
    try:
        return list(retriever.invoke(question))
    except Exception:
        return pool[:limit]


def attachment_candidates(question, ranked, corpus, *, limit=8, top_notices=1):
    """Pull enclosure/exhibit chunks for the top-ranked notice only.

    If that notice has no attachments, return nothing — never backfill with
    enclosures from weaker hits (that drowned cost-rate answers in unrelated PDFs).
    """
    notice_ids = []
    for doc in ranked:
        nid = bhin_notice_id((doc.metadata or {}).get("filename") or "")
        if not nid:
            continue
        key = nid.upper()
        if key not in notice_ids:
            notice_ids.append(key)
        if len(notice_ids) >= top_notices:
            break
    if not notice_ids:
        return []
    allowed = set(notice_ids)
    pool = []
    seen = {doc.metadata.get("chunk_id") for doc in ranked}
    for doc in corpus:
        meta = doc.metadata or {}
        filename = meta.get("filename") or ""
        if not is_attachment_filename(filename):
            continue
        nid = bhin_notice_id(filename)
        if not nid or nid.upper() not in allowed:
            continue
        if meta.get("chunk_id") in seen:
            continue
        pool.append(doc)
    return _bm25_pick(question, pool, limit)


def same_document_expansions(question, ranked, corpus, *, docs=3, per_doc=2):
    """For top hits, pull additional in-document passages (skips letterhead-only evidence)."""
    seen = {(doc.metadata or {}).get("chunk_id") for doc in ranked}
    by_doc = {}
    for doc in corpus:
        doc_id = (doc.metadata or {}).get("document_id")
        chunk_id = (doc.metadata or {}).get("chunk_id")
        if not doc_id or chunk_id in seen:
            continue
        by_doc.setdefault(doc_id, []).append(doc)

    extras = []
    used_docs = set()
    for doc in ranked:
        doc_id = (doc.metadata or {}).get("document_id")
        if not doc_id or doc_id in used_docs or doc_id not in by_doc:
            continue
        used_docs.add(doc_id)
        picks = [
            item
            for item in _bm25_pick(question, by_doc[doc_id], per_doc + 2)
            if not looks_like_letterhead(item)
        ][:per_doc]
        extras.extend(picks)
        if len(used_docs) >= docs:
            break
    return extras


def merge_candidates(ranked, extras, *, promote_extras=False):
    """Merge ranked hits with extras; optionally insert extras near the front."""
    merged = []
    seen = set()

    def add(doc):
        key = (doc.metadata or {}).get("chunk_id") or id(doc)
        if key in seen:
            return
        seen.add(key)
        merged.append(doc)

    if promote_extras and ranked:
        add(ranked[0])
        for doc in extras:
            add(doc)
        for doc in ranked[1:]:
            add(doc)
    else:
        for doc in list(ranked) + list(extras):
            add(doc)
    return merged


def select_documents(documents, top_k):
    """Pick top_k non-overlapping passages, deprioritizing bare letterhead pages."""
    preferred, deferred = [], []
    docs_with_body = {
        (doc.metadata or {}).get("document_id")
        for doc in documents
        if not looks_like_letterhead(doc)
    }
    for doc in documents:
        doc_id = (doc.metadata or {}).get("document_id")
        if looks_like_letterhead(doc) and doc_id in docs_with_body:
            deferred.append(doc)
        else:
            preferred.append(doc)

    selected = []
    for document in preferred + deferred:
        item = source_record(document)
        if not any(overlaps(item, previous) for previous in selected):
            item["source_id"] = f"S{len(selected) + 1}"
            item["rank"] = len(selected) + 1
            selected.append(item)
        if len(selected) == top_k:
            break
    return selected


class Retriever:
    def __init__(self, index, models):
        self.index, self.models = index, models

    def search(self, question, *, file_ids=None, where=None, top_k=6):
        store = self.index.vectorstore(self.models)
        chunks = self.index.documents(file_ids, where)
        if not chunks:
            if is_change_question(question):
                raise RagError(
                    "No change notes are indexed. Ask about an open chain in the "
                    "Change Tracker, or run: document-rag diff"
                )
            if file_ids:
                raise RagError("No indexed text matches the selected files.")
            return []
        ranked = list(self._rank(question, store, chunks))
        if wants_newest(question):
            # Reorder ensemble hits only; do not inject unrelated newer notices.
            ranked = boost_recency(ranked)
        prefer_attachments = wants_attachments(question) or any(
            is_attachment_filename((doc.metadata or {}).get("filename") or "")
            for doc in ranked[:3]
        )
        attach = attachment_candidates(
            question,
            ranked,
            chunks,
            limit=8 if prefer_attachments else 4,
        )
        expansions = same_document_expansions(question, ranked, chunks)
        # Always promote top-notice attachments when present so rate tables /
        # exhibits are not buried under extra letter pages.
        candidates = merge_candidates(ranked, attach, promote_extras=bool(attach))
        candidates = merge_candidates(candidates, expansions)
        return select_documents(candidates, top_k)

    def _rank(self, question, store, documents):
        if not documents:
            return []
        ids = sorted({d.metadata["document_id"] for d in documents})
        semantic = store.as_retriever(
            search_kwargs={
                "k": min(20, len(documents)),
                "filter": {"document_id": {"$in": ids}},
            }
        )
        lexical = BM25Retriever.from_documents(
            documents, k=min(20, len(documents)), preprocess_func=lexical_tokens
        )
        ensemble = EnsembleRetriever(
            retrievers=[semantic, lexical], weights=[0.5, 0.5], c=60, id_key="chunk_id"
        )
        try:
            with tracing_context(enabled=False):
                return ensemble.invoke(question)
        except Exception as exc:
            raise RagError(f"Retrieval failed: {exc}") from exc
