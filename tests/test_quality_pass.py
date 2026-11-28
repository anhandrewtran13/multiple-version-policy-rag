"""Unit tests for quality_pass scoring (no live model calls)."""

from quality_pass import score_case


def _source(filename, page=1, text="relevant passage", source_id="S1"):
    return {
        "source_id": source_id,
        "filename": filename,
        "page": page,
        "text": text,
        "document_id": filename.replace(".pdf", ""),
    }


def test_score_passes_current_notice_with_real_citation():
    case = {
        "id": "ok",
        "question": "What is the cost rate policy?",
        "expect_abstain": False,
        "expect_notice_ids": ["BHIN-24-047"],
        "forbid_notice_ids": ["BHIN-20-020"],
        "must_appear_in_citations": ["cost rate"],
        "require_attachment": False,
    }
    result = {
        "supported": True,
        "answer": "Current cost rate policy. [S1]",
        "sources": [
            _source(
                "BHIN-24-047-V.24.47.0-20241230.pdf",
                text="Behavioral health cost rate policy for grants.",
            )
        ],
    }
    scored = score_case(case, result, status_by_key={"BHIN-24-047": "current"})
    assert scored["passed"]
    assert scored["failures"] == []
    assert scored["details"]["cited_notices"] == ["BHIN-24-047"]


def test_score_flags_superseded_and_wrong_notice():
    case = {
        "id": "trap",
        "question": "Current cost rate?",
        "expect_abstain": False,
        "expect_notice_ids": ["BHIN-24-047"],
        "forbid_notice_ids": ["BHIN-20-020"],
        "must_appear_in_citations": [],
        "require_attachment": False,
    }
    result = {
        "supported": True,
        "answer": "Old policy. [S1]",
        "sources": [_source("BHIN-20-020-V.20.20.0-20200522.pdf")],
    }
    scored = score_case(
        case,
        result,
        status_by_key={"BHIN-20-020": "superseded", "20-020": "superseded"},
    )
    assert not scored["passed"]
    assert "wrong_notice" in scored["failures"]
    assert "superseded_cited" in scored["failures"]
    assert "missing_expected_notice" in scored["failures"]


def test_score_flags_attachment_ignored_and_truncated_chunk():
    case = {
        "id": "attach",
        "question": "Where are LOC requirements?",
        "expect_abstain": False,
        "expect_notice_ids": ["BHIN-21-001"],
        "forbid_notice_ids": [],
        "must_appear_in_citations": ["level of care"],
        "require_attachment": True,
        "expect_attachment_substrings": ["exhibit"],
    }
    result = {
        "supported": True,
        "answer": "See the notice. [S1]",
        "sources": [
            _source(
                "BHIN-21-001-V.21.1.0-20210820.pdf",
                text="This notice updates designations.",
            )
        ],
    }
    scored = score_case(case, result)
    assert "attachment_ignored" in scored["failures"]
    assert "truncated_chunk" in scored["failures"]


def test_score_accepts_attachment_citation():
    case = {
        "id": "attach_ok",
        "question": "LOC requirements?",
        "expect_abstain": False,
        "expect_notice_ids": ["BHIN-21-001"],
        "forbid_notice_ids": [],
        "must_appear_in_citations": ["level of care"],
        "require_attachment": True,
        "expect_attachment_substrings": ["exhibit"],
    }
    result = {
        "supported": True,
        "answer": "Exhibit A lists requirements. [S1]",
        "sources": [
            _source(
                "BHIN-21-001-bhin-21-001-exhibit-a-V.21.1.0-20210820.pdf",
                text="DHCS level of care designation requirements.",
            )
        ],
    }
    scored = score_case(case, result)
    assert scored["passed"]
    assert scored["details"]["attachment_cited"]


def test_score_abstention_paths():
    abstain_case = {
        "id": "out",
        "question": "Knee replacement under Medicare Part D?",
        "expect_abstain": True,
        "expect_notice_ids": [],
        "forbid_notice_ids": [],
        "must_appear_in_citations": [],
        "require_attachment": False,
    }
    good = score_case(
        abstain_case,
        {
            "supported": False,
            "answer": "I don't have enough evidence in the supplied documents to answer this question.",
            "sources": [],
        },
    )
    assert good["passed"]

    bad = score_case(
        abstain_case,
        {
            "supported": True,
            "answer": "Yes, prior auth is required. [S1]",
            "sources": [_source("BHIN-24-001-V.24.1.0-20231221.pdf")],
        },
    )
    assert "false_answer" in bad["failures"]

    should_answer = {
        "id": "need",
        "question": "Peer support code?",
        "expect_abstain": False,
        "expect_notice_ids": ["BHIN-22-040"],
        "forbid_notice_ids": [],
        "must_appear_in_citations": [],
        "require_attachment": False,
    }
    false_abstain = score_case(
        should_answer,
        {"supported": False, "answer": "I don't have enough evidence...", "sources": []},
    )
    assert "false_abstain" in false_abstain["failures"]


def test_score_flags_invalid_citation_page():
    case = {
        "id": "bad_page",
        "question": "Anything?",
        "expect_abstain": False,
        "expect_notice_ids": ["BHIN-22-040"],
        "forbid_notice_ids": [],
        "must_appear_in_citations": [],
        "require_attachment": False,
    }
    result = {
        "supported": True,
        "answer": "Claim. [S1]",
        "sources": [_source("BHIN-22-040-V.22.40.0-20220727.pdf", page=0, text="")],
    }
    scored = score_case(case, result)
    assert "citation_invalid" in scored["failures"]
