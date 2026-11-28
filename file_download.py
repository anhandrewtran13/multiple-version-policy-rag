#!/usr/bin/env python3
"""Download California DHCS Behavioral Health Information Notices (BHINs).

Scrapes the public table of contents, saves notice metadata as JSON, and
downloads every linked PDF into ``data/bhin/`` for later ``document-rag ingest``.

The DHCS site sits behind Imperva bot protection, so this script drives a real
Chromium via Playwright. Install once:

    uv sync
    uv run playwright install chromium

Then:

    uv run python file_download.py
    uv run document-rag ingest --data-dir data/bhin
"""

from __future__ import annotations

import argparse
import json
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

from bs4 import BeautifulSoup

TOC_URL = (
    "https://www.dhcs.ca.gov/forms-laws-publications/"
    "behavioral-health-information-notice-table-of-contents/"
)
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
PDF_HREF = re.compile(r"(?:/file/.+-pdf/?$|\.pdf(?:$|\?))", re.IGNORECASE)
NOTICE_NUMBER = re.compile(
    r"\b(?:BHIN|MHSUDS(?:\s+IN)?|IN)?\s*(\d{2}-\d{3}[A-Za-z]?)\b",
    re.IGNORECASE,
)
SAFE_NAME = re.compile(r"[^\w.\-]+", re.ASCII)
PDF_A11Y_SUFFIX = re.compile(r"\s*\(this is a pdf file\)\s*", re.IGNORECASE)
ATTACHMENT_LABEL = re.compile(
    r"\b(exhibit|enclosure|attachment|form|dhcs\s*\d+|appendix)\b",
    re.IGNORECASE,
)


def project_root() -> Path:
    return Path(__file__).resolve().parent


def normalize_url(base: str, href: str) -> str:
    return urljoin(base, href.split("#", 1)[0].strip())


def clean_text(value: str) -> str:
    text = PDF_A11Y_SUFFIX.sub(" ", value or "")
    return re.sub(r"\s+", " ", text).strip()


def is_pdf_href(href: str) -> bool:
    return bool(href and PDF_HREF.search(href.split("#", 1)[0]))


def looks_like_attachment(label: str, href: str) -> bool:
    if ATTACHMENT_LABEL.search(label or ""):
        return True
    path = unquote(urlparse(href).path).lower()
    return bool(
        re.search(r"(?:^|[-_/])(exhibit|enclosure|attachment|form|dhcs)(?:[-_/]|$)", path)
    )


def parse_date(value: str) -> str:
    text = (value or "").strip()
    for fmt in ("%m/%d/%Y", "%m/%d/%y", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            continue
    return text


def version_date(iso_date: str) -> str:
    digits = re.sub(r"\D", "", iso_date)
    return digits if len(digits) in {6, 8} else ""


def notice_slug(number_text: str, href: str | None) -> str:
    text_match = NOTICE_NUMBER.search(number_text or "")
    url_match = None
    if href:
        url_match = NOTICE_NUMBER.search(unquote(urlparse(href).path))
    # Prefer the file URL when the TOC number cell disagrees with the slug.
    if url_match and (
        not text_match or url_match.group(1).upper() != text_match.group(1).upper()
    ):
        return f"BHIN-{url_match.group(1).upper()}"
    if text_match:
        return f"BHIN-{text_match.group(1).upper()}"
    if href:
        stem = Path(unquote(urlparse(href).path)).stem
        stem = re.sub(r"-pdf$", "", stem, flags=re.IGNORECASE)
        stem = SAFE_NAME.sub("-", stem).strip("-")
        if stem:
            return stem
    cleaned = SAFE_NAME.sub("-", (number_text or "notice").strip()).strip("-")
    return cleaned or "notice"


def rag_filename(slug: str, issued: str, source_url: str, kind: str = "notice") -> str:
    """Build a filename compatible with document_rag.versions.parse_filename."""
    date_stamp = version_date(issued) or "00000000"
    # Encode notice id in the version triple so each BHIN is its own family/version.
    parts = re.findall(r"\d+", slug)
    if len(parts) >= 2:
        version = f"{int(parts[0])}.{int(parts[1])}.0"
    elif parts:
        version = f"{int(parts[0])}.0.0"
    else:
        version = "0.0.0"
    if kind == "notice":
        family = slug
    else:
        source_stem = Path(unquote(urlparse(source_url).path)).stem
        source_stem = re.sub(r"-pdf$", "", source_stem, flags=re.IGNORECASE)
        source_stem = SAFE_NAME.sub("-", source_stem).strip("-") or "attachment"
        family = f"{slug}-{source_stem}"
    return f"{family}-V.{version}-{date_stamp}.pdf"


def heading_before(node, names: set[str]):
    for element in node.find_all_previous(list(names)):
        return element
    return None


def scrape_toc(html: str, page_url: str = TOC_URL) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    by_key: dict[tuple[str, str], dict] = {}

    for table in soup.find_all("table"):
        topic_el = heading_before(table, {"h3", "h2"})
        topic = clean_text(topic_el.get_text(" ", strip=True) if topic_el else "")
        letter = ""
        for heading in table.find_all_previous("h2"):
            text = clean_text(heading.get_text(" ", strip=True))
            if len(text) == 1 and text.isalpha():
                letter = text.upper()
                break
        if topic_el and topic_el.name == "h2" and len(topic) == 1:
            # Prefer the nearest h3 for topic when the nearest heading is a letter.
            topic_el = heading_before(table, {"h3"})
            topic = clean_text(topic_el.get_text(" ", strip=True) if topic_el else "")

        for row in table.find_all("tr"):
            cells = row.find_all("td")
            if len(cells) < 3:
                continue
            number_cell, subject_cell, date_cell = cells[0], cells[1], cells[2]
            number_text = clean_text(number_cell.get_text(" ", strip=True))
            subject = clean_text(subject_cell.get_text(" ", strip=True))
            issued_raw = clean_text(date_cell.get_text(" ", strip=True))
            issued = parse_date(issued_raw)
            primary = next(
                (
                    a
                    for a in number_cell.find_all("a", href=True)
                    if is_pdf_href(a["href"])
                ),
                None,
            )
            primary_url = (
                normalize_url(page_url, primary["href"]) if primary else None
            )
            attachments = []
            related = []
            for anchor in subject_cell.find_all("a", href=True):
                href = normalize_url(page_url, anchor["href"])
                if not is_pdf_href(href):
                    continue
                if primary_url and href == primary_url:
                    continue
                label = clean_text(anchor.get_text(" ", strip=True))
                item = {"label": label, "url": href}
                if looks_like_attachment(label, href):
                    attachments.append(item)
                else:
                    related.append(item)
            slug = notice_slug(number_text, primary_url)
            key = (slug, primary_url or number_text)
            status = "available" if primary_url else "no-pdf"
            if re.search(r"rescind", number_text, re.IGNORECASE) or re.search(
                r"rescind", subject, re.IGNORECASE
            ):
                status = "rescinded" if not primary_url else "available"
            existing = by_key.get(key)
            if existing:
                if topic and topic not in existing["topics"]:
                    existing["topics"].append(topic)
                for bucket_name, items in (
                    ("attachments", attachments),
                    ("related_notices", related),
                ):
                    seen = {item["url"] for item in existing[bucket_name]}
                    for item in items:
                        if item["url"] not in seen:
                            existing[bucket_name].append(item)
                            seen.add(item["url"])
                continue
            by_key[key] = {
                "id": slug,
                "number": number_text,
                "subject": subject,
                "date": issued,
                "date_raw": issued_raw,
                "letter": letter,
                "topic": topic,
                "topics": [topic] if topic else [],
                "status": status,
                "source_url": primary_url,
                "attachments": attachments,
                "related_notices": related,
                "toc_url": page_url,
            }
    return list(by_key.values())


def open_browser_page(playwright, *, headed: bool = False):
    browser = playwright.chromium.launch(
        headless=not headed,
        args=["--disable-blink-features=AutomationControlled"],
    )
    context = browser.new_context(
        user_agent=USER_AGENT,
        viewport={"width": 1400, "height": 900},
        accept_downloads=True,
    )
    page = context.new_page()
    page.add_init_script(
        "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
    )
    return browser, page


def page_looks_blocked(html: str) -> bool:
    lower = html.lower()
    if "table" in lower and "/file/" in lower:
        return False
    return "incapsula" in lower or len(html) < 10_000


def warm_toc_session(page, page_url: str = TOC_URL, attempts: int = 5) -> str:
    """Load the TOC until Imperva lets the real HTML through."""
    last_html = ""
    for attempt in range(1, attempts + 1):
        page.goto(page_url, wait_until="domcontentloaded", timeout=90_000)
        page.wait_for_timeout(2000)
        last_html = page.content()
        link_count = page.locator("table td a[href*='/file/']").count()
        print(f"TOC warm-up {attempt}/{attempts}: {link_count} file links")
        if link_count > 0 and not page_looks_blocked(last_html):
            return last_html
        time.sleep(2 * attempt)
    raise RuntimeError(
        "BHIN table of contents did not load (bot protection or empty page)."
    )


def fetch_toc_html(
    page_url: str,
    *,
    headed: bool = False,
    attempts: int = 5,
) -> str:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser, page = open_browser_page(playwright, headed=headed)
        try:
            return warm_toc_session(page, page_url=page_url, attempts=attempts)
        finally:
            browser.close()


def download_pdf(
    page,
    url: str,
    destination: Path,
    *,
    attempts: int = 4,
) -> dict:
    last_error: Exception | None = None
    context = page.context
    for attempt in range(1, attempts + 1):
        try:
            response = context.request.get(url, max_redirects=10, timeout=120_000)
            body = response.body()
            content_type = (response.headers.get("content-type") or "").lower()
            if response.status != 200 or (
                b"%PDF" not in body[:1024] and "pdf" not in content_type
            ):
                raise RuntimeError(
                    f"HTTP {response.status} content-type={content_type!r} "
                    f"bytes={len(body)}"
                )
            destination.write_bytes(body)
            return {
                "status": "downloaded",
                "bytes": len(body),
                "final_url": response.url,
            }
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            print(f"  retry {attempt}/{attempts} for {destination.name}: {exc}")
            # Bot challenges often clear after another TOC visit.
            try:
                warm_toc_session(page, attempts=3)
            except Exception as warm_exc:  # noqa: BLE001
                print(f"  re-warm failed: {warm_exc}")
            time.sleep(2 * attempt)
    assert last_error is not None
    raise last_error


def download_pdfs(
    records: list[dict],
    output_dir: Path,
    delay_seconds: float,
    skip_existing: bool,
    *,
    headed: bool = False,
) -> list[dict]:
    from playwright.sync_api import sync_playwright

    output_dir.mkdir(parents=True, exist_ok=True)
    downloads: list[dict] = []

    with sync_playwright() as playwright:
        browser, page = open_browser_page(playwright, headed=headed)
        warm_toc_session(page)
        fetched_urls: dict[str, dict] = {}

        for index, record in enumerate(records, start=1):
            targets = []
            if record.get("source_url"):
                targets.append(("notice", record["source_url"]))
            for attachment in record.get("attachments") or []:
                targets.append(("attachment", attachment["url"]))

            saved_files = []
            for kind, url in targets:
                if url in fetched_urls:
                    reused = dict(fetched_urls[url])
                    reused["kind"] = kind
                    saved_files.append(reused)
                    downloads.append(reused)
                    continue
                filename = rag_filename(
                    record["id"], record.get("date") or "", url, kind=kind
                )
                destination = output_dir / filename
                try:
                    relative = str(destination.relative_to(project_root()))
                except ValueError:
                    relative = str(destination)
                item = {
                    "url": url,
                    "kind": kind,
                    "filename": filename,
                    "path": relative,
                }
                if skip_existing and destination.exists() and destination.stat().st_size > 0:
                    item["status"] = "skipped"
                    item["bytes"] = destination.stat().st_size
                    fetched_urls[url] = item
                    saved_files.append(item)
                    downloads.append(item)
                    continue
                try:
                    item.update(download_pdf(page, url, destination))
                    print(
                        f"[{index}/{len(records)}] {filename} "
                        f"({item.get('bytes', 0)} bytes)"
                    )
                except Exception as exc:  # noqa: BLE001 - keep downloading the rest
                    item["status"] = "error"
                    item["error"] = str(exc)
                    print(f"[{index}/{len(records)}] FAILED {filename}: {exc}")
                fetched_urls[url] = item
                saved_files.append(item)
                downloads.append(item)
                if delay_seconds > 0:
                    time.sleep(delay_seconds)

            record["files"] = saved_files
            record["filename"] = next(
                (
                    item["filename"]
                    for item in saved_files
                    if item.get("kind") == "notice"
                    and item.get("status") in {"downloaded", "skipped"}
                ),
                None,
            )

        browser.close()
    return downloads


def write_catalog(records: list[dict], catalog_path: Path, page_url: str) -> None:
    catalog_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "source": page_url,
        "scraped_at": datetime.now(UTC).isoformat(),
        "document_family": "Behavioral Health Information Notice",
        "count": len(records),
        "notices": records,
    }
    catalog_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def parser() -> argparse.ArgumentParser:
    root = project_root()
    command = argparse.ArgumentParser(
        description="Scrape DHCS BHIN table of contents and download PDFs into data/bhin/."
    )
    command.add_argument(
        "--url",
        default=TOC_URL,
        help="Table of contents URL",
    )
    command.add_argument(
        "--html",
        type=Path,
        help="Optional saved TOC HTML to parse instead of fetching live",
    )
    command.add_argument(
        "--output-dir",
        type=Path,
        default=root / "data" / "bhin",
        help="Directory for PDFs (default: data/bhin)",
    )
    command.add_argument(
        "--catalog",
        type=Path,
        default=None,
        help="Metadata JSON path (default: <output-dir>/catalog.json)",
    )
    command.add_argument(
        "--delay",
        type=float,
        default=0.35,
        help="Pause between PDF downloads in seconds",
    )
    command.add_argument(
        "--metadata-only",
        action="store_true",
        help="Scrape and write catalog.json without downloading PDFs",
    )
    command.add_argument(
        "--force",
        action="store_true",
        help="Re-download PDFs even when the target file already exists",
    )
    command.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Download PDFs for only the first N notices (0 = all)",
    )
    command.add_argument(
        "--headed",
        action="store_true",
        help="Show the Chromium window (sometimes helps with bot protection)",
    )
    command.add_argument(
        "--skip-supersession",
        action="store_true",
        help="Do not build supersession chains after download",
    )
    return command


def run_supersession_step(output_dir: Path, catalog_path: Path, html: str | None) -> None:
    """Build PDF/TOC supersession chains into the BHIN data folder."""
    from bhin_supersession import run_supersession

    toc_path = output_dir / "toc.html"
    if html and not toc_path.exists():
        toc_path.write_text(html, encoding="utf-8")
    print("Building supersession chains from local PDFs...")
    run_supersession(
        pdf_dir=output_dir,
        out_dir=output_dir,
        html_path=toc_path if toc_path.exists() else None,
        catalog_path=catalog_path,
    )


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    output_dir = args.output_dir
    catalog_path = args.catalog or (output_dir / "catalog.json")
    toc_cache = output_dir / "toc.html"
    page_url = args.url

    if args.html:
        html = args.html.read_text(encoding="utf-8")
    else:
        print(f"Fetching table of contents: {args.url}")
        try:
            html = fetch_toc_html(args.url, headed=args.headed)
            output_dir.mkdir(parents=True, exist_ok=True)
            toc_cache.write_text(html, encoding="utf-8")
            print(f"Cached TOC HTML: {toc_cache}")
        except RuntimeError as exc:
            if catalog_path.exists() and args.metadata_only is False:
                print(f"Live TOC fetch failed ({exc}); using existing catalog.")
                payload = json.loads(catalog_path.read_text(encoding="utf-8"))
                records = payload.get("notices") or []
                if not records:
                    raise
                print(f"Loaded {len(records)} notices from {catalog_path}")
                download_records = records
                if args.limit and args.limit > 0:
                    download_records = records[: args.limit]
                    print(
                        f"Limiting downloads to first {len(download_records)} notices"
                    )
                download_pdfs(
                    download_records,
                    output_dir=output_dir,
                    delay_seconds=args.delay,
                    skip_existing=not args.force,
                    headed=args.headed,
                )
                write_catalog(records, catalog_path, page_url=page_url)
                print(f"Wrote catalog: {catalog_path}")
                print(f"PDFs directory: {output_dir}")
                if not args.skip_supersession:
                    run_supersession_step(output_dir, catalog_path, html=None)
                print("Next: uv run document-rag ingest --data-dir data/bhin")
                return 0
            if toc_cache.exists():
                print(f"Live TOC fetch failed ({exc}); using {toc_cache}")
                html = toc_cache.read_text(encoding="utf-8")
            else:
                raise

    records = scrape_toc(html, page_url=page_url)
    if not records:
        raise SystemExit("No BHIN rows found in the table of contents HTML.")

    print(f"Scraped {len(records)} notices")
    pdf_urls = {
        record["source_url"]
        for record in records
        if record.get("source_url")
    }
    for record in records:
        for attachment in record.get("attachments") or []:
            pdf_urls.add(attachment["url"])
    print(f"Unique PDF links (notices + attachments): {len(pdf_urls)}")

    download_records = records
    if args.limit and args.limit > 0:
        download_records = records[: args.limit]
        print(f"Limiting downloads to first {len(download_records)} notices")

    if not args.metadata_only:
        download_pdfs(
            download_records,
            output_dir=output_dir,
            delay_seconds=args.delay,
            skip_existing=not args.force,
            headed=args.headed,
        )

    write_catalog(records, catalog_path, page_url=page_url)
    print(f"Wrote catalog: {catalog_path}")
    print(f"PDFs directory: {output_dir}")
    if not args.skip_supersession and not args.metadata_only:
        run_supersession_step(output_dir, catalog_path, html=html)
    elif not args.skip_supersession and args.metadata_only and toc_cache.exists():
        # Catalog-only refresh can still rebuild chains from already-downloaded PDFs.
        run_supersession_step(output_dir, catalog_path, html=html)
    print("Next: uv run document-rag ingest --data-dir data/bhin")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
