"""Retrieval helpers used to fix quality-pass failures."""

from langchain_core.documents import Document

from document_rag.retrieve import (
    attachment_candidates,
    boost_recency,
    looks_like_letterhead,
    select_documents,
    wants_attachments,
    wants_newest,
)


def _doc(filename, page, text, chunk="c1", document_id=None, version_date="20230101"):
    return Document(
        id=chunk,
        page_content=f"title: x\n{text}",
        metadata={
            "chunk_id": chunk,
            "document_id": document_id or filename,
            "filename": filename,
            "page": page,
            "start_char": 0,
            "end_char": len(text),
            "version_date": version_date,
            "title": filename,
            "kind": "content",
            "is_latest": 1,
        },
    )


def test_question_intent_helpers():
    assert wants_newest("under the newest BHIN on this topic?")
    assert not wants_newest("What are current provider directory requirements?")
    assert wants_attachments("Where are LOC requirements documented?")
    assert wants_attachments("Where is the enclosure with regional rates?")
    assert not wants_attachments(
        "What is DHCS's current behavioral health cost rate policy?"
    )


def test_boost_recency_moves_newest_notice_first():
    older = _doc("BHIN-23-054-V.23.54.0-20231009.pdf", 2, "old reporting", "a", version_date="20231009")
    newer = _doc("BHIN-26-007-V.26.7.0-20260209.pdf", 1, "new reporting", "b", version_date="20260209")
    enclosure = _doc(
        "BHIN-26-029-enclosure-2-mhp-V.26.29.0-20260821.pdf",
        1,
        "unrelated handbook",
        "e",
        version_date="20260821",
    )
    boosted = boost_recency([enclosure, older, newer])
    assert boosted[0].metadata["filename"].startswith("BHIN-26-007")
    assert not boosted[0].metadata["filename"].startswith("BHIN-26-029")


def test_letterhead_deferred_when_body_chunk_exists():
    letter = _doc(
        "BHIN-26-007-V.26.7.0-20260209.pdf",
        1,
        "California Department of Health Care Services\nTO: Counties",
        "h",
        document_id="26-007",
        version_date="20260209",
    )
    body = _doc(
        "BHIN-26-007-V.26.7.0-20260209.pdf",
        2,
        "POLICY: facilities shall submit a telephonic report within one working day",
        "b",
        document_id="26-007",
        version_date="20260209",
    )
    assert looks_like_letterhead(letter)
    assert not looks_like_letterhead(body)
    selected = select_documents([letter, body], top_k=1)
    assert selected[0]["page"] == 2


def test_attachment_candidates_pull_exhibits_for_notice():
    letter = _doc(
        "BHIN-21-001-V.21.1.0-20210820.pdf",
        4,
        "see Exhibit A for level of care",
        "l",
        document_id="letter",
    )
    exhibit = _doc(
        "BHIN-21-001-bhin-21-001-exhibit-a-V.21.1.0-20210820.pdf",
        1,
        "DHCS level of care designation requirements",
        "e",
        document_id="exhibit",
    )
    other = _doc(
        "BHIN-22-040-V.22.40.0-20220727.pdf",
        1,
        "peer support",
        "o",
        document_id="other",
    )
    picked = attachment_candidates(
        "Where are level of care designation requirements documented?",
        [letter],
        [letter, exhibit, other],
    )
    assert any("exhibit" in (doc.metadata["filename"]) for doc in picked)
