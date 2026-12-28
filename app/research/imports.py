"""Import contract for data collected outside the search APIs (implementation spec §6, P0-D).

Chrome-extension exports, X posts seen in a signed-in browser, Instagram
screen captures, YouTube Data API results and older CSV collections all
enter through one JSON/JSONL batch format:

    required: platform, content_type, captured_at, collection_method,
              one of external_id / url / evidence_asset_id,
              one of text / title
    optional: item_key, published_at, parent_external_id, parent_url, engagement,
              comment_total, query_id, screenshot_ref

Each batch is idempotent by (batch_id, item_key): sending it again changes
nothing. A document already found another way (search API, another import)
is not stored twice; the import row is kept as one more discovery path
(spec T04·T05). Login cookies and passwords are never part of a batch.

Period (spec §4, KST, end date inclusive): before the start → BACKGROUND,
after the end → AFTER_PERIOD, no date → UNKNOWN. A comment's date is judged
on its own, not by its video's (spec T06).
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import mimetypes
import re
import shutil
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, urlsplit

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import Connection, Engine, select

from app.orchestration.cache import cache_key, canonical_json
from app.orchestration.models import (
    research_assets,
    research_document_versions,
    research_documents,
    research_import_batches,
    research_import_items,
)
from app.orchestration.repository import Clock, _system_clock_ms
from app.search.deduplicator import normalize_url

KST = timezone(timedelta(hours=9))
URL_PLATFORMS = {"news", "blog", "cafe", "community", "web"}
PLATFORMS = URL_PLATFORMS | {"youtube", "x", "instagram"}
COMMENT_TYPES = {"comment", "reply"}
CONTENT_TYPES = {"article", "post", "video", "comment", "reply", "capture"}


class ImportItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    platform: str
    content_type: str
    captured_at: AwareDatetime
    collection_method: str = Field(min_length=1)
    external_id: Optional[str] = None
    url: Optional[str] = None
    evidence_asset_id: Optional[str] = None
    title: Optional[str] = None
    text: Optional[str] = None
    item_key: Optional[str] = None
    published_at: Optional[AwareDatetime] = None
    parent_external_id: Optional[str] = None
    parent_url: Optional[str] = None
    engagement: Optional[dict[str, Any]] = None
    comment_total: Optional[int] = None  # comments the platform shows; collected ones are separate items
    query_id: Optional[str] = None
    screenshot_ref: Optional[str] = None

    @model_validator(mode="after")
    def _check(self) -> "ImportItem":
        self.platform = self.platform.strip().lower()
        self.content_type = self.content_type.strip().lower()
        if self.platform not in PLATFORMS:
            raise ValueError(f"unknown platform {self.platform!r}")
        if self.content_type not in CONTENT_TYPES:
            raise ValueError(f"unknown content_type {self.content_type!r}")
        if not (self.external_id or self.url or self.evidence_asset_id):
            raise ValueError("one of external_id, url, evidence_asset_id is required")
        if not ((self.text or "").strip() or (self.title or "").strip()):
            raise ValueError("text or title is required")
        return self


def identity(item: ImportItem) -> tuple[str, str, bool]:
    """(platform, external_key, uncertain). The same post from any path must map to the same key."""

    def text_key(*parts: Any) -> str:
        return cache_key(parts=[p for p in parts])[:32]

    p, comment = item.platform, item.content_type in COMMENT_TYPES
    if p == "youtube":
        if comment:
            key = item.external_id or text_key(_youtube_id(item.parent_url) or item.parent_external_id,
                                               item.published_at, item.text)
            return "youtube_comment", key, item.external_id is None
        video = item.external_id or _youtube_id(item.url)
        if video:
            return "youtube", video, False
    elif p == "x":
        post = item.external_id or _match(r"/status(?:es)?/(\d+)", item.url)
        if post:
            return ("x_reply" if comment else "x"), post, False
    elif p == "instagram":
        if comment:
            key = item.external_id or text_key(item.parent_url or item.parent_external_id, item.published_at, item.text)
            return "instagram_comment", key, item.external_id is None
        code = item.external_id or _match(r"/(?:p|reel|tv)/([\w-]+)", item.url)
        if code:
            return "instagram", code, False
    elif p in URL_PLATFORMS:
        if comment:
            key = item.external_id or text_key(normalize_url(item.parent_url or ""), item.published_at, item.text)
            return "web_comment", key, item.external_id is None
        if item.url:
            return "web", normalize_url(item.url), False
    # only a capture (or an id the platform rules cannot read): identity is a guess, a person checks it
    return f"{p}_capture", text_key(item.evidence_asset_id, item.title, item.text), True


def parent_identity(item: ImportItem) -> Optional[tuple[str, str]]:
    if item.content_type not in COMMENT_TYPES:
        return None
    if item.platform == "youtube":
        video = item.parent_external_id or _youtube_id(item.parent_url)
        return ("youtube", video) if video else None
    if item.platform == "x":
        post = item.parent_external_id or _match(r"/status(?:es)?/(\d+)", item.parent_url)
        return ("x", post) if post else None
    if item.platform == "instagram":
        code = item.parent_external_id or _match(r"/(?:p|reel|tv)/([\w-]+)", item.parent_url)
        return ("instagram", code) if code else None
    if item.parent_url:
        return "web", normalize_url(item.parent_url)
    return None


def period_of(published: Optional[datetime], start: date, end: date) -> str:
    if published is None:
        return "UNKNOWN"
    day = published.astimezone(KST).date()
    if day < start:
        return "BACKGROUND"
    if day > end:
        return "AFTER_PERIOD"
    return "IN_PERIOD"


def document_type(item: ImportItem) -> str:
    base = {"news": "NEWS", "blog": "BLOG", "cafe": "CAFE", "community": "COMMUNITY", "web": "WEB",
            "youtube": "YOUTUBE", "x": "X", "instagram": "INSTAGRAM"}[item.platform]
    return f"{base}_COMMENT" if item.content_type in COMMENT_TYPES else base


class AssetStore:
    """Capture files, content-addressed by SHA-256 (spec §6: keep the original and its hash)."""

    def __init__(self, engine: Engine, root: Path, *, clock: Clock = _system_clock_ms) -> None:
        self._engine, self.root, self._clock = engine, Path(root), clock

    def add(self, path: Path) -> str:
        path = Path(path)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        target = self.root / digest[:2] / f"{digest}{path.suffix.lower()}"
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(target.name + ".tmp")
            shutil.copyfile(path, tmp)
            tmp.replace(target)
        with self._engine.begin() as conn:
            exists = conn.execute(select(research_assets.c.id).where(research_assets.c.id == digest)).scalar_one_or_none()
            if exists is None:
                conn.execute(research_assets.insert().values(
                    id=digest, path=str(target.relative_to(self.root)), mime=mimetypes.guess_type(path.name)[0],
                    size=path.stat().st_size, original_name=path.name, created_at_ms=self._clock()))
        return digest


class ImportRepository:
    """The only writer of import batches/items; adds documents the same way the search pages do."""

    def __init__(self, engine: Engine, *, clock: Clock = _system_clock_ms) -> None:
        self._engine, self._clock = engine, clock

    def import_batch(self, run_id: str, issue_id: str, batch_id: str, rows: list[dict[str, Any]], *,
                     purpose: str, start: date, end: date, source: Optional[str] = None) -> list[dict[str, Any]]:
        """Import rows in one transaction. Returns one result per row: accepted / rejected / duplicate."""

        now = self._clock()
        results = []
        with self._engine.begin() as conn:
            owner = conn.execute(select(research_import_batches.c.run_id).where(
                research_import_batches.c.id == batch_id)).scalar_one_or_none()
            if owner is not None and owner != run_id:
                # otherwise every row would read as a duplicate and the new run would silently get nothing
                raise ValueError(f"batch {batch_id} already belongs to run {owner}; use another --batch-id")
            if owner is None:
                conn.execute(research_import_batches.insert().values(
                    id=batch_id, run_id=run_id, issue_id=issue_id, purpose=purpose, source=source, received_at_ms=now))
            for index, row in enumerate(rows):
                results.append(self._one(conn, batch_id, index, row, start, end, now))
        return results

    def _one(self, conn: Connection, batch_id: str, index: int, row: dict[str, Any], start: date, end: date,
             now: int) -> dict[str, Any]:
        item_key = str(row.get("item_key") or "").strip() or f"row-{index}:{cache_key(row=row)[:16]}"
        previous = conn.execute(select(research_import_items).where(
            research_import_items.c.batch_id == batch_id, research_import_items.c.item_key == item_key)).mappings().first()
        if previous is not None:
            return {"item_key": item_key, "status": "duplicate", "document_id": previous["document_id"],
                    "reason": "item already imported in this batch"}
        try:
            item = ImportItem.model_validate(row)
        except ValidationError as exc:
            reason = "; ".join(e["msg"] for e in exc.errors())[:500]
            conn.execute(research_import_items.insert().values(
                batch_id=batch_id, item_key=item_key, status="REJECTED", reason=reason, received_at_ms=now))
            return {"item_key": item_key, "status": "rejected", "reason": reason}

        platform, key, uncertain = identity(item)
        parent = parent_identity(item)
        parent_id = self._document_id(conn, *parent) if parent else None
        document_id, created = self._upsert_document(conn, item, platform, key, parent_id, now)
        period = period_of(item.published_at, start, end)
        conn.execute(research_import_items.insert().values(
            batch_id=batch_id, item_key=item_key, status="ACCEPTED", document_id=document_id, platform=item.platform,
            content_type=item.content_type, collection_method=item.collection_method, period=period,
            identity_uncertain=int(uncertain), received_at_ms=now,
            reason=None if created else "merged with an existing document"))
        return {"item_key": item_key, "status": "accepted", "document_id": document_id, "merged": not created,
                "period": period, "identity_uncertain": uncertain, "parent_found": parent is None or parent_id is not None}

    def _document_id(self, conn: Connection, platform: str, key: str) -> Optional[str]:
        return conn.execute(select(research_documents.c.id).where(
            research_documents.c.platform == platform, research_documents.c.external_key == key)).scalar_one_or_none()

    def _upsert_document(self, conn: Connection, item: ImportItem, platform: str, key: str,
                         parent_id: Optional[str], now: int) -> tuple[str, bool]:
        title, text = (item.title or "").strip(), (item.text or "").strip()
        content_hash = cache_key(title=title, text=text)
        document_id = self._document_id(conn, platform, key)
        created = document_id is None
        if created:
            document_id = uuid.uuid4().hex
            conn.execute(research_documents.insert().values(
                id=document_id, platform=platform, external_key=key, canonical_url=item.url, type=document_type(item),
                published_at_ms=_ms(item.published_at), collected_at_ms=now, content_hash=content_hash,
                parent_id=parent_id))
        elif parent_id is not None:
            conn.execute(research_documents.update().where(
                research_documents.c.id == document_id, research_documents.c.parent_id.is_(None)).values(parent_id=parent_id))
        meta = {k: v for k, v in {"engagement": item.engagement, "comment_total": item.comment_total,
                                   "evidence_asset_id": item.evidence_asset_id, "screenshot_ref": item.screenshot_ref,
                                   "collection_method": item.collection_method}.items() if v is not None}
        exists = conn.execute(select(research_document_versions.c.id).where(
            research_document_versions.c.document_id == document_id,
            research_document_versions.c.content_hash == content_hash)).scalar_one_or_none()
        if exists is None:
            conn.execute(research_document_versions.insert().values(
                document_id=document_id, content_hash=content_hash, title=title, text=text, raw_ref=None,
                created_at_ms=now, meta_json=canonical_json(meta)))
        return document_id, created

    # ------------------------------------------------------------------ reads
    def items(self, run_id: str) -> list[dict[str, Any]]:
        b, i = research_import_batches, research_import_items
        with self._engine.connect() as conn:
            rows = conn.execute(select(i, b.c.run_id, b.c.issue_id, b.c.purpose).join(b, b.c.id == i.c.batch_id)
                                .where(b.c.run_id == run_id).order_by(i.c.received_at_ms, i.c.item_key)).mappings().all()
        return [dict(r) for r in rows]

    def analysis_documents(self, run_id: str) -> tuple[list[tuple[str, "SearchResult"]], dict[str, int]]:
        """Imported documents for analysis: accepted, in the period or undated (held), once per document.

        Returned as search results (provider IMPORT) so the reaction pipeline treats them like any post.
        The second value counts what was left out by period (BACKGROUND, AFTER_PERIOD).
        """

        from app.search.schemas import SearchChannel, SearchProvider, SearchResult

        b, i, d, v = research_import_batches, research_import_items, research_documents, research_document_versions
        with self._engine.connect() as conn:
            rows = conn.execute(select(i.c.document_id, i.c.period, i.c.collection_method, d.c.platform, d.c.external_key,
                                       d.c.canonical_url, d.c.type, d.c.published_at_ms)
                                .join(b, b.c.id == i.c.batch_id).join(d, d.c.id == i.c.document_id)
                                .where(b.c.run_id == run_id, i.c.status == "ACCEPTED")
                                .order_by(i.c.received_at_ms, i.c.item_key)).all()
            texts = {}
            for row in conn.execute(select(v.c.document_id, v.c.title, v.c.text).order_by(v.c.id)).all():
                texts[row.document_id] = (row.title, row.text)  # latest version wins
        out, skipped, seen = [], {}, set()
        for row in rows:
            if row.document_id in seen:
                continue
            seen.add(row.document_id)
            if row.period not in ("IN_PERIOD", "UNKNOWN"):
                key = f"import_{row.period.lower()}"
                skipped[key] = skipped.get(key, 0) + 1
                continue
            title, text = texts.get(row.document_id, ("", ""))
            channel = SearchChannel(row.type.removesuffix("_COMMENT"))
            published = datetime.fromtimestamp(row.published_at_ms / 1000, tz=timezone.utc) if row.published_at_ms else None
            out.append((row.document_id, SearchResult(
                provider=SearchProvider.IMPORT, channel=channel, query=row.collection_method or "import", sort="import",
                title=title or text[:60], snippet=text or title,
                url=row.canonical_url or f"https://import.local/{row.platform}/{row.external_key}",
                published_at=published, rank=0)))
        return out, skipped

    def accepted_count(self, run_id: str, channel: str) -> int:
        """Accepted items whose document type is ``channel`` (e.g. CAFE) or its comments."""

        b, i, d = research_import_batches, research_import_items, research_documents
        with self._engine.connect() as conn:
            types = conn.execute(select(d.c.type).join(i, i.c.document_id == d.c.id).join(b, b.c.id == i.c.batch_id)
                                 .where(b.c.run_id == run_id, i.c.status == "ACCEPTED")).scalars().all()
        return sum(1 for t in types if t == channel or t == f"{channel}_COMMENT")


# ------------------------------------------------------------- converters
def youtube_api_items(videos: list[dict[str, Any]], comment_threads: list[dict[str, Any]], *,
                      captured_at: datetime) -> list[dict[str, Any]]:
    """YouTube Data API v3 ``videos.list`` and ``commentThreads.list`` items → import rows."""

    rows = []
    for v in videos:
        sn, st = v.get("snippet", {}), v.get("statistics", {})
        rows.append({
            "item_key": f"yt-video-{v['id']}", "platform": "youtube", "content_type": "video",
            "external_id": v["id"], "url": f"https://www.youtube.com/watch?v={v['id']}",
            "title": sn.get("title"), "text": sn.get("description") or None, "published_at": sn.get("publishedAt"),
            "captured_at": captured_at.isoformat(), "collection_method": "youtube_api",
            "engagement": {k: int(st[k]) for k in ("viewCount", "likeCount") if k in st},
            "comment_total": int(st["commentCount"]) if "commentCount" in st else None,
        })
    for t in comment_threads:
        top = t["snippet"]["topLevelComment"]
        sn = top["snippet"]
        rows.append({
            "item_key": f"yt-comment-{top['id']}", "platform": "youtube", "content_type": "comment",
            "external_id": top["id"], "parent_external_id": t["snippet"].get("videoId") or sn.get("videoId"),
            "text": sn.get("textOriginal") or sn.get("textDisplay"), "published_at": sn.get("publishedAt"),
            "captured_at": captured_at.isoformat(), "collection_method": "youtube_api",
            "engagement": {"likeCount": int(sn.get("likeCount", 0)), "replies": int(t["snippet"].get("totalReplyCount", 0))},
        })
    return rows


def youtube_csv_items(videos_csv: Path, comments_csv: Path, *, captured_at: datetime,
                      issue: Optional[str] = None) -> list[dict[str, Any]]:
    """The October 2026 ad-hoc collection (videos_clean.csv / comments_clean.csv) → import rows.

    Those comment rows carry no comment id, so their identity is derived from video, time and text
    and marked uncertain.
    """

    def read(path: Path) -> list[dict[str, str]]:
        with open(path, encoding="utf-8-sig", newline="") as handle:
            return [r for r in csv.DictReader(handle) if issue is None or r.get("issue") == issue]

    rows, video_by_title = [], {}
    for v in read(videos_csv):
        video_by_title.setdefault(v["title"], v["video_id"])
        rows.append({
            "item_key": f"yt-video-{v['video_id']}", "platform": "youtube", "content_type": "video",
            "external_id": v["video_id"], "url": v["url"], "title": v["title"], "text": v.get("description") or None,
            "published_at": v["published"], "captured_at": captured_at.isoformat(),
            "collection_method": "youtube_api_csv_2026_10",
            "engagement": {k: int(v[k]) for k in ("views", "likes") if (v.get(k) or "").isdigit()},
            "comment_total": int(v["comment_count"]) if (v.get("comment_count") or "").isdigit() else None,
        })
    for c in read(comments_csv):
        video = video_by_title.get(c["video_title"])
        synthetic = "csv-" + cache_key(video=c["video_title"], at=c["published"], text=c["text"])[:24]
        rows.append({
            "item_key": f"yt-comment-{synthetic}", "external_id": synthetic,
            "platform": "youtube", "content_type": "comment", "parent_external_id": video,
            "parent_url": f"https://www.youtube.com/watch?v={video}" if video else None,
            "text": c["text"], "published_at": c["published"], "captured_at": captured_at.isoformat(),
            "collection_method": "youtube_api_csv_2026_10",
            "engagement": {"likeCount": int(c["likes"])} if (c.get("likes") or "").isdigit() else None,
        })
    return rows


def read_batch(path: Path) -> list[dict[str, Any]]:
    """JSONL (one row per line) or a JSON list / {"items": [...]}."""

    return parse_batch(Path(path).read_text(encoding="utf-8"))


def parse_batch(text: str) -> list[dict[str, Any]]:
    """The same formats as ``read_batch`` from text (e.g. a file uploaded on the review screen)."""

    text = text.strip()
    if not text:
        return []
    if text.startswith("["):
        return json.loads(text)
    if text.startswith("{") and "\n" not in text:
        data = json.loads(text)
        return data["items"] if "items" in data else [data]
    try:
        data = json.loads(text)
        if isinstance(data, dict) and "items" in data:
            return data["items"]
    except json.JSONDecodeError:
        pass
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _youtube_id(url: Optional[str]) -> Optional[str]:
    if not url:
        return None
    parts = urlsplit(url)
    if parts.netloc.endswith("youtu.be"):
        return parts.path.strip("/") or None
    if "/shorts/" in parts.path:
        return parts.path.split("/shorts/")[1].split("/")[0] or None
    return (parse_qs(parts.query).get("v") or [None])[0]


def _match(pattern: str, value: Optional[str]) -> Optional[str]:
    found = re.search(pattern, value or "")
    return found.group(1) if found else None


def _ms(value: Optional[datetime]) -> Optional[int]:
    return int(value.timestamp() * 1000) if value else None


# ---------------------------------------------------------------------- CLI
def main(argv: Optional[list[str]] = None) -> None:
    """
    ./.venv/bin/python -m app.research.imports batch --run-id <id> --file items.jsonl [--batch-id name]
    ./.venv/bin/python -m app.research.imports asset --run-id <id> --file capture.png     # prints evidence_asset_id
    ./.venv/bin/python -m app.research.imports youtube-csv --videos videos_clean.csv --comments comments_clean.csv \
        --issue 재선충병 --out yt_items.jsonl                                   # then import with `batch`
    """

    from app.research.pipeline import _repository

    parser = argparse.ArgumentParser(description=main.__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    batch = sub.add_parser("batch")
    batch.add_argument("--run-id", required=True)
    batch.add_argument("--file", type=Path, required=True)
    batch.add_argument("--batch-id")
    batch.add_argument("--purpose", default="OPINION_CORPUS")
    asset = sub.add_parser("asset")
    asset.add_argument("--run-id", required=True)
    asset.add_argument("--file", type=Path, required=True)
    yt = sub.add_parser("youtube-csv")
    yt.add_argument("--videos", type=Path, required=True)
    yt.add_argument("--comments", type=Path, required=True)
    yt.add_argument("--issue")
    yt.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)

    if args.command == "youtube-csv":
        rows = youtube_csv_items(args.videos, args.comments, captured_at=datetime.now(KST), issue=args.issue)
        args.out.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
        print(f"{len(rows)} rows → {args.out}")
        return

    repo = _repository()
    cfg = repo.run_config(args.run_id)
    if args.command == "asset":
        print(AssetStore(repo.engine, Path(cfg["out_dir"]) / "assets").add(args.file))
        return
    batch_id = args.batch_id or batch_id_for(args.run_id, args.file.stem, args.file.read_text(encoding="utf-8"))
    results = import_into_run(repo, args.run_id, read_batch(args.file), batch_id=batch_id, source=str(args.file),
                              purpose=args.purpose)
    print_import_summary(batch_id, results)


def batch_id_for(run_id: str, stem: str, text: str) -> str:
    """Default batch id: the same file sent to the same run again is the same batch (duplicates)."""

    return f"{stem}-{cache_key(run=run_id, file=text)[:12]}"


def import_into_run(repo: Any, run_id: str, rows: list[dict[str, Any]], *, batch_id: str, source: str,
                    purpose: str = "OPINION_CORPUS") -> list[dict[str, Any]]:
    """Import ``rows`` as one batch into the run's issue, judged against the run's period."""

    from app.research.collect import CollectionRepository

    issue = repo.run_config(run_id)["issue"]
    with repo.engine.begin() as conn:
        issue_id = CollectionRepository(repo.engine).ensure_issue_on(conn, run_id, issue["issue"])
    return ImportRepository(repo.engine).import_batch(
        run_id, issue_id, batch_id, rows, purpose=purpose,
        start=date.fromisoformat(issue["start_date"]), end=date.fromisoformat(issue["end_date"]), source=source)


def print_import_summary(batch_id: str, results: list[dict[str, Any]]) -> None:
    summary: dict[str, int] = {}
    for r in results:
        label = r["status"] + ("(merged)" if r.get("merged") else "")
        summary[label] = summary.get(label, 0) + 1
    print(f"batch {batch_id}: {summary}")
    for r in results:
        if r["status"] == "rejected":
            print(f"  rejected {r['item_key']}: {r['reason']}")


if __name__ == "__main__":
    main()
