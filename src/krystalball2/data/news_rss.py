# src/krystalball2/data/news_rss.py
"""
RSS news ingestion using feedparser.

- Fetches items from configured RSS feeds
- Normalizes to NewsItemRecord
- Persists to SQLite (news_items table) with dedupe logic

Dedupe strategy:
- Prefer GUID when available (within same provider/source)
- Fallback to (source, provider, title, published_at) when guid missing
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
from typing import Optional, Sequence

import feedparser
import sqlalchemy as sa

from krystalball2.config import AppConfig
from krystalball2.data.news_base import NewsItemRecord
from krystalball2.db.models import NewsItem


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _parse_published(entry: dict) -> Optional[datetime]:
    """
    feedparser may provide:
      - published_parsed (time.struct_time)
      - updated_parsed
    We convert to UTC datetime if possible.
    """
    for key in ("published_parsed", "updated_parsed"):
        st = entry.get(key)
        if st:
            # feedparser returns struct_time in *local feed* time with no tz;
            # treat as UTC-ish best effort by converting with timestamp.
            try:
                # struct_time -> timestamp
                ts = int(datetime(*st[:6]).replace(tzinfo=timezone.utc).timestamp())
                return datetime.fromtimestamp(ts, tz=timezone.utc)
            except Exception:
                continue
    return None


def _entry_guid(entry: dict) -> Optional[str]:
    # Common keys: id, guid
    for k in ("id", "guid"):
        v = entry.get(k)
        if v:
            s = str(v).strip()
            if s:
                return s
    return None


def _entry_link(entry: dict) -> Optional[str]:
    v = entry.get("link")
    if v:
        s = str(v).strip()
        return s or None
    links = entry.get("links") or []
    if isinstance(links, list) and links:
        href = links[0].get("href")
        if href:
            s = str(href).strip()
            return s or None
    return None


def _entry_summary(entry: dict) -> Optional[str]:
    for k in ("summary", "description"):
        v = entry.get(k)
        if v:
            s = str(v).strip()
            return s or None
    return None


def fetch_rss_records(cfg: AppConfig) -> list[NewsItemRecord]:
    fetched_at = _now_utc()
    out: list[NewsItemRecord] = []

    feeds: Sequence[str] = cfg.news.rss_feeds
    max_items = int(cfg.news.max_items_per_run)

    for feed_url in feeds:
        parsed = feedparser.parse(feed_url)
        source = feed_url

        entries = parsed.entries or []
        for entry in entries:
            title = str(entry.get("title", "")).strip()
            if not title:
                continue

            rec = NewsItemRecord(
                source=source,
                provider="rss",
                guid=_entry_guid(entry),
                title=title,
                summary=_entry_summary(entry),
                url=_entry_link(entry),
                published_at=_parse_published(entry),
                fetched_at=fetched_at,
                raw_payload=dict(entry),
            )
            out.append(rec)

            if len(out) >= max_items:
                return out

    return out


def upsert_news_items(session, records: list[NewsItemRecord]) -> int:
    """
    Inserts new rows; skips duplicates based on:
    - same provider+source+guid (if guid exists)
    - else same provider+source+title+published_at (best-effort)
    """
    inserted = 0

    for r in records:
        # Dedupe query
        if r.guid:
            existing = session.execute(
                sa.select(NewsItem.id).where(
                    NewsItem.provider == r.provider,
                    NewsItem.source == r.source,
                    NewsItem.guid == r.guid,
                )
            ).scalar_one_or_none()
        else:
            existing = session.execute(
                sa.select(NewsItem.id).where(
                    NewsItem.provider == r.provider,
                    NewsItem.source == r.source,
                    NewsItem.title == r.title,
                    NewsItem.published_at.is_(r.published_at) if r.published_at is None else (NewsItem.published_at == r.published_at),
                )
            ).scalar_one_or_none()

        if existing is not None:
            continue

        row = NewsItem(
            source=r.source,
            provider=r.provider,
            guid=r.guid,
            title=r.title,
            summary=r.summary,
            url=r.url,
            published_at=r.published_at,
            fetched_at=r.fetched_at,
            raw_payload=r.raw_payload,
        )
        session.add(row)
        inserted += 1

    return inserted


def ingest_rss_to_db(cfg: AppConfig, session) -> int:
    """
    Fetch RSS records and persist them.
    Returns number of inserted items.
    """
    records = fetch_rss_records(cfg)
    return upsert_news_items(session, records)
