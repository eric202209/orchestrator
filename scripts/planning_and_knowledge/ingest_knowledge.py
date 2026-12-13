#!/usr/bin/env python3
"""Ingest knowledge documents into SQLite + Qdrant.

Scans docs/, CONTEXT.md, and knowledge/ for markdown/JSON files with
frontmatter metadata. Idempotent: skips files whose content hasn't changed.

Usage:
    python scripts/planning_and_knowledge/ingest_knowledge.py
    python scripts/planning_and_knowledge/ingest_knowledge.py --source-dir /path/to/repo
    python scripts/planning_and_knowledge/ingest_knowledge.py --qdrant-url :memory:
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import warnings
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _runtime_dependencies():
    from app.config import settings
    from app.database import SessionLocal
    from app.models import KnowledgeItem
    from app.services.knowledge.knowledge_service import KnowledgeService
    from app.services.knowledge.knowledge_sync_service import KnowledgeSyncService

    return settings, SessionLocal, KnowledgeItem, KnowledgeService, KnowledgeSyncService


# ---------------------------------------------------------------------------
# Frontmatter parsing
# ---------------------------------------------------------------------------


def _parse_markdown(text: str) -> tuple[dict, str]:
    """Return (frontmatter_dict, body) from a markdown string.

    Returns ({}, text) when no frontmatter block is present.
    """
    if not text.startswith("---"):
        return {}, text
    end = text.find("\n---", 3)
    if end == -1:
        return {}, text
    fm_block = text[3:end].strip()
    body = text[end + 4 :].strip()
    try:
        fm = yaml.safe_load(fm_block) or {}
    except yaml.YAMLError as exc:
        warnings.warn(f"YAML parse error in frontmatter: {exc}")
        fm = {}
    return fm, body


def _sha256(content: str) -> str:
    return hashlib.sha256(content.encode()).hexdigest()


# ---------------------------------------------------------------------------
# File discovery
# ---------------------------------------------------------------------------


def _collect_files(source_dir: Path) -> list[Path]:
    files: list[Path] = []

    # CONTEXT.md at repo root
    ctx = source_dir / "CONTEXT.md"
    if ctx.exists():
        files.append(ctx)

    # All markdown files under docs/
    docs_dir = source_dir / "docs"
    if docs_dir.exists():
        files.extend(sorted(docs_dir.rglob("*.md")))

    # knowledge/ directory — markdown + JSON
    knowledge_dir = source_dir / "knowledge"
    knowledge_dir.mkdir(exist_ok=True)
    for suffix in ("*.md", "*.json"):
        files.extend(sorted(knowledge_dir.rglob(suffix)))

    return files


# ---------------------------------------------------------------------------
# Per-file processing
# ---------------------------------------------------------------------------


def _process_markdown(path: Path, source_dir: Path) -> Optional[dict]:
    text = path.read_text(encoding="utf-8")
    fm, body = _parse_markdown(text)

    knowledge_type = fm.get("type")
    if not knowledge_type:
        warnings.warn(
            f"SKIP {path.relative_to(source_dir)}: missing 'type' in frontmatter"
        )
        return None

    applies_to = fm.get("applies_to")
    title = fm.get("title")
    if not applies_to or not title:
        warnings.warn(
            f"SKIP {path.relative_to(source_dir)}: missing required frontmatter field(s) "
            f"({'applies_to' if not applies_to else 'title'})"
        )
        return None

    if isinstance(applies_to, str):
        applies_to = [applies_to]

    return {
        "title": title,
        "content": body or text,
        "source_path": str(path.relative_to(source_dir)),
        "knowledge_type": knowledge_type,
        "tags": fm.get("tags") or [],
        "project_scope": fm.get("project_scope"),
        "applies_to": applies_to,
        "failure_signature": fm.get("failure_signature"),
        "tool_name": fm.get("tool_name"),
        "priority": int(fm.get("priority", 0)),
    }


def _process_json(path: Path, source_dir: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        warnings.warn(f"SKIP {path.relative_to(source_dir)}: JSON parse error: {exc}")
        return None

    required = ("title", "content", "knowledge_type", "applies_to")
    missing = [f for f in required if not data.get(f)]
    if missing:
        warnings.warn(
            f"SKIP {path.relative_to(source_dir)}: missing required field(s): {missing}"
        )
        return None

    data.setdefault("source_path", str(path.relative_to(source_dir)))
    data.setdefault("tags", [])
    data.setdefault("priority", 0)
    return data


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def run(
    source_dir: Path,
    db_url: str,
    qdrant_url: str,
    *,
    allow_existing_source_paths: set[str] | None = None,
) -> None:
    settings, SessionLocal, KnowledgeItem, KnowledgeService, KnowledgeSyncService = (
        _runtime_dependencies()
    )
    svc = KnowledgeService(
        qdrant_url=qdrant_url,
        collection_name=settings.QDRANT_COLLECTION_NAME,
    )
    db = SessionLocal()

    files = _collect_files(source_dir)
    persisted = indexed = skipped = errors = 0
    sync = KnowledgeSyncService(svc)

    try:
        for path in files:
            rel = path.relative_to(source_dir)
            try:
                if path.suffix == ".json":
                    data = _process_json(path, source_dir)
                else:
                    data = _process_markdown(path, source_dir)

                if data is None:
                    skipped += 1
                    continue

                content = data["content"]
                checksum = _sha256(content)
                source_path = data["source_path"]

                matches = (
                    db.query(KnowledgeItem)
                    .filter(KnowledgeItem.source_path == source_path)
                    .all()
                )
                if len(matches) > 1:
                    warnings.warn(
                        f"REFUSE {rel}: multiple Knowledge records share source_path; ownership is ambiguous"
                    )
                    errors += 1
                    continue
                existing = matches[0] if matches else None
                if (
                    existing
                    and existing.checksum != checksum
                    and existing.checksum is not None
                    and source_path not in (allow_existing_source_paths or set())
                ):
                    warnings.warn(
                        f"REFUSE {rel}: existing Knowledge record ownership cannot be established; changed seed was not applied"
                    )
                    errors += 1
                    continue
                if (
                    existing
                    and existing.checksum == checksum
                    and existing.sync_status == "synced"
                    and existing.last_synced_at is not None
                ):
                    print(f"  unchanged  {rel}")
                    skipped += 1
                    continue

                # New or changed — upsert SQLite record
                stale = existing
                content_changed = stale is None or stale.checksum != checksum
                if stale:
                    if content_changed:
                        for k, v in data.items():
                            setattr(stale, k, v)
                        stale.checksum = checksum
                        stale.version = (stale.version or 1) + 1
                    item = stale
                else:
                    item = KnowledgeItem(**data, checksum=checksum)
                    db.add(item)

                # Persist content and retry state atomically before touching
                # vectors. An identical but incomplete item remains retryable.
                if (
                    content_changed
                    or item.sync_status != "synced"
                    or item.last_synced_at is None
                ):
                    item.sync_status = "dirty"
                if content_changed or item.sync_required_at is None:
                    item.sync_required_at = datetime.now(timezone.utc)
                item.last_sync_error = None
                db.commit()
                persisted += 1
                try:
                    sync.sync(db, item.id)
                except Exception as embed_exc:
                    warnings.warn(f"WARN {rel}: vector embedding skipped: {embed_exc}")
                    errors += 1
                    continue
                print(f"  indexed    {rel}")
                indexed += 1

            except Exception as exc:
                db.rollback()
                warnings.warn(f"ERROR {rel}: {exc}")
                errors += 1
    finally:
        db.close()

    print(
        f"\nDone. persisted={persisted} indexed={indexed} "
        f"skipped={skipped} failed={errors}"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Ingest knowledge documents")
    parser.add_argument(
        "--source-dir",
        type=Path,
        default=REPO_ROOT,
        help="Repo root to scan (default: repo root)",
    )
    parser.add_argument(
        "--db-url",
        default=None,
        help="SQLAlchemy DB URL (default: from config)",
    )
    parser.add_argument(
        "--qdrant-url",
        default=None,
        help="Qdrant URL or ':memory:' (default: from config)",
    )
    parser.add_argument(
        "--allow-existing-source-path",
        action="append",
        default=[],
        metavar="PATH",
        help=(
            "Explicitly permit changed content for one reviewed source_path. "
            "Duplicate rows for that path remain refused."
        ),
    )
    args = parser.parse_args()
    settings, _, _, _, _ = _runtime_dependencies()
    run(
        source_dir=args.source_dir,
        db_url=args.db_url or settings.DATABASE_URL,
        qdrant_url=args.qdrant_url or settings.QDRANT_URL,
        allow_existing_source_paths=set(args.allow_existing_source_path),
    )


if __name__ == "__main__":
    main()
