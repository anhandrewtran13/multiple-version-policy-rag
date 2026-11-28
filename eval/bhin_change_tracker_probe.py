"""Targeted BHIN Change Tracker probe for the v1 go/no-go decision.

Stock ``document-rag diff`` compares consecutive filename versions inside one
family and splits on Disability-Manual numbered headings. BHINs mostly change
via *supersession* across notice ids, and body structure is PURPOSE /
BACKGROUND / POLICY (not 1.2.3 headings). This script:

1. Picks a few adjacent supersession hops (+ same-notice reissues).
2. Splits each PDF on BHIN lettered/label headings.
3. Reports structural diff stats (no index writes).
4. Optionally asks the chat model for short change notes on modified sections.
5. Writes a decision JSON under ``eval/results/``.

Usage:
  uv run python eval/bhin_change_tracker_probe.py
  uv run python eval/bhin_change_tracker_probe.py --no-llm
  uv run python eval/bhin_change_tracker_probe.py --pair 25-017:26-004
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]

from document_rag.config import RagError, configured_provider  # noqa: E402
from document_rag.diff import summarize_batch  # noqa: E402
from document_rag.ingest import extract_pdf  # noqa: E402
from document_rag.models import ApiModels  # noqa: E402
from document_rag.sections import (  # noqa: E402
    compare_sections,
    normalize_section,
    split_bhin_sections,
)

DEFAULT_OUT_DIR = ROOT / "eval" / "results"
DATA_DIR = ROOT / "data" / "bhin"

# Adjacent hops from long chains + short fee/handbook pairs (small enough to score).
DEFAULT_PAIRS = (
    "25-017:26-004",  # SUD fee increase (5 pages)
    "25-042:26-029",  # member handbook (~8 pages)
    "26-015:26-023",  # network adequacy (60 pages; structural only unless --llm)
    "23-001:24-001",  # DMC-ODS rewrite
)

# Same notice id, two file dates already in the index as multi-doc families.
DEFAULT_REISSUES = (
    "BHIN-22-008-V.22.8.0-20220316.pdf:BHIN-22-008-V.22.8.0-20230315.pdf",
    "BHIN-22-040-V.22.40.0-20220727.pdf:BHIN-22-040-V.22.40.0-20230821.pdf",
)

ATTACHMENT_NAME = re.compile(
    r"(enclosure|exhibit|att_|attachment|appendix)", re.IGNORECASE
)
NOTICE_FILE = re.compile(
    r"^BHIN-(?P<nid>\d{2}-\d{2,3}[ER]?)-V\.", re.IGNORECASE
)


def norm_notice_id(raw: str) -> str:
    text = raw.strip().upper().removeprefix("BHIN-")
    match = re.fullmatch(r"(\d{2})-(\d{1,3})([ER]?)", text)
    if not match:
        return text
    yy, seq, suf = match.groups()
    return f"{yy}-{int(seq):03d}{suf}"


def find_primary_pdf(nid: str, data_dir: Path) -> Path | None:
    want = norm_notice_id(nid)
    candidates = []
    for path in data_dir.glob("BHIN-*-V.*.pdf"):
        match = NOTICE_FILE.match(path.name)
        if not match:
            continue
        if ATTACHMENT_NAME.search(path.name):
            continue
        if norm_notice_id(match.group("nid")) != want:
            continue
        candidates.append(path)
    if not candidates:
        return None
    # Prefer exact ``BHIN-{id}-V.`` stem (no extra slug between id and version).
    exact = [
        p
        for p in candidates
        if re.match(rf"^BHIN-{re.escape(want)}-V\.", p.name, re.IGNORECASE)
        or re.match(
            rf"^BHIN-{re.escape(want.split('-')[0])}-{int(want.split('-')[1])}-V\.",
            p.name,
            re.IGNORECASE,
        )
    ]
    pool = exact or candidates
    return sorted(pool, key=lambda p: (len(p.name), p.name))[0]


def load_pair_sections(left_path: Path, right_path: Path) -> tuple[list[dict], list[dict]]:
    left = extract_pdf(left_path, preserve_lines=True)
    right = extract_pdf(right_path, preserve_lines=True)
    return split_bhin_sections(left["pages"]), split_bhin_sections(right["pages"])


def usefulness_heuristic(notes: list[dict]) -> dict:
    """Rough rubric: notes should name a concrete requirement/date/amount change."""
    concrete = re.compile(
        r"\b(must|shall|require|deadline|date|fy\s*\d|amount|fee|rate|population|"
        r"eligible|submit|days?|hours?|percent|\$|effective)\b",
        re.IGNORECASE,
    )
    vague = re.compile(
        r"^(updated|revised|changed|modified|clarified)\b",
        re.IGNORECASE,
    )
    scored = []
    for note in notes:
        summary = note.get("summary") or ""
        useful = bool(concrete.search(summary)) and not vague.fullmatch(summary.strip())
        scored.append({**note, "useful_heuristic": useful})
    useful_n = sum(1 for n in scored if n["useful_heuristic"])
    return {
        "notes": scored,
        "useful_count": useful_n,
        "total_notes": len(scored),
        "useful_ratio": round(useful_n / len(scored), 3) if scored else None,
    }


def probe_pair(
    label: str,
    left_path: Path,
    right_path: Path,
    *,
    models: ApiModels | None,
    max_llm_sections: int,
) -> dict:
    left_sections, right_sections = load_pair_sections(left_path, right_path)
    changes = compare_sections(left_sections, right_sections)
    left_text = "\n".join(s["text"] for s in left_sections)
    right_text = "\n".join(s["text"] for s in right_sections)
    result = {
        "label": label,
        "from_file": left_path.name,
        "to_file": right_path.name,
        "from_sections": len(left_sections),
        "to_sections": len(right_sections),
        "section_ids_from": [s["section_id"] for s in left_sections],
        "section_ids_to": [s["section_id"] for s in right_sections],
        "changes": len(changes),
        "change_types": {
            "added": sum(1 for c in changes if c["change"] == "added"),
            "removed": sum(1 for c in changes if c["change"] == "removed"),
            "modified": sum(1 for c in changes if c["change"] == "modified"),
        },
        "whole_doc_identical": normalize_section(left_text) == normalize_section(right_text),
        "char_delta": len(right_text) - len(left_text),
        "stock_diff_compatible": False,  # filled by caller for reissues only
        "llm_notes": None,
        "usefulness": None,
        "error": None,
    }
    if models is None or not changes:
        return result
    batch = changes[:max_llm_sections]
    try:
        family = label
        left_meta = {"version": left_path.stem, "filename": left_path.name}
        right_meta = {"version": right_path.stem, "filename": right_path.name}
        summaries = summarize_batch(models, family, left_meta, right_meta, batch)
        notes = []
        for change in batch:
            summary = summaries[change["section_id"]]
            if summary.casefold().startswith("no substantive change"):
                continue
            notes.append(
                {
                    "section_id": change["section_id"],
                    "title": change["title"],
                    "change": change["change"],
                    "from_page": change["from_page"],
                    "to_page": change["to_page"],
                    "summary": summary,
                }
            )
        scored = usefulness_heuristic(notes)
        result["llm_notes"] = scored["notes"]
        result["usefulness"] = {
            "useful_count": scored["useful_count"],
            "total_notes": scored["total_notes"],
            "useful_ratio": scored["useful_ratio"],
            "sections_sent_to_llm": len(batch),
            "changes_total": len(changes),
        }
    except (RagError, OSError, ValueError) as exc:
        result["error"] = str(exc)
    return result


def decide(pairs: list[dict], reissues: list[dict], stock_check: dict) -> dict:
    """Recommend skip vs build Change Tracker for BHIN v1.

    v1 bar is high: ask-on-latest already covers current-policy Q&A. Build now only
    if LLM notes are useful on supersession hops AND stock ``document-rag diff``
    can pair real V.x bumps (not same-version duplicate PDFs). Otherwise skip and
    revisit with a supersession-aware pairer later.
    """
    llm_pairs = [p for p in pairs if p.get("usefulness")]
    useful_ratios = [
        p["usefulness"]["useful_ratio"]
        for p in llm_pairs
        if p["usefulness"].get("useful_ratio") is not None
    ]
    avg_useful = (
        round(sum(useful_ratios) / len(useful_ratios), 3) if useful_ratios else None
    )
    ok_pairs = [p for p in pairs if not p.get("error") and p.get("from_sections")]
    structural_ok = bool(ok_pairs) and all(
        p.get("from_sections", 0) > 0 and p.get("to_sections", 0) > 0 for p in ok_pairs
    )
    version_bumps = stock_check.get("distinct_version_pairs", 0)
    same_version_only = stock_check.get("same_version_pairs", 0)
    stock_edition_ok = version_bumps > 0

    reasons = []
    if version_bumps == 0:
        reasons.append(
            f"Stock document-rag diff has {stock_check.get('consecutive_family_pairs', 0)} "
            f"same-family file pairs, but {same_version_only} are same V.x reissues/"
            "duplicates — not real edition bumps. BHIN revisions travel via supersession "
            "across notice ids."
        )
    if structural_ok:
        reasons.append(
            "PURPOSE/BACKGROUND/POLICY splitting finds aligned sections on probe pairs; "
            "a BHIN-specific diff is feasible later."
        )
    else:
        reasons.append("BHIN label splitting failed on at least one probe pair.")

    if avg_useful is not None and avg_useful >= 0.6 and stock_edition_ok:
        recommendation = "build"
        summary = (
            f"LLM notes look useful (avg useful_ratio={avg_useful}) and stock pairing "
            "has real V.x bumps; worth wiring BHIN Change Tracker for v1."
        )
    else:
        recommendation = "skip_for_v1"
        summary = (
            "Ship ask-only on latest for v1. Notes may still be useful later, but "
            "Change Tracker needs a supersession pairer + BHIN sectionizer first; "
            "quality pass already covers current-policy Q&A."
        )
        if avg_useful is not None:
            reasons.append(
                f"Probe LLM useful_ratio avg={avg_useful} on supersession hops "
                "(promising for a later pass, not a reason to block v1 ask)."
            )
        else:
            reasons.append(
                "No LLM notes scored on supersession hops "
                "(ran with --no-llm or all calls failed)."
            )

    return {
        "recommendation": recommendation,
        "summary": summary,
        "reasons": reasons,
        "metrics": {
            "probe_pairs": len(pairs),
            "reissue_pairs": len(reissues),
            "avg_useful_ratio": avg_useful,
            "stock_consecutive_family_pairs": stock_check.get(
                "consecutive_family_pairs", 0
            ),
            "stock_distinct_version_pairs": version_bumps,
            "stock_same_version_pairs": same_version_only,
            "structural_ok": structural_ok,
        },
    }


def stock_diff_compatibility(index_dir: Path) -> dict:
    """How many pairs would stock ``document-rag diff`` even attempt?"""
    pointer = index_dir / "current.json"
    if not pointer.exists():
        return {"consecutive_family_pairs": 0, "error": "no index"}
    generation = json.loads(pointer.read_text(encoding="utf-8"))["generation"]
    import sqlite3

    db = sqlite3.connect(index_dir / generation / "catalog.sqlite")
    db.row_factory = sqlite3.Row
    rows = db.execute(
        """
        SELECT family, version, filename
        FROM documents
        WHERE version != '' AND status IN ('indexed', 'partial')
        ORDER BY family, version_date, version
        """
    ).fetchall()
    groups: dict[str, list] = {}
    for row in rows:
        groups.setdefault(row["family"], []).append(dict(row))
    pairs = 0
    same_version = 0
    distinct_version = 0
    examples = []
    for family, docs in groups.items():
        if len(docs) < 2:
            continue
        docs.sort(key=lambda item: tuple(int(part) for part in item["version"].split(".")))
        for left, right in zip(docs, docs[1:]):
            pairs += 1
            same = left["version"] == right["version"]
            if same:
                same_version += 1
            else:
                distinct_version += 1
            if len(examples) < 5:
                examples.append(
                    {
                        "family": family,
                        "from": left["filename"],
                        "to": right["filename"],
                        "same_version": same,
                    }
                )
    return {
        "consecutive_family_pairs": pairs,
        "same_version_pairs": same_version,
        "distinct_version_pairs": distinct_version,
        "examples": examples,
    }


def parse_pair_token(token: str) -> tuple[str, str]:
    if ":" not in token:
        raise SystemExit(f"Pair must be older:newer, got {token!r}")
    left, right = token.split(":", 1)
    return left.strip(), right.strip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--data-dir", type=Path, default=DATA_DIR, help="BHIN PDF directory"
    )
    parser.add_argument("--index-dir", type=Path, default=ROOT / "index")
    parser.add_argument(
        "--pair",
        action="append",
        default=[],
        help="Supersession hop older:newer notice id (repeatable)",
    )
    parser.add_argument(
        "--reissue",
        action="append",
        default=[],
        help="Same-notice reissue older.pdf:newer.pdf (repeatable)",
    )
    parser.add_argument("--no-llm", action="store_true", help="Skip model summaries")
    parser.add_argument(
        "--max-llm-sections",
        type=int,
        default=3,
        help="Cap LLM section notes per pair (cost control)",
    )
    parser.add_argument(
        "--llm-max-pages",
        type=int,
        default=12,
        help="Skip LLM for pairs where either PDF exceeds this page count",
    )
    parser.add_argument("--provider", default=configured_provider())
    parser.add_argument("--model", default=None)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    args = parser.parse_args(argv)

    pair_tokens = args.pair or list(DEFAULT_PAIRS)
    reissue_tokens = args.reissue or list(DEFAULT_REISSUES)

    models = None
    if not args.no_llm:
        from document_rag.config import CHAT_MODEL, HF_CHAT_MODEL

        chat_model = args.model or (
            HF_CHAT_MODEL if args.provider == "huggingface" else CHAT_MODEL
        )
        models = ApiModels(chat_model, provider=args.provider)

    started = time.perf_counter()
    pair_results = []
    for token in pair_tokens:
        older_id, newer_id = parse_pair_token(token)
        left = find_primary_pdf(older_id, args.data_dir)
        right = find_primary_pdf(newer_id, args.data_dir)
        label = f"{norm_notice_id(older_id)}->{norm_notice_id(newer_id)}"
        if not left or not right:
            pair_results.append(
                {
                    "label": label,
                    "error": f"missing PDF(s): older={left} newer={right}",
                }
            )
            continue
        print(f"Probing supersession {label} ({left.name} -> {right.name})", flush=True)
        # Structural pass first so we can gate LLM by page count without double work later.
        left_pages = len(extract_pdf(left, preserve_lines=True)["pages"])
        right_pages = len(extract_pdf(right, preserve_lines=True)["pages"])
        use_llm = (
            models
            if models and max(left_pages, right_pages) <= args.llm_max_pages
            else None
        )
        if models and use_llm is None:
            print(
                f"  structural only (pages {left_pages}/{right_pages} > "
                f"--llm-max-pages {args.llm_max_pages})",
                flush=True,
            )
        result = probe_pair(
            label,
            left,
            right,
            models=use_llm,
            max_llm_sections=args.max_llm_sections,
        )
        result["pages_from"] = left_pages
        result["pages_to"] = right_pages
        result["llm_skipped_for_size"] = models is not None and use_llm is None
        pair_results.append(result)

    reissue_results = []
    for token in reissue_tokens:
        a, b = parse_pair_token(token)
        left = args.data_dir / a
        right = args.data_dir / b
        label = f"reissue:{Path(a).stem}"
        if not left.is_file() or not right.is_file():
            reissue_results.append({"label": label, "error": "missing reissue PDF"})
            continue
        print(f"Probing reissue {left.name} -> {right.name}", flush=True)
        result = probe_pair(
            label,
            left,
            right,
            models=None,  # reissues are for pairing diagnosis, not note quality
            max_llm_sections=args.max_llm_sections,
        )
        result["stock_diff_compatible"] = True
        reissue_results.append(result)

    stock = stock_diff_compatibility(args.index_dir)
    decision = decide(pair_results, reissue_results, stock)

    payload = {
        "generated_at": datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ"),
        "recommendation": decision["recommendation"],
        "decision": decision,
        "stock_diff": stock,
        "supersession_pairs": pair_results,
        "reissue_pairs": reissue_results,
        "elapsed_seconds": round(time.perf_counter() - started, 3),
        "settings": {
            "provider": args.provider if models else None,
            "max_llm_sections": args.max_llm_sections,
            "llm_max_pages": args.llm_max_pages,
            "no_llm": args.no_llm,
        },
    }
    args.out_dir.mkdir(parents=True, exist_ok=True)
    out = args.out_dir / f"bhin_change_tracker_{payload['generated_at']}.json"
    out.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    latest = args.out_dir / "bhin_change_tracker_latest.json"
    latest.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")

    print()
    print(f"Recommendation: {decision['recommendation']}")
    print(decision["summary"])
    for reason in decision["reasons"]:
        print(f"  - {reason}")
    print(f"Wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
