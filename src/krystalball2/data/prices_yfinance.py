# src/krystalball2/data/prices_yfinance.py
"""
Yahoo Finance daily price ingestion.

Important: yfinance relies on pandas. We intentionally DO NOT import pandas at
module import-time so the app can still start (init-db, help, etc.) even if a
dev venv is missing pandas.

If pandas/yfinance are missing, ingest will raise a clear RuntimeError that the
runner will catch and downgrade to a warning (instead of crashing imports).
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krystalball2.db.models import PriceBarDaily

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_provider_str(cfg: Any) -> str:
    provider = getattr(getattr(cfg, "prices", None), "provider", None)
    return str(getattr(provider, "value", provider) or "yfinance")


def _history_days(cfg: Any) -> int:
    """
    Fetch enough bars to satisfy both:
    - prices.lookback_days (general ingestion/valuation buffer)
    - strategy.lookback_days (feature window)
    Add extra buffer for weekends/holidays.
    """
    prices_lb = int(getattr(getattr(cfg, "prices", None), "lookback_days", 30) or 30)
    strat_lb = int(getattr(getattr(cfg, "strategy", None), "lookback_days", 30) or 30)
    lb = max(prices_lb, strat_lb + 10, 20)
    return min(max(lb, 7), 365)


def _normalize_single_ticker_df(df: Any, sym: str, pd: Any) -> Optional[Any]:
    """
    yfinance sometimes returns MultiIndex columns even when you think you're fetching one ticker.
    We normalize to a DataFrame with columns like Open/High/Low/Close/Volume (single index).
    """
    if df is None:
        return None
    if not isinstance(df, pd.DataFrame):
        return None
    if getattr(df, "empty", True):
        return None

    out = df

    # If columns are MultiIndex, try selecting the ticker level properly.
    if isinstance(out.columns, pd.MultiIndex):
        try:
            # Find which level contains the ticker symbol
            sym_u = sym.upper()
            chosen_level: Optional[int] = None
            for lvl in range(out.columns.nlevels):
                vals = out.columns.get_level_values(lvl)
                # normalize to upper strings
                vals_u = {str(v).strip().upper() for v in vals}
                if sym_u in vals_u:
                    chosen_level = lvl
                    break

            if chosen_level is not None:
                out = out.xs(sym_u, axis=1, level=chosen_level, drop_level=True)

            # If still MultiIndex after selecting, flatten by removing the ticker component
            if isinstance(out.columns, pd.MultiIndex):
                new_cols = []
                for tup in out.columns:
                    parts = [p for p in tup if str(p).strip().upper() != sym_u]
                    if parts:
                        new_cols.append(str(parts[0]))
                    else:
                        new_cols.append(str(tup[-1]))
                out = out.copy()
                out.columns = new_cols
        except Exception:
            # Last-resort flatten: prefer the FIRST element (usually Open/High/Low/Close/Volume)
            try:
                out = out.copy()
                out.columns = [str(c[0]) if isinstance(c, tuple) and len(c) > 0 else str(c) for c in out.columns]
            except Exception:
                return None

    # Ensure datetime-like index
    try:
        if not isinstance(out.index, pd.DatetimeIndex):
            out = out.copy()
            out.index = pd.to_datetime(out.index)
    except Exception:
        # If index can't be coerced, skip
        return None

    return out


def ingest_prices_yfinance(
    cfg: Any,
    session: Session,
    tickers: Iterable[str],
) -> int:
    """
    Ingests daily OHLCV bars for tickers using yfinance.

    Returns: number of rows inserted/updated.

    Notes:
    - Uses PriceBarDaily UniqueConstraint(ticker, day, provider).
    - Downloads a recent window and upserts rows.
    """
    try:
        import yfinance as yf  # type: ignore
    except Exception as e:
        raise RuntimeError("Missing dependency 'yfinance'. Install with: pip install yfinance") from e

    try:
        import pandas as pd  # type: ignore
    except Exception as e:
        raise RuntimeError("Missing dependency 'pandas' (required by yfinance). Install with: pip install pandas") from e

    provider_str = _as_provider_str(cfg)
    lookback_days = _history_days(cfg)
    period = f"{lookback_days}d"

    inserted_or_updated = 0
    fetched_at = _utcnow()

    for t in tickers:
        sym = (t or "").strip().upper()
        if not sym:
            continue

        # Download daily bars
        try:
            df = yf.download(
                sym,
                period=period,
                interval="1d",
                auto_adjust=False,
                progress=False,
                threads=False,
            )
        except TypeError:
            # Some yfinance versions vary kwargs; retry minimal
            df = yf.download(sym, period=period, interval="1d")

        df = _normalize_single_ticker_df(df, sym, pd)
        if df is None or getattr(df, "empty", True):
            logger.debug("yfinance: empty/no df for %s (period=%s)", sym, period)
            continue

        # Normalize column names
        cols = {str(c).lower().strip(): str(c) for c in df.columns}
        col_open = cols.get("open")
        col_high = cols.get("high")
        col_low = cols.get("low")
        col_close = cols.get("close")
        col_vol = cols.get("volume")

        if col_close is None:
            logger.debug("yfinance: missing Close column for %s; columns=%s", sym, list(df.columns))
            continue

        def _f(row: Any, col: Optional[str]) -> Optional[float]:
            if not col:
                return None
            v = row.get(col)
            if v is None:
                return None
            try:
                # keep NaN as None
                if pd.isna(v):
                    return None
            except Exception:
                pass
            try:
                fv = float(v)
            except Exception:
                return None
            try:
                if pd.isna(fv):  # type: ignore[arg-type]
                    return None
            except Exception:
                pass
            return fv

        per_sym_rows = 0

        for idx, row in df.iterrows():
            # idx is Timestamp/datetime -> date
            try:
                day = idx.date()  # type: ignore[attr-defined]
            except Exception:
                try:
                    day = pd.to_datetime(idx).date()
                except Exception:
                    continue

            o = _f(row, col_open)
            h = _f(row, col_high)
            l = _f(row, col_low)
            c = _f(row, col_close)
            v = _f(row, col_vol)

            existing = session.execute(
                sa.select(PriceBarDaily).where(
                    PriceBarDaily.ticker == sym,
                    PriceBarDaily.day == day,
                    PriceBarDaily.provider == provider_str,
                )
            ).scalar_one_or_none()

            if existing is None:
                session.add(
                    PriceBarDaily(
                        ticker=sym,
                        day=day,
                        open=o,
                        high=h,
                        low=l,
                        close=c,
                        volume=v,
                        provider=provider_str,
                        fetched_at=fetched_at,
                        raw_payload=None,
                    )
                )
                inserted_or_updated += 1
                per_sym_rows += 1
            else:
                existing.open = o
                existing.high = h
                existing.low = l
                existing.close = c
                existing.volume = v
                existing.fetched_at = fetched_at
                inserted_or_updated += 1
                per_sym_rows += 1

        if per_sym_rows == 0:
            logger.debug("yfinance: no usable rows for %s after normalization (period=%s)", sym, period)

    return inserted_or_updated
