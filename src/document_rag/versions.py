"""Version metadata parsed from PDF filenames."""

import json
import re
from pathlib import Path

FILENAME_VERSION = re.compile(
    r"^(?P<family>.+)-V\.(?P<version>\d+\.\d+\.\d+)-(?P<date>\d{6}(?:\d{2})?)$",
    re.IGNORECASE,
)
MENTIONED_VERSION = re.compile(r"\b(\d+\.\d+\.\d+)\b")
CHANGE_QUESTION = re.compile(
    r"\b(chang\w*|differ\w*|revis\w*|between versions|what was (?:added|removed|updated))\b",
    re.IGNORECASE,
)
BHIN_FILENAME_NOTICE = re.compile(
    r"^BHIN-(?P<nid>\d{2}-\d{2,3}[ER]?)(?:-|$)", re.IGNORECASE
)


def parse_filename(filename):
    stem = Path(filename).stem
    match = FILENAME_VERSION.match(stem)
    if not match:
        return {"family": stem, "version": "", "version_date": "", "sort_key": ()}
    version = match.group("version")
    return {
        "family": match.group("family").strip(),
        "version": version,
        "version_date": match.group("date"),
        "sort_key": tuple(int(part) for part in version.split(".")),
    }


def annotate_versions(documents):
    groups = {}
    for doc in documents:
        doc.update(parse_filename(doc["filename"]))
        groups.setdefault(doc["family"], []).append(doc)
    for group in groups.values():
        group.sort(key=lambda item: (item["sort_key"], item["version_date"]))
        latest = group[-1]["version"]
        for doc in group:
            doc["is_latest"] = 1 if not latest or doc["version"] == latest else 0
    return documents


def bhin_notice_id(filename: str) -> str | None:
    match = BHIN_FILENAME_NOTICE.match(Path(filename).stem)
    return match.group("nid").upper() if match else None


def load_bhin_supersession_status(data_dir: Path) -> dict[str, str]:
    """Map BHIN notice ids to current|superseded from supersession.json."""
    path = Path(data_dir) / "supersession.json"
    if not path.exists():
        return {}
    payload = json.loads(path.read_text(encoding="utf-8"))
    status_by_key: dict[str, str] = {}
    for notice in payload.get("notices") or []:
        status = notice.get("status") or ""
        if status not in {"current", "superseded"}:
            continue
        keys = {
            notice.get("id"),
            notice.get("catalog_id"),
            f"BHIN-{notice['id']}" if notice.get("id") else None,
        }
        for key in keys:
            if not key:
                continue
            status_by_key[key] = status
            status_by_key[str(key).upper()] = status
    return status_by_key


def apply_bhin_supersession(documents, data_dir):
    """Prefer current BHIN notices in default retrieval when supersession.json exists."""
    status_by_key = load_bhin_supersession_status(data_dir)
    if not status_by_key:
        return documents
    for doc in documents:
        nid = bhin_notice_id(doc.get("filename") or "")
        family = doc.get("family") or ""
        status = (
            status_by_key.get(nid or "")
            or status_by_key.get(f"BHIN-{nid}" if nid else "")
            or status_by_key.get(family)
            or status_by_key.get(family.upper())
        )
        if status == "superseded":
            doc["is_latest"] = 0
            doc["supersession_status"] = "superseded"
        elif status == "current":
            doc["is_latest"] = 1
            doc["supersession_status"] = "current"
    return documents


def sync_index_bhin_latest(index_dir, data_dir):
    """Patch is_latest on an existing index from supersession.json (no re-embed)."""
    import json
    import sqlite3

    import chromadb
    from chromadb.config import Settings

    from document_rag.config import RagError

    index_dir = Path(index_dir)
    data_dir = Path(data_dir)
    status_by_key = load_bhin_supersession_status(data_dir)
    if not status_by_key:
        raise RagError(f"No supersession.json status map under {data_dir}")

    pointer = index_dir / "current.json"
    generation = json.loads(pointer.read_text(encoding="utf-8"))["generation"]
    root = index_dir / generation
    db_path = root / "catalog.sqlite"
    chroma_path = root / "chroma"
    if not db_path.is_file() or not chroma_path.is_dir():
        raise RagError(f"Index generation missing under {root}")

    db = sqlite3.connect(db_path)
    db.row_factory = sqlite3.Row
    client = chromadb.PersistentClient(
        path=str(chroma_path.resolve()),
        settings=Settings(anonymized_telemetry=False),
    )
    collection = client.get_collection("documents")
    updated_docs = updated_chunks = 0
    try:
        rows = db.execute("SELECT id, filename, is_latest FROM documents").fetchall()
        for row in rows:
            nid = bhin_notice_id(row["filename"] or "")
            status = (
                status_by_key.get(nid or "")
                or status_by_key.get(f"BHIN-{nid}" if nid else "")
            )
            if status == "superseded":
                desired = 0
            elif status == "current":
                desired = 1
            else:
                continue
            if int(row["is_latest"] or 0) == desired:
                continue
            db.execute(
                "UPDATE documents SET is_latest = ? WHERE id = ?",
                (desired, row["id"]),
            )
            updated_docs += 1
            result = collection.get(
                where={"document_id": row["id"]},
                include=["metadatas"],
            )
            ids = result.get("ids") or []
            metas = result.get("metadatas") or []
            if not ids:
                continue
            for meta in metas:
                meta["is_latest"] = desired
            collection.update(ids=ids, metadatas=metas)
            updated_chunks += len(ids)
        db.commit()
    finally:
        db.close()
        client.close()
    return {
        "generation": generation,
        "documents_updated": updated_docs,
        "chunks_updated": updated_chunks,
    }


def is_change_question(question):
    return CHANGE_QUESTION.search(question) is not None


def scope_for_question(question, file_ids=None):
    """Return the document ids and Chroma filter for this question.

    Content questions search the latest version unless a version or file is named.
    Change questions search indexed section-change notes.
    """
    versions = MENTIONED_VERSION.findall(question)
    if is_change_question(question):
        where = {"kind": "change"}
        if len(versions) >= 2:
            where = {
                "$and": [
                    {"kind": "change"},
                    {"from_version": versions[0]},
                    {"to_version": versions[1]},
                ]
            }
        elif len(versions) == 1:
            where = {"$and": [{"kind": "change"}, {"to_version": versions[0]}]}
        return None, where
    if file_ids:
        return file_ids, {"kind": "content"}
    if len(versions) == 1:
        return None, {"$and": [{"kind": "content"}, {"version": versions[0]}]}
    return None, {"$and": [{"kind": "content"}, {"is_latest": 1}]}
