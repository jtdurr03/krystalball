# src/krystalball2/data/news_base.py
"""
News provider interface for KrystalBall2.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Optional, Protocol


@dataclass(frozen=True)
class NewsItemRecord:
    source: str
    provider: str  # "rss" | "api"
    guid: Optional[str]
    title: str
    summary: Optional[str]
    url: Optional[str]
    published_at: Optional[datetime]  # timezone-aware preferred (UTC)
    fetched_at: datetime  # timezone-aware (UTC)
    raw_payload: Optional[dict]


class NewsProvider(Protocol):
    """
    A provider returns normalized NewsItemRecord objects.
    Persistence happens in the ingestion layer.
    """

    def fetch(self) -> list[NewsItemRecord]:
        raise NotImplementedError
