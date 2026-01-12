# src/krystalball2/data/news.py
"""
News ingestion dispatcher.

Chooses a news provider based on config and writes to DB.
"""

from __future__ import annotations

from krystalball2.config import AppConfig, NewsProviderName
from krystalball2.data.news_rss import ingest_rss_to_db


def ingest_news(cfg: AppConfig, session) -> int:
    """
    Ingest news items into DB.
    Returns number of inserted items.
    """
    if cfg.news.provider == NewsProviderName.RSS:
        return ingest_rss_to_db(cfg, session)

    if cfg.news.provider == NewsProviderName.API:
        # Implement later behind config. For now, fail fast.
        raise NotImplementedError("News API provider not implemented yet. Set KRYSTALBALL2_NEWS__PROVIDER=rss.")

    raise ValueError(f"Unknown news provider: {cfg.news.provider}")
