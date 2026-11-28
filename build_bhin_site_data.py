#!/usr/bin/env python3
"""Build Change Tracker site/data folders for BHIN PDFs.

By default includes **every primary notice PDF** under ``data/bhin/``:
  - Multi-edition supersession chains (length >= 2) when PDFs exist
  - Single-edition docs for every other primary notice

Usage:
  uv run python bhin_supersession.py
  uv run python build_bhin_site_data.py --clean
  uv run document-rag-site
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT), str(ROOT / "src")]

from document_rag.ingest import extract_pdf  # noqa: E402
from document_rag.sections import split_bhin_sections  # noqa: E402
from document_rag.versions import parse_filename  # noqa: E402

ATTACHMENT_NAME = re.compile(
    r"(enclosure|exhibit|att_|attachment|appendix)", re.IGNORECASE
)
NOTICE_FILE = re.compile(
    r"^BHIN-(?P<nid>\d{2}-\d{2,3}[ER]?)-V\.", re.IGNORECASE
)
SUBJECT_SUPERSEDES = re.compile(
    r"^Supersedes\s+BHIN\s+[\d\-ERer]+\s*[\.:]?\s*", re.IGNORECASE
)


def norm_notice_id(raw: str) -> str:
    text = str(raw).strip().upper().removeprefix("BHIN-")
    match = re.fullmatch(r"(\d{2})-(\d{1,3})([ER]?)", text)
    if not match:
        return text
    yy, seq, suf = match.groups()
    return f"{yy}-{int(seq):03d}{suf}"


def catalog_version(nid: str) -> str:
    return f"BHIN-{norm_notice_id(nid)}"


def find_primary_pdf(nid: str, data_dir: Path, pdf_index: dict[str, Path] | None = None) -> Path | None:
    want = norm_notice_id(nid)
    if pdf_index is not None:
        return pdf_index.get(want)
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


def index_primary_pdfs(data_dir: Path) -> dict[str, Path]:
    """Map normalized notice id → preferred primary PDF path."""
    buckets: dict[str, list[Path]] = {}
    for path in data_dir.glob("BHIN-*-V.*.pdf"):
        match = NOTICE_FILE.match(path.name)
        if not match or ATTACHMENT_NAME.search(path.name):
            continue
        nid = norm_notice_id(match.group("nid"))
        buckets.setdefault(nid, []).append(path)
    out: dict[str, Path] = {}
    for nid, candidates in buckets.items():
        exact = [
            p
            for p in candidates
            if re.match(rf"^BHIN-{re.escape(nid)}-V\.", p.name, re.IGNORECASE)
            or re.match(
                rf"^BHIN-{re.escape(nid.split('-')[0])}-{int(nid.split('-')[1])}-V\.",
                p.name,
                re.IGNORECASE,
            )
        ]
        pool = exact or candidates
        out[nid] = sorted(pool, key=lambda p: (len(p.name), p.name))[0]
    return out


def load_catalog_meta(data_dir: Path) -> dict[str, dict]:
    path = data_dir / "catalog.json"
    if not path.is_file():
        return {}
    payload = json.loads(path.read_text(encoding="utf-8"))
    meta: dict[str, dict] = {}
    for notice in payload.get("notices") or []:
        nid = norm_notice_id(
            notice.get("number") or notice.get("id") or ""
        )
        if not nid:
            continue
        meta[nid] = {
            "subject": (notice.get("subject") or "").strip(),
            "status": (notice.get("status") or "").strip(),
            "date": (notice.get("date") or "").strip(),
            "url": (notice.get("source_url") or notice.get("url") or "").strip(),
        }
    return meta


def load_longest_chains(chains_csv: Path, min_length: int) -> list[dict]:
    rows = list(csv.DictReader(chains_csv.open(encoding="utf-8-sig")))
    best: dict[str, dict] = {}
    for row in rows:
        current = norm_notice_id(row.get("current_notice") or "")
        if not current:
            continue
        length = int(row.get("length") or 0)
        if length < min_length:
            continue
        prev = best.get(current)
        if prev is None or length > prev["length"]:
            chain = [
                norm_notice_id(part)
                for part in (row.get("chain_newest_to_oldest") or "").split(">")
                if part.strip()
            ]
            chain_oldest_first = list(reversed(chain))
            best[current] = {
                "current": current,
                "length": length,
                "chain": chain_oldest_first,
                "subject": (row.get("current_subject") or "").strip(),
                "date": (row.get("current_date") or "").strip(),
                "url": (row.get("current_url") or "").strip(),
            }
    return sorted(best.values(), key=lambda item: item["current"], reverse=True)


def short_subject(subject: str, limit: int = 72) -> str:
    text = SUBJECT_SUPERSEDES.sub("", subject or "").strip()
    text = re.sub(r"\s+", " ", text)
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def date_iso_from_filename(path: Path) -> str:
    meta = parse_filename(path.name)
    raw = meta.get("version_date") or ""
    if re.fullmatch(r"\d{8}", raw):
        return f"{raw[0:4]}-{raw[4:6]}-{raw[6:8]}"
    if re.fullmatch(r"\d{6}", raw):
        return f"{raw[0:4]}-{raw[4:6]}-01"
    return ""


def section_markdown(section: dict) -> str:
    title = section.get("title") or section.get("section_id") or "Section"
    body = (section.get("text") or "").strip()
    return f"# {title}\n\n{body}".rstrip() + "\n"


def extract_version_payload(nid: str, pdf: Path) -> dict | None:
    extracted = extract_pdf(pdf, preserve_lines=True)
    sections = split_bhin_sections(extracted["pages"])
    if not sections:
        return None
    return {
        "nid": nid,
        "version": catalog_version(nid),
        "filename": pdf.name,
        "date": date_iso_from_filename(pdf),
        "sections": sections,
    }


def build_history(version_payloads: list[dict]) -> dict:
    """Align BHIN sections across versions into tracker history.json shape."""
    versions = [item["version"] for item in version_payloads]
    version_dates = {
        item["version"]: item["date"]
        for item in version_payloads
        if item.get("date")
    }
    order: list[str] = []
    by_version: list[dict[str, dict]] = []
    for item in version_payloads:
        mapping = {sec["section_id"]: sec for sec in item["sections"]}
        by_version.append(mapping)
        for sec in item["sections"]:
            if sec["section_id"] not in order:
                order.append(sec["section_id"])

    texts: list[str] = []
    text_index: dict[str, int] = {}
    sections_out = []
    for index, section_id in enumerate(order):
        title = section_id
        for mapping in by_version:
            if section_id in mapping:
                title = mapping[section_id].get("title") or section_id
                break
        text_refs: list[int | None] = []
        pages: list[int | None] = []
        for mapping in by_version:
            sec = mapping.get(section_id)
            if not sec:
                text_refs.append(None)
                pages.append(None)
                continue
            md = section_markdown(sec)
            if md not in text_index:
                text_index[md] = len(texts)
                texts.append(md)
            text_refs.append(text_index[md])
            pages.append(int(sec.get("page") or 1))
        sections_out.append(
            {
                "chapter": "notice",
                "label": section_id,
                "title": re.sub(r"\s+", " ", title).strip()[:160],
                "level": 1 if section_id.isalpha() else 2,
                "order": index,
                "texts": text_refs,
                "pages": pages,
            }
        )

    return {
        "versions": versions,
        "version_dates": version_dates,
        "chapters": [{"chapter": "notice", "heading": "Notice"}],
        "texts": texts,
        "sections": sections_out,
    }


def build_config(family: dict, version_payloads: list[dict]) -> dict:
    versions = [item["version"] for item in version_payloads]
    pdf = {item["version"]: f"/files/bhin/{item['filename']}" for item in version_payloads}
    dates = {
        item["version"]: item["date"]
        for item in version_payloads
        if item.get("date")
    }
    current = catalog_version(family["current"])
    subject = short_subject(family.get("subject") or current)
    if len(versions) >= 2:
        default_pair = [versions[-2], versions[-1]]
    else:
        default_pair = [versions[0], versions[0]]
    quick = []
    if len(versions) >= 2:
        quick.append([versions[-2], versions[-1], f"{versions[-2]} to {versions[-1]}"])
    if len(versions) >= 3:
        quick.append([versions[0], versions[-1], f"{versions[0]} to {versions[-1]}"])
    status = (family.get("status") or "").strip()
    source_note = (
        "Text extracted from BHIN PDFs in data/bhin using PURPOSE / BACKGROUND / "
        "POLICY headings."
    )
    # A single notice means one of two different things, and the tracker used
    # to show them identically: DHCS lists no predecessor, or it lists one
    # whose PDF is not on disk. Say which, so an incomplete chain does not
    # read as a notice that stands alone.
    missing = [catalog_version(nid) for nid in family.get("missing_predecessors") or []]
    if len(versions) >= 2:
        source_note += " Pairings follow DHCS supersession chains."
    elif missing:
        source_note += (
            " DHCS lists this notice as superseding "
            + ", ".join(missing)
            + ", whose PDF is not in data/bhin, so only this edition is shown."
        )
    else:
        source_note += " Single-notice edition (no supersession pair on file)."
    return {
        "kind": "pdf",
        "strip": "^BHIN-",
        "prefix": "BHIN-",
        "noun": "notice",
        "pdf": pdf,
        "dates": dates,
        "srcName": "PDF",
        "docTitle": f"{current}: {subject}" if subject else current,
        "topic": subject or current,
        "issued": "Issued",
        "chainLabel": (
            "Supersession chain"
            if len(versions) >= 2
            else "Incomplete supersession chain"
            if missing
            else "Notice"
        ),
        "fileStem": f"bhin-{family['current'].lower()}",
        "sourceNote": source_note,
        "judgedLabel": "none yet",
        "defaultPair": default_pair,
        "quick": quick,
        "front": [],
        "status": status,
        "supersedesUnavailable": missing,
    }


def write_family(out_dir: Path, family: dict, version_payloads: list[dict]) -> dict:
    doc_id = f"bhin-{family['current'].lower()}"
    folder = out_dir / doc_id
    if folder.exists():
        shutil.rmtree(folder)
    folder.mkdir(parents=True)
    history = build_history(version_payloads)
    config = build_config(family, version_payloads)
    (folder / "history.json").write_text(
        json.dumps(history, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    (folder / "config.json").write_text(
        json.dumps(config, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    (folder / "judgments.json").write_text("{}\n", encoding="utf-8")
    versions = history["versions"]
    first_date = history["version_dates"].get(versions[0], "")
    last_date = history["version_dates"].get(versions[-1], "")
    if len(versions) == 1:
        status = (family.get("status") or "").strip()
        status_bit = f"{status} · " if status else ""
        sub = f"{short_subject(family.get('subject') or '', 48)} · {status_bit}{first_date or '1 ed'}"
    else:
        date_span = (
            " – ".join(p for p in (first_date, last_date) if p)
            or f"{len(versions)} notices"
        )
        sub = f"{short_subject(family.get('subject') or '', 48)} · {len(versions)} eds · {date_span}"
    return {
        "id": doc_id,
        "label": catalog_version(family["current"]),
        "sub": sub,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data" / "bhin")
    parser.add_argument("--out-dir", type=Path, default=ROOT / "site" / "data")
    parser.add_argument(
        "--min-chain-length",
        type=int,
        default=2,
        help="Minimum supersession length to treat as a multi-edition chain",
    )
    parser.add_argument(
        "--chains-only",
        action="store_true",
        help="Only write multi-edition chains (legacy behavior)",
    )
    parser.add_argument(
        "--clean",
        action="store_true",
        help="Remove existing bhin-* folders under out-dir before writing",
    )
    args = parser.parse_args(argv)

    chains_csv = args.data_dir / "chains.csv"
    if not chains_csv.is_file():
        raise SystemExit(f"Missing {chains_csv}; run bhin_supersession.py first")

    pdf_index = index_primary_pdfs(args.data_dir)
    if not pdf_index:
        raise SystemExit(f"No primary BHIN PDFs under {args.data_dir}")
    catalog_meta = load_catalog_meta(args.data_dir)
    families = load_longest_chains(chains_csv, args.min_chain_length)

    args.out_dir.mkdir(parents=True, exist_ok=True)
    if args.clean:
        for path in args.out_dir.glob("bhin-*"):
            if path.is_dir():
                shutil.rmtree(path)

    library = []
    skipped = []
    incomplete_chains: dict[str, list[str]] = {}
    written_ids: set[str] = set()

    for family in families:
        version_payloads = []
        missing = []
        for nid in family["chain"]:
            pdf = find_primary_pdf(nid, args.data_dir, pdf_index)
            if not pdf:
                missing.append(nid)
                continue
            payload = extract_version_payload(nid, pdf)
            if not payload:
                missing.append(nid)
                continue
            version_payloads.append(payload)
        if len(version_payloads) < args.min_chain_length:
            skipped.append(
                {
                    "current": family["current"],
                    "reason": "insufficient PDFs for chain",
                    "missing": missing,
                    "found": len(version_payloads),
                }
            )
            # The notice is still written below as a single edition; remember
            # what its chain was missing so the page can say so.
            incomplete_chains[family["current"]] = missing
            continue
        meta = catalog_meta.get(family["current"]) or {}
        if not family.get("subject"):
            family["subject"] = meta.get("subject") or ""
        family["status"] = meta.get("status") or "current"
        entry = write_family(args.out_dir, family, version_payloads)
        library.append(entry)
        written_ids.add(family["current"])
        print(
            f"Wrote chain {entry['id']} ({len(version_payloads)} notices, "
            f"{sum(len(v['sections']) for v in version_payloads)} section-versions)",
            flush=True,
        )

    if not args.chains_only:
        solos = 0
        for nid, pdf in sorted(pdf_index.items(), reverse=True):
            if nid in written_ids:
                continue
            payload = extract_version_payload(nid, pdf)
            if not payload:
                skipped.append(
                    {"current": nid, "reason": "no sections extracted", "missing": [], "found": 0}
                )
                continue
            meta = catalog_meta.get(nid) or {}
            family = {
                "current": nid,
                "length": 1,
                "chain": [nid],
                "subject": meta.get("subject") or "",
                "date": meta.get("date") or payload.get("date") or "",
                "url": meta.get("url") or "",
                "status": meta.get("status") or "",
                "missing_predecessors": incomplete_chains.get(nid) or [],
            }
            entry = write_family(args.out_dir, family, [payload])
            library.append(entry)
            written_ids.add(nid)
            solos += 1
            if solos % 25 == 0 or solos == 1:
                print(f"Wrote singles… {solos} so far (latest {entry['id']})", flush=True)
        print(f"Wrote {solos} single-notice documents", flush=True)

    library.sort(key=lambda item: item["id"], reverse=True)
    (args.out_dir / "library.json").write_text(
        json.dumps({"documents": library}, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    legacy = args.out_dir / "medicaid-disability-manual"
    if legacy.is_dir():
        shutil.rmtree(legacy)
        print(f"Removed {legacy}", flush=True)

    print(
        f"Library: {len(library)} documents → {args.out_dir / 'library.json'}"
        f" (primary PDFs on disk: {len(pdf_index)})"
        + (f"; skipped {len(skipped)}" if skipped else ""),
        flush=True,
    )
    if skipped:
        (args.out_dir / "bhin_site_build_skipped.json").write_text(
            json.dumps(skipped, indent=2) + "\n", encoding="utf-8"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
