# src/krystalball2/data/prices_base.py
"""
Price provider interface + normalized records for KrystalBall2.

We start with DAILY bars (OHLCV) because:
- baseline trend strategy needs daily closes
- portfolio valuation can be done at end-of-day

Quotes (intraday/latest) can be added later without changing callers.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Optional, Protocol


@dataclass(frozen=True)
class DailyBarRecord:
    ticker: str
    day: date

    open: Optional[float]
    high: Optional[float]
    low: Optional[float]
    close: Optional[float]
    volume: Optional[float]

    provider: str  # "yfinance" | "stooq" | ...
    fetched_at: datetime  # timezone-aware UTC preferred
    raw_payload: Optional[dict]


class PriceProvider(Protocol):
    """
    Providers return normalized bar records.
    Persistence happens in the ingestion layer.
    """

    def fetch_daily_bars(self, tickers: list[str], history_days: int) -> list[DailyBarRecord]:
        raise NotImplementedError


def is_metal_symbol(symbol: str) -> bool:
    s = symbol.strip().upper()
    return s in {"XAU", "XAG"}
