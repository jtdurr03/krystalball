# src/krystalball2/data/prices.py
"""
Price ingestion dispatcher.

Chooses a price provider based on config and writes to DB.
"""

from __future__ import annotations

from krystalball2.config import AppConfig, PriceProviderName
from krystalball2.data.prices_yfinance import ingest_prices_yfinance


def ingest_prices(cfg: AppConfig, session, tickers: list[str]) -> int:
    """
    Ingest daily OHLCV bars into DB for the provided tickers.
    Returns number of inserted/updated rows.
    """
    if cfg.prices.provider == PriceProviderName.YFINANCE:
        return ingest_prices_yfinance(cfg, session, tickers)

    if cfg.prices.provider == PriceProviderName.STOOQ:
        raise NotImplementedError("Stooq provider not implemented yet. Use KRYSTALBALL2_PRICES__PROVIDER=yfinance.")

    raise ValueError(f"Unknown price provider: {cfg.prices.provider}")
