"""Run a BHIN ask quality pass and log failure tags.

Checks for each golden question:
  - right current notice (not superseded / not a forbidden predecessor)
  - citations point to a real page/passage
  - abstention when the corpus cannot support the answer
  - attachment retrieval when the fact lives in an enclosure/exhibit

Usage:
  uv run python quality_pass.py
  uv run python quality_pass.py --case q07_regional_rates_enclosure
  uv run python quality_pass.py --questions eval/bhin_quality_questions.json
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from document_rag.answer import INSUFFICIENT, ask
from document_rag.config import RagError, configured_provider
from document_rag.index import Index
from document_rag.models import ApiModels
from document_rag.versions import bhin_notice_id, load_bhin_supersession_status

ROOT = Path(__file__).resolve().parent
DEFAULT_QUESTIONS = ROOT / "eval" / "bhin_quality_questions.json"
DEFAULT_OUT_DIR = ROOT / "eval" / "results"
CATALOG_ID = re.compile(r"^BHIN-(\d{2}-\d{2,3}[ER]?)$", re.IGNORECASE)
ATTACHMENT_HINT = re.compile(
    r"(enclosure|exhibit|attachment|appendix)", re.IGNORECASE
)


def normalize_notice_id(value: str | None) -> str | None:
    if not value:
        return None
    text = str(value).strip().upper()
    if text.startswith("BHIN-"):
        return text
    if re.fullmatch(r"\d{2}-\d{2,3}[ER]?", text):
        return f"BHIN-{text}"
    match = CATALOG_ID.match(text)
    return match.group(0).upper() if match else None


def notice_id_from_filename(filename: str) -> str | None:
    nid = bhin_notice_id(filename or "")
    return f"BHIN-{nid}" if nid else None


def is_attachment_filename(filename: str, substrings: list[str] | None = None) -> bool:
    name = filename or ""
    if substrings:
        lower = name.lower()
        if any(token.lower() in lower for token in substrings):
            return True
    return bool(ATTACHMENT_HINT.search(name))


def load_cases(path: Path) -> list[dict]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    cases = payload.get("cases")
    if not isinstance(cases, list) or not cases:
        raise SystemExit(f"No cases found in {path}")
    return cases


def score_case(
    case: dict,
    result: dict,
    *,
    status_by_key: dict[str, str] | None = None,
) -> dict:
    """Score one ask() result against a golden case. Pure / no I/O."""
    status_by_key = status_by_key or {}
    expect_abstain = bool(case.get("expect_abstain"))
    expect_notices = {
        normalize_notice_id(item)
        for item in case.get("expect_notice_ids") or []
        if normalize_notice_id(item)
    }
    forbid_notices = {
        normalize_notice_id(item)
        for item in case.get("forbid_notice_ids") or []
        if normalize_notice_id(item)
    }
    must_appear = [str(item).lower() for item in case.get("must_appear_in_citations") or []]
    require_attachment = bool(case.get("require_attachment"))
    attachment_substrings = list(case.get("expect_attachment_substrings") or [])

    supported = bool(result.get("supported"))
    answer = (result.get("answer") or "").strip()
    sources = list(result.get("sources") or [])
    failures: list[str] = []
    details: dict = {
        "cited_notices": [],
        "cited_filenames": [],
        "cited_pages": [],
        "attachment_cited": False,
        "superseded_citations": [],
    }

    abstained = (not supported) or answer == INSUFFICIENT or not sources
    if expect_abstain:
        if not abstained:
            failures.append("false_answer")
        return _pack(case, result, failures, details, abstained=abstained)

    if abstained:
        failures.append("false_abstain")
        return _pack(case, result, failures, details, abstained=abstained)

    cited_notices: set[str] = set()
    citation_texts: list[str] = []
    attachment_cited = False

    for source in sources:
        filename = source.get("filename") or ""
        page = source.get("page")
        text = source.get("text") or ""
        notice = notice_id_from_filename(filename) or normalize_notice_id(
            source.get("document_id")
        )
        details["cited_filenames"].append(filename)
        details["cited_pages"].append(page)
        if notice:
            cited_notices.add(notice)
            details["cited_notices"].append(notice)

        if page is None or not isinstance(page, int) or page < 1 or not str(text).strip():
            failures.append("citation_invalid")

        status = (
            status_by_key.get(notice or "")
            or status_by_key.get((notice or "").removeprefix("BHIN-"))
            or status_by_key.get(filename)
        )
        if status == "superseded" or (notice and notice in forbid_notices):
            failures.append("superseded_cited")
            details["superseded_citations"].append(
                {"notice": notice, "filename": filename, "status": status or "forbidden"}
            )

        if notice and expect_notices and notice not in expect_notices and notice not in forbid_notices:
            # Cited an unexpected notice family; only tag wrong_notice when none of
            # the expected notices appear at all (checked below) or when forbidden.
            pass

        if is_attachment_filename(filename, attachment_substrings):
            attachment_cited = True

        citation_texts.append(str(text).lower())

    details["cited_notices"] = sorted(set(details["cited_notices"]))
    details["attachment_cited"] = attachment_cited

    if expect_notices and not (cited_notices & expect_notices):
        failures.append("missing_expected_notice")
        if cited_notices:
            failures.append("wrong_notice")

    if cited_notices & forbid_notices:
        failures.append("wrong_notice")

    combined = "\n".join(citation_texts)
    for needle in must_appear:
        if needle and needle not in combined:
            failures.append("truncated_chunk")
            break

    if require_attachment and not attachment_cited:
        failures.append("attachment_ignored")

    # Deduplicate while preserving order
    failures = list(dict.fromkeys(failures))
    return _pack(case, result, failures, details, abstained=abstained)


def _pack(case, result, failures, details, *, abstained):
    return {
        "id": case.get("id"),
        "question": case.get("question"),
        "passed": not failures,
        "failures": failures,
        "expect_abstain": bool(case.get("expect_abstain")),
        "abstained": abstained,
        "supported": bool(result.get("supported")),
        "answer": result.get("answer"),
        "notes": case.get("notes") or "",
        "details": details,
        "sources": [
            {
                "source_id": source.get("source_id"),
                "filename": source.get("filename"),
                "page": source.get("page"),
                "notice_id": notice_id_from_filename(source.get("filename") or ""),
                "text_preview": (source.get("text") or "")[:240],
            }
            for source in (result.get("sources") or [])
        ],
        "retrieved_filenames": [
            source.get("filename")
            for source in (result.get("retrieved_sources") or [])
        ],
    }


def render_summary(rows: list[dict]) -> str:
    passed = sum(1 for row in rows if row["passed"])
    lines = [f"Quality pass: {passed}/{len(rows)} passed", ""]
    for row in rows:
        mark = "PASS" if row["passed"] else "FAIL"
        tags = ",".join(row["failures"]) if row["failures"] else "-"
        cites = ",".join(row["details"].get("cited_notices") or []) or "(none)"
        lines.append(f"[{mark}] {row['id']}: failures={tags}; cited={cites}")
        if row["failures"]:
            lines.append(f"       Q: {row['question']}")
            preview = (row.get("answer") or "").replace("\n", " ")
            lines.append(f"       A: {preview[:160]}")
    return "\n".join(lines)


def run_case(index, models, case: dict, status_by_key: dict[str, str]) -> dict:
    started = time.perf_counter()
    try:
        result = ask(index, models, case["question"])
        scored = score_case(case, result, status_by_key=status_by_key)
        scored["error"] = None
    except (RagError, OSError, ValueError) as exc:
        scored = score_case(
            case,
            {"supported": False, "answer": "", "sources": []},
            status_by_key=status_by_key,
        )
        scored["passed"] = False
        scored["failures"] = list(dict.fromkeys([*scored["failures"], "ask_error"]))
        scored["error"] = str(exc)
        scored["answer"] = ""
    scored["elapsed_seconds"] = round(time.perf_counter() - started, 3)
    return scored


def parser():
    root = argparse.ArgumentParser(description="BHIN ask quality pass")
    root.add_argument(
        "--questions",
        type=Path,
        default=DEFAULT_QUESTIONS,
        help="Golden questions JSON",
    )
    root.add_argument("--index-dir", type=Path, default=ROOT / "index")
    root.add_argument("--data-dir", type=Path, default=ROOT / "data" / "bhin")
    root.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    root.add_argument("--case", action="append", default=[], help="Run only these case ids")
    root.add_argument(
        "--provider",
        choices=["anthropic", "huggingface"],
        default=configured_provider(),
    )
    root.add_argument("--model", default=None)
    root.add_argument(
        "--score-only",
        type=Path,
        help="Score an existing ask JSON result file (no model calls)",
    )
    return root


def main(argv=None):
    args = parser().parse_args(argv)
    cases = load_cases(args.questions)
    if args.case:
        wanted = set(args.case)
        cases = [case for case in cases if case.get("id") in wanted]
        missing = wanted - {case.get("id") for case in cases}
        if missing:
            raise SystemExit(f"Unknown case id(s): {', '.join(sorted(missing))}")

    status_by_key = load_bhin_supersession_status(args.data_dir)

    if args.score_only:
        payload = json.loads(args.score_only.read_text(encoding="utf-8"))
        # Accept either a single ask result or a prior quality report.
        if "results" in payload:
            print(render_summary(payload["results"]))
            return 0 if all(row["passed"] for row in payload["results"]) else 1
        case = cases[0]
        scored = score_case(case, payload, status_by_key=status_by_key)
        print(json.dumps(scored, indent=2, ensure_ascii=False))
        return 0 if scored["passed"] else 1

    args.out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    out_path = args.out_dir / f"quality_pass_{stamp}.jsonl"
    summary_path = args.out_dir / f"quality_pass_{stamp}.json"

    models = ApiModels(chat_model=args.model, provider=args.provider)
    rows = []
    with Index(args.index_dir) as index, out_path.open("w", encoding="utf-8") as log:
        for case in cases:
            print(f"→ {case['id']}: {case['question']}", file=sys.stderr, flush=True)
            scored = run_case(index, models, case, status_by_key)
            rows.append(scored)
            log.write(json.dumps(scored, ensure_ascii=False) + "\n")
            log.flush()
            mark = "PASS" if scored["passed"] else "FAIL"
            tags = ",".join(scored["failures"]) or "-"
            print(f"  {mark} [{scored['elapsed_seconds']}s] {tags}", file=sys.stderr)

    report = {
        "generated_at": stamp,
        "questions": str(args.questions),
        "index_dir": str(args.index_dir),
        "provider": args.provider,
        "passed": sum(1 for row in rows if row["passed"]),
        "total": len(rows),
        "results": rows,
        "failures_only": [row for row in rows if not row["passed"]],
    }
    summary_path.write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print(render_summary(rows))
    print(f"\nWrote {out_path}")
    print(f"Wrote {summary_path}")
    return 0 if report["passed"] == report["total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
