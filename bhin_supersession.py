#!/usr/bin/env python3
"""
Build supersession chains for DHCS Behavioral Health Information Notices (BHINs).

Source of truth: the "SUPERSEDES: ..." line (and any "this notice supersedes ..."
sentence) on PAGE 1 of each notice PDF.
Cross-check: what the DHCS table-of-contents page says ("Supersedes BHIN xx-xxx",
"Superseded by BHIN xx-xxx", and the notice number in the first column).

Designed to run after ``file_download.py`` against local PDFs in ``data/bhin/``.
Page-1 text is cached under ``data/bhin/cache/`` so re-runs are fast.

Outputs (in --out-dir, default data/bhin):
  notices.csv                 one row per notice PDF
  chains.csv                  one row per chain (newest -> oldest)
  supersession-conflicts.csv  every disagreement between the PDFs and the website
  supersession.json           same data for catalog enrichment / RAG ingest

Usage:
  uv run python file_download.py
  uv run python bhin_supersession.py
  uv run document-rag ingest --data-dir data/bhin
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urljoin

from bs4 import BeautifulSoup

TOC_URL = (
    "https://www.dhcs.ca.gov/forms-laws-publications/"
    "behavioral-health-information-notice-table-of-contents/"
)

# --------------------------------------------------------------------------- #
# Notice-number handling
# --------------------------------------------------------------------------- #
# PDF text extraction often inserts stray spaces ("2 5 - 017", "SU PERSEDES",
# "M HSUDS"), so matching is done on a "squashed" copy with all whitespace removed.
# Suffix letters seen on the site: E (errata/enclosure) and R (revised).
ID_RE = re.compile(r"(?<!\d)(\d{2})-(\d{2,3})(?:([ER])(?![A-Z]))?")
FILENAME_NOTICE = re.compile(
    r"^BHIN-(?P<nid>\d{2}-\d{2,3}[ER]?)(?:-|$)", re.IGNORECASE
)


def squash(text: str) -> str:
    return re.sub(r"\s+", "", text or "").upper()


def norm_id(yy: str, seq: str, suffix: str | None = "") -> str:
    """'08','38' -> '08-038';  '20','074','E' -> '20-074E'."""
    return f"{yy}-{int(seq):03d}{suffix or ''}"


def base_id(nid: str) -> str:
    return nid.rstrip("ER") if nid else nid


def ids_in(squashed: str) -> list[str]:
    out = []
    for m in ID_RE.finditer(squashed):
        nid = norm_id(*m.groups())
        if nid not in out:
            out.append(nid)
    return out


def catalog_notice_key(nid: str) -> str:
    """Map supersession id '24-047' to catalog id 'BHIN-24-047'."""
    return nid if nid.upper().startswith("BHIN-") else f"BHIN-{nid}"


def notice_id_from_filename(filename: str) -> str | None:
    match = FILENAME_NOTICE.match(Path(filename).stem)
    if not match:
        return None
    raw = match.group("nid")
    parsed = ID_RE.fullmatch(raw.upper()) if raw else None
    if not parsed:
        return raw.upper()
    return norm_id(*parsed.groups())


# --------------------------------------------------------------------------- #
# Website (table of contents) parsing
# --------------------------------------------------------------------------- #
SUPERSEDES_SITE_RE = re.compile(
    r"SUPERSEDES:?((?:[A-Z/]{0,12}\d{2}-\d{2,3}(?:[ER](?![A-Z]))?(?:,|&|AND)?)+)"
)
SUPERSEDED_BY_SITE_RE = re.compile(
    r"SUPERSEDEDBY:?((?:[A-Z/]{0,12}\d{2}-\d{2,3}(?:[ER](?![A-Z]))?(?:,|&|AND)?)+)"
)


def parse_toc(html: str, base_url: str = TOC_URL) -> list[dict]:
    """Return one dict per table row that carries a notice number."""
    # Only the <table> blocks (and the headings before them) are parsed: running
    # html.parser over the whole ~1 MB page, scripts included, can be very slow.
    rows, section, t_idx = [], "", -1
    block_re = re.compile(r"<h[2-4][^>]*>.*?</h[2-4]>|<table\b.*?</table>", re.S | re.I)
    for blk in block_re.finditer(html):
        frag = BeautifulSoup(blk.group(0), "html.parser")
        if not blk.group(0)[:6].lower().startswith("<table"):
            section = frag.get_text(" ", strip=True)
            continue
        t_idx += 1
        for tr in frag.find_all("tr"):
            cells = tr.find_all("td")
            if len(cells) < 2:
                continue  # header row or empty row
            c0 = cells[0].get_text(" ", strip=True)
            m = ID_RE.search(squash(c0))
            if not m:
                continue
            link = cells[0].find("a", href=True)
            url = urljoin(base_url, link["href"]).split("#")[0] if link else ""
            subject = cells[1].get_text(" ", strip=True)
            subject = re.sub(r"\s*\(this is a pdf file\)\s*", " ", subject).strip()
            sq = squash(subject)
            sup, sup_by = [], []
            for mm in SUPERSEDES_SITE_RE.finditer(sq):
                for notice_id in ids_in(mm.group(1)):
                    if notice_id not in sup:
                        sup.append(notice_id)
            for mm in SUPERSEDED_BY_SITE_RE.finditer(sq):
                for notice_id in ids_in(mm.group(1)):
                    if notice_id not in sup_by:
                        sup_by.append(notice_id)
            rows.append(
                {
                    "table": t_idx,
                    "section": section,
                    "listed_id": norm_id(*m.groups()),
                    "status": "rescinded" if "RESCIND" in squash(c0) else "",
                    "url": url,
                    "subject": subject,
                    "date": cells[2].get_text(" ", strip=True) if len(cells) > 2 else "",
                    "site_supersedes": sup,
                    "site_superseded_by": sup_by,
                }
            )
    return rows


# --------------------------------------------------------------------------- #
# PDF page-1 parsing
# --------------------------------------------------------------------------- #
HEADER_STOP = re.compile(r"TO:|SUBJECT:|PURPOSE:|REFERENCE:|RESPONSEREQUIRED|DATE:|----")
OWN_ID_RE = re.compile(
    r"(?:NOTICE|LETTER|BULLETIN|BHIN)(?:NUMBER|NO\.?|#)?:?(?:NO\.?:?)?"
    r"(\d{2})-(\d{2,3})(?:([ER])(?![A-Z]))?"
)
NONE_RE = re.compile(r"^:?(NONE|N/A|NA)(?![A-Z])")
# Cut sentence-ending periods, but not the "." in "NO.: 22-064" / "NO.22-064".
PERIOD_CUT_RE = re.compile(r"(?<!NO)\.(?!\d)")


def parse_page1(text: str) -> dict:
    """Extract the notice's own number and the notices it supersedes."""
    sq = "\n".join(squash(line) for line in (text or "").splitlines())
    supersedes, said_none = [], False
    masked = sq
    for m in re.finditer(r"SUPERSEDE(?!DBY)(?:S|D)?", sq):
        tail = sq[m.end() : m.end() + 200]
        seg, rest = "", tail
        while True:
            line, nl, rest = rest.partition("\n")
            seg += line
            nxt = rest.split("\n", 1)[0]
            wrapped = (not ID_RE.search(seg) and not NONE_RE.match(seg)) or re.search(
                r"(,|&|AND)$", seg
            )
            if not nl or not wrapped or HEADER_STOP.match(nxt) or ":" in nxt[:25]:
                break
            seg += " "
        cuts = [len(seg)]
        for pat in (HEADER_STOP, PERIOD_CUT_RE):
            hit = pat.search(seg)
            if hit:
                cuts.append(hit.start())
        seg = seg[: min(cuts)]
        masked = (
            masked[: m.start()]
            + "#" * (m.end() - m.start() + len(seg))
            + masked[m.end() + len(seg) :]
        )
        if NONE_RE.match(seg):
            said_none = True
        for nid in ids_in(seg):
            if nid not in supersedes:
                supersedes.append(nid)

    own = None
    m = OWN_ID_RE.search(masked)
    if m:
        own = norm_id(*m.groups())
    supersedes = [s for s in supersedes if s != own]
    return {
        "pdf_id": own,
        "pdf_supersedes": supersedes,
        "pdf_says_none": said_none,
        "has_text": bool(sq),
    }


# --------------------------------------------------------------------------- #
# Local PDF page-1 extraction (cached)
# --------------------------------------------------------------------------- #
def page1_text_from_path(path: Path, cache_dir: Path) -> str:
    """Return page-1 text for a local PDF. Cached on disk by file hash."""
    raw = path.read_bytes()
    if b"%PDF" not in raw[:1024]:
        raise ValueError(f"not a PDF: {path}")
    digest = hashlib.sha1(raw).hexdigest()[:16]
    cache = cache_dir / f"{digest}.json"
    if cache.exists():
        return json.loads(cache.read_text(encoding="utf-8"))["text"]

    from pypdf import PdfReader

    reader = PdfReader(path)
    if not reader.pages:
        raise ValueError(f"PDF has no pages: {path}")
    text = reader.pages[0].extract_text() or ""
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache.write_text(
        json.dumps({"path": str(path), "text": text}),
        encoding="utf-8",
    )
    return text


def local_pdf_map(pdf_dir: Path, catalog_path: Path | None = None) -> dict[str, Path]:
    """Map TOC source URLs (and notice ids) to local PDF paths."""
    by_url: dict[str, Path] = {}
    catalog = catalog_path if catalog_path and catalog_path.exists() else pdf_dir / "catalog.json"
    if catalog.exists():
        payload = json.loads(catalog.read_text(encoding="utf-8"))
        for notice in payload.get("notices") or []:
            url = notice.get("source_url") or ""
            filename = notice.get("filename")
            if not url or not filename:
                continue
            path = pdf_dir / Path(filename).name
            if path.is_file():
                by_url[url.split("#", 1)[0]] = path
    # Fallback: match by notice id embedded in local filenames.
    by_id: dict[str, Path] = {}
    for path in sorted(pdf_dir.glob("*.pdf")):
        nid = notice_id_from_filename(path.name)
        if nid and nid not in by_id:
            # Prefer primary notice files (BHIN-XX-YYY-V....) over attachments.
            if re.match(rf"^BHIN-{re.escape(nid)}-V\.", path.name, re.IGNORECASE):
                by_id[nid] = path
            elif nid not in by_id:
                by_id[nid] = path
    return by_url | {f"id:{nid}": path for nid, path in by_id.items()}


def resolve_local_pdf(url: str, listed_id: str, pdf_map: dict[str, Path]) -> Path | None:
    if url and url in pdf_map:
        return pdf_map[url]
    key = f"id:{listed_id}"
    if key in pdf_map:
        return pdf_map[key]
    # Try zero-padded / unpadded variants.
    match = ID_RE.fullmatch(listed_id)
    if match:
        alt = norm_id(*match.groups())
        return pdf_map.get(f"id:{alt}")
    return None


# --------------------------------------------------------------------------- #
# Core: combine, compare, build chains (pure functions, no I/O)
# --------------------------------------------------------------------------- #
def build(rows: list[dict], page1: dict[str, dict]) -> tuple[list, list, list]:
    """
    rows   : output of parse_toc
    page1  : {url: {"text": str, "final_url": str, "local_path": str} or {"error": str}}
    returns (notices, chains, conflicts)
    """
    conflicts = []

    def conflict(kind, notice, other="", website="", pdf="", detail="", url=""):
        conflicts.append(
            {
                "type": kind,
                "notice": notice,
                "other_notice": other,
                "website_says": website,
                "pdf_says": pdf,
                "detail": detail,
                "url": url,
            }
        )

    by_url: dict[str, dict] = {}
    for r in rows:
        if not r["url"]:
            continue
        n = by_url.setdefault(
            r["url"],
            {
                "url": r["url"],
                "listed_ids": [],
                "subject": r["subject"],
                "date": r["date"],
                "sections": [],
                "site_supersedes": [],
                "site_superseded_by": [],
            },
        )
        if r["listed_id"] not in n["listed_ids"]:
            n["listed_ids"].append(r["listed_id"])
        if r["section"] and r["section"] not in n["sections"]:
            n["sections"].append(r["section"])
        for k in ("site_supersedes", "site_superseded_by"):
            n[k] += [i for i in r[k] if i not in n[k]]

    for url, n in by_url.items():
        p = page1.get(url, {})
        n["final_url"] = p.get("final_url", "")
        n["local_path"] = p.get("local_path", "")
        if "error" in p or not p:
            n.update(pdf_id=None, pdf_supersedes=[], pdf_says_none=False, has_text=False)
            n["id"] = n["listed_ids"][0]
            conflict(
                "pdf_unreadable",
                n["id"],
                detail=p.get("error", "not fetched"),
                url=url,
            )
            continue
        n.update(parse_page1(p["text"]))
        listed = n["listed_ids"]
        if len(listed) > 1:
            conflict(
                "same_pdf_listed_under_different_numbers",
                listed[0],
                other="; ".join(listed[1:]),
                website="; ".join(listed),
                url=url,
            )
        if not n["has_text"]:
            conflict(
                "pdf_page1_has_no_text",
                listed[0],
                detail="scanned image? needs OCR",
                url=url,
            )
        if n["pdf_id"] and all(base_id(n["pdf_id"]) != base_id(l) for l in listed):
            conflict(
                "notice_number_mismatch",
                listed[0],
                website="; ".join(listed),
                pdf=n["pdf_id"],
                detail="number in site's first column != number on PDF page 1",
                url=url,
            )
        n["id"] = n["pdf_id"] or listed[0]

    nolink = {}
    for r in rows:
        if not r["url"]:
            nolink.setdefault(
                r["listed_id"],
                {
                    "url": "",
                    "final_url": "",
                    "local_path": "",
                    "listed_ids": [r["listed_id"]],
                    "id": r["listed_id"],
                    "subject": r["subject"],
                    "date": r["date"],
                    "sections": [r["section"]],
                    "site_supersedes": r["site_supersedes"],
                    "site_superseded_by": r["site_superseded_by"],
                    "pdf_id": None,
                    "pdf_supersedes": [],
                    "pdf_says_none": False,
                    "has_text": False,
                    "status": r["status"] or "no_pdf",
                },
            )

    notices = list(by_url.values()) + list(nolink.values())

    by_id: dict[str, list[dict]] = defaultdict(list)
    for n in notices:
        by_id[n["id"]].append(n)
    for nid, group in by_id.items():
        urls = {g["final_url"] or g["url"] for g in group if g["url"]}
        if len(urls) > 1:
            conflict("different_pdfs_same_number", nid, pdf="; ".join(sorted(urls)))
    by_base = defaultdict(list)
    for nid in by_id:
        by_base[base_id(nid)].append(nid)

    def resolve(ref: str) -> str | None:
        if ref in by_id:
            return ref
        cands = by_base.get(base_id(ref), [])
        return cands[0] if len(cands) == 1 else None

    pdf_edges, site_edges = set(), set()
    for n in notices:
        for ref in n["pdf_supersedes"]:
            tgt = resolve(ref) or ref
            pdf_edges.add((n["id"], tgt))
            if resolve(ref) is None:
                conflict(
                    "superseded_notice_not_listed_on_website",
                    n["id"],
                    other=ref,
                    pdf=f"supersedes {ref}",
                    url=n["url"],
                )
        for ref in n["site_supersedes"]:
            site_edges.add((n["id"], resolve(ref) or ref))
        for ref in n["site_superseded_by"]:
            site_edges.add((resolve(ref) or ref, n["id"]))
        if n["pdf_says_none"] and n["site_supersedes"]:
            conflict(
                "pdf_says_supersedes_none",
                n["id"],
                website="supersedes " + ", ".join(n["site_supersedes"]),
                pdf="SUPERSEDES: None",
                url=n["url"],
            )

    readable = {n["id"] for n in notices if n["url"] and n.get("has_text")}
    for a, b in sorted(pdf_edges - site_edges):
        conflict(
            "pdf_supersedes_not_shown_on_website",
            a,
            other=b,
            pdf=f"{a} supersedes {b}",
            website="(nothing)",
            url=by_id[a][0]["url"] if a in by_id else "",
        )
    for a, b in sorted(site_edges - pdf_edges):
        if a not in readable:
            kind, detail = (
                "website_claim_unverifiable",
                "PDF of the newer notice missing/unreadable",
            )
        else:
            kind, detail = "website_supersedes_not_in_pdf", ""
        conflict(
            kind,
            a,
            other=b,
            website=f"{a} supersedes {b}",
            pdf="(not on page 1)",
            detail=detail,
            url=by_id[a][0]["url"] if a in by_id else "",
        )

    # Prefer PDF page-1 edges; also honor website TOC edges so a missed PDF parse
    # (or website-only "Superseded by") still marks the older notice superseded.
    edges = pdf_edges | site_edges
    older_of = defaultdict(list)
    newer_of = defaultdict(list)
    for a, b in sorted(edges):
        if b not in older_of[a]:
            older_of[a].append(b)
        if a not in newer_of[b]:
            newer_of[b].append(a)
    all_ids = set(by_id) | {b for _, b in edges}

    def paths_from(nid, seen=()):
        if nid in seen:
            conflict("supersession_cycle", nid, detail=" > ".join(seen + (nid,)))
            return [[nid]]
        if not older_of[nid]:
            return [[nid]]
        out = []
        for b in older_of[nid]:
            for path in paths_from(b, seen + (nid,)):
                out.append([nid] + path)
        return out

    heads = sorted(i for i in all_ids if not newer_of[i])
    chains = []
    for h in heads:
        for path in paths_from(h):
            chains.append(path)
    covered = {i for path in chains for i in path}
    for i in sorted(all_ids - covered):
        chains.extend(paths_from(i))

    def info(nid, key):
        return by_id[nid][0].get(key, "") if nid in by_id else ""

    chain_rows = []
    for k, path in enumerate(sorted(chains, key=lambda item: (-len(item), item[0])), 1):
        chain_rows.append(
            {
                "chain_id": k,
                "length": len(path),
                "current_notice": path[0],
                "chain_newest_to_oldest": " > ".join(path),
                "current_subject": info(path[0], "subject"),
                "current_date": info(path[0], "date"),
                "current_url": info(path[0], "url"),
                "branching": "yes"
                if any(len(older_of[x]) > 1 for x in path)
                or any(len(newer_of[x]) > 1 for x in path)
                else "",
            }
        )

    notice_rows = []
    for n in sorted(notices, key=lambda item: item["id"]):
        status = n.get("status", "") or (
            "superseded" if newer_of.get(n["id"]) else "current"
        )
        notice_rows.append(
            {
                "id": n["id"],
                "catalog_id": catalog_notice_key(n["id"]),
                "listed_as": "; ".join(n["listed_ids"]),
                "pdf_id": n.get("pdf_id") or "",
                "date": n["date"],
                "subject": n["subject"],
                "pdf_supersedes": "; ".join(older_of.get(n["id"], [])),
                "superseded_by": "; ".join(newer_of.get(n["id"], [])),
                "website_supersedes": "; ".join(n["site_supersedes"]),
                "website_superseded_by": "; ".join(n["site_superseded_by"]),
                "status": status,
                "sections": "; ".join(n["sections"]),
                "url": n["url"],
                "pdf_url": n.get("final_url", ""),
                "local_path": n.get("local_path", ""),
            }
        )
    return notice_rows, chain_rows, conflicts


def write_csv(path: Path, rows: list[dict], fields: list[str] | None = None):
    fields = fields or (list(rows[0].keys()) if rows else [])
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


CONFLICT_FIELDS = [
    "type",
    "notice",
    "other_notice",
    "website_says",
    "pdf_says",
    "detail",
    "url",
]


def enrich_catalog(
    catalog_path: Path,
    notices: list[dict],
    chains: list[dict],
) -> None:
    """Attach supersession fields onto catalog.json notice records."""
    if not catalog_path.exists():
        return
    payload = json.loads(catalog_path.read_text(encoding="utf-8"))
    by_catalog_id = {row["catalog_id"]: row for row in notices}
    by_raw_id = {row["id"]: row for row in notices}
    by_url = {row["url"]: row for row in notices if row.get("url")}

    for notice in payload.get("notices") or []:
        row = None
        if notice.get("source_url") in by_url:
            row = by_url[notice["source_url"]]
        elif notice.get("id") in by_catalog_id:
            row = by_catalog_id[notice["id"]]
        else:
            nid = notice_id_from_filename(notice.get("filename") or notice.get("id") or "")
            if nid and nid in by_raw_id:
                row = by_raw_id[nid]
        if not row:
            continue
        notice["supersession"] = {
            "id": row["id"],
            "status": row["status"],
            "supersedes": [s for s in row["pdf_supersedes"].split("; ") if s],
            "superseded_by": [s for s in row["superseded_by"].split("; ") if s],
            "website_supersedes": [
                s for s in row["website_supersedes"].split("; ") if s
            ],
            "website_superseded_by": [
                s for s in row["website_superseded_by"].split("; ") if s
            ],
        }
        if row["status"] in {"current", "superseded", "rescinded", "no_pdf"}:
            notice["status"] = row["status"]

    payload["supersession"] = {
        "built_at": datetime.now(UTC).isoformat(),
        "notice_count": len(notices),
        "chain_count": len(chains),
        "multi_notice_chains": sum(1 for chain in chains if chain["length"] > 1),
    }
    catalog_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def run_supersession(
    *,
    pdf_dir: Path,
    out_dir: Path | None = None,
    html_path: Path | None = None,
    catalog_path: Path | None = None,
    toc_url: str = TOC_URL,
    limit: int | None = None,
) -> dict:
    """Build supersession outputs from local TOC HTML + downloaded PDFs."""
    out = out_dir or pdf_dir
    out.mkdir(parents=True, exist_ok=True)
    cache = out / "cache"
    cache.mkdir(parents=True, exist_ok=True)
    catalog = catalog_path or (pdf_dir / "catalog.json")
    toc_html = html_path or (pdf_dir / "toc.html")

    if not toc_html.exists():
        raise FileNotFoundError(
            f"Missing TOC HTML at {toc_html}. Run file_download.py first "
            "or pass --html."
        )
    html = toc_html.read_text(encoding="utf-8")
    rows = parse_toc(html, toc_url)
    pdf_map = local_pdf_map(pdf_dir, catalog)

    urls = list(dict.fromkeys(r["url"] for r in rows if r["url"]))
    if limit:
        urls = urls[:limit]
        keep = set(urls)
        rows = [r for r in rows if r["url"] in keep or not r["url"]]

    print(f"{len(rows)} table rows, {len(urls)} notice PDF URLs")
    page1: dict[str, dict] = {}
    for index, url in enumerate(urls, 1):
        listed = next((r["listed_id"] for r in rows if r["url"] == url), "")
        path = resolve_local_pdf(url, listed, pdf_map)
        if path is None:
            page1[url] = {"error": f"local PDF not found for {listed or url}"}
        else:
            try:
                text = page1_text_from_path(path, cache)
                page1[url] = {
                    "text": text,
                    "final_url": str(path),
                    "local_path": str(path),
                }
            except Exception as exc:  # noqa: BLE001
                page1[url] = {"error": str(exc), "local_path": str(path)}
        if index % 25 == 0 or index == len(urls):
            print(f"  page 1 read: {index}/{len(urls)}")

    notices, chains, conflicts = build(rows, page1)
    write_csv(out / "notices.csv", notices)
    write_csv(out / "chains.csv", chains)
    write_csv(out / "supersession-conflicts.csv", conflicts, CONFLICT_FIELDS)

    payload = {
        "built_at": datetime.now(UTC).isoformat(),
        "source": toc_url,
        "pdf_dir": str(pdf_dir),
        "notices": notices,
        "chains": chains,
        "conflicts": conflicts,
    }
    (out / "supersession.json").write_text(
        json.dumps(payload, indent=2) + "\n", encoding="utf-8"
    )
    enrich_catalog(catalog, notices, chains)

    multi = [c for c in chains if c["length"] > 1]
    print(
        f"\n{len(notices)} notices -> {len(chains)} chains "
        f"({len(multi)} with 2+ notices, longest "
        f"{max((c['length'] for c in chains), default=0)})"
    )
    counts = defaultdict(int)
    for conflict_row in conflicts:
        counts[conflict_row["type"]] += 1
    print(f"{len(conflicts)} conflicts:")
    for key, value in sorted(counts.items(), key=lambda item: -item[1]):
        print(f"  {value:4d}  {key}")
    print(
        f"\nWrote {out / 'notices.csv'}, {out / 'chains.csv'}, "
        f"{out / 'supersession-conflicts.csv'}, {out / 'supersession.json'}"
    )
    return payload


def main(argv: list[str] | None = None) -> int:
    root = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--url", default=TOC_URL)
    parser.add_argument(
        "--html",
        type=Path,
        help="TOC HTML (default: <pdf-dir>/toc.html from file_download.py)",
    )
    parser.add_argument(
        "--pdf-dir",
        type=Path,
        default=root / "data" / "bhin",
        help="Directory with downloaded BHIN PDFs and catalog.json",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="Output directory (default: same as --pdf-dir)",
    )
    parser.add_argument(
        "--catalog",
        type=Path,
        default=None,
        help="catalog.json path (default: <pdf-dir>/catalog.json)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        help="only process the first N PDFs (for testing)",
    )
    args = parser.parse_args(argv)
    run_supersession(
        pdf_dir=args.pdf_dir,
        out_dir=args.out_dir or args.pdf_dir,
        html_path=args.html,
        catalog_path=args.catalog,
        toc_url=args.url,
        limit=args.limit,
    )
    print("Next: uv run document-rag ingest --data-dir data/bhin")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
