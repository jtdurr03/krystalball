# src/krystalball2/db/models.py
"""
SQLAlchemy ORM models for KrystalBall2.

Design goals:
- Reproducibility: store raw payloads + normalized tables
- Idempotency: unique constraints to prevent double runs/posts
- Auditability: explicit transaction cost fields + daily snapshots
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional

import sqlalchemy as sa
from sqlalchemy import ForeignKey, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, synonym


def _utcnow() -> datetime:
    # timezone-aware UTC timestamp for DateTime(timezone=True)
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


# ---- Ingestion tables ----

class NewsItem(Base):
    __tablename__ = "news_items"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True, autoincrement=True)

    source: Mapped[str] = mapped_column(sa.String(200), nullable=False)      # feed name / provider label
    provider: Mapped[str] = mapped_column(sa.String(50), nullable=False)     # rss|api
    guid: Mapped[Optional[str]] = mapped_column(sa.String(500), nullable=True)

    title: Mapped[str] = mapped_column(sa.String(1000), nullable=False)
    summary: Mapped[Optional[str]] = mapped_column(sa.Text, nullable=True)
    url: Mapped[Optional[str]] = mapped_column(sa.String(2000), nullable=True)

    published_at: Mapped[Optional[datetime]] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)

    raw_payload: Mapped[Optional[Dict[str, Any]]] = mapped_column(sa.JSON, nullable=True)

    mentions: Mapped[List["NewsEntityMention"]] = relationship(
        back_populates="news_item", cascade="all, delete-orphan"
    )

    signal_links: Mapped[List["SignalNewsLink"]] = relationship(
        back_populates="news_item", cascade="all, delete-orphan"
    )

    __table_args__ = (
        sa.Index("ix_news_items_published_at", "published_at"),
        sa.Index("ix_news_items_fetched_at", "fetched_at"),
        sa.Index("ix_news_items_provider_source", "provider", "source"),
    )


class PriceBarDaily(Base):
    __tablename__ = "price_bars_daily"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True, autoincrement=True)

    ticker: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    day: Mapped[date] = mapped_column(sa.Date, nullable=False)

    open: Mapped[Optional[float]] = mapped_column(sa.Float, nullable=True)
    high: Mapped[Optional[float]] = mapped_column(sa.Float, nullable=True)
    low: Mapped[Optional[float]] = mapped_column(sa.Float, nullable=True)
    close: Mapped[Optional[float]] = mapped_column(sa.Float, nullable=True)
    volume: Mapped[Optional[float]] = mapped_column(sa.Float, nullable=True)

    provider: Mapped[str] = mapped_column(sa.String(50), nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)

    raw_payload: Mapped[Optional[Dict[str, Any]]] = mapped_column(sa.JSON, nullable=True)

    __table_args__ = (
        UniqueConstraint("ticker", "day", "provider", name="uq_price_bars_daily_ticker_day_provider"),
        sa.Index("ix_price_bars_daily_ticker_day", "ticker", "day"),
    )


class PriceQuote(Base):
    __tablename__ = "price_quotes"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True, autoincrement=True)

    ticker: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    ts: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)

    price: Mapped[float] = mapped_column(sa.Float, nullable=False)

    provider: Mapped[str] = mapped_column(sa.String(50), nullable=False)
    raw_payload: Mapped[Optional[Dict[str, Any]]] = mapped_column(sa.JSON, nullable=True)

    __table_args__ = (
        sa.Index("ix_price_quotes_ticker_ts", "ticker", "ts"),
    )


class MetalsPriceDaily(Base):
    __tablename__ = "metals_prices_daily"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True, autoincrement=True)

    metal: Mapped[str] = mapped_column(sa.String(8), nullable=False)  # XAU | XAG
    day: Mapped[date] = mapped_column(sa.Date, nullable=False)

    spot: Mapped[float] = mapped_column(sa.Float, nullable=False)
    currency: Mapped[str] = mapped_column(sa.String(8), nullable=False, default="USD")

    provider: Mapped[str] = mapped_column(sa.String(50), nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)

    raw_payload: Mapped[Optional[Dict[str, Any]]] = mapped_column(sa.JSON, nullable=True)

    __table_args__ = (
        UniqueConstraint("metal", "day", "provider", name="uq_metals_prices_daily_metal_day_provider"),
        sa.Index("ix_metals_prices_daily_metal_day", "metal", "day"),
    )


# ---- NLP / signals tables ----

class Entity(Base):
    __tablename__ = "entities"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True, autoincrement=True)

    name: Mapped[str] = mapped_column(sa.String(300), nullable=False)
    ticker: Mapped[Optional[str]] = mapped_column(sa.String(32), nullable=True)
    entity_type: Mapped[str] = mapped_column(sa.String(50), nullable=False)  # company|sector|macro|ticker

    mentions: Mapped[List["NewsEntityMention"]] = relationship(back_populates="entity")
    signals: Mapped[List["DailyEntitySignal"]] = relationship(back_populates="entity")

    __table_args__ = (
        sa.Index("ix_entities_ticker", "ticker"),
        sa.Index("ix_entities_name_type", "name", "entity_type"),
    )


class NewsEntityMention(Base):
    __tablename__ = "news_entity_mentions"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True, autoincrement=True)

    news_item_id: Mapped[int] = mapped_column(ForeignKey("news_items.id"), nullable=False)
    entity_id: Mapped[int] = mapped_column(ForeignKey("entities.id"), nullable=False)

    confidence: Mapped[float] = mapped_column(sa.Float, nullable=False, default=0.5)

    # [-1..1]
    sentiment: Mapped[Optional[float]] = mapped_column(sa.Float, nullable=True)

    # 0..100-ish
    impact: Mapped[Optional[float]] = mapped_column(sa.Float, nullable=True)

    reason_tags: Mapped[Optional[Dict[str, Any]]] = mapped_column(sa.JSON, nullable=True)

    news_item: Mapped["NewsItem"] = relationship(back_populates="mentions")
    entity: Mapped["Entity"] = relationship(back_populates="mentions")

    __table_args__ = (
        sa.Index("ix_mentions_entity", "entity_id"),
        sa.Index("ix_mentions_news_item", "news_item_id"),
    )


class DailyEntitySignal(Base):
    __tablename__ = "daily_entity_signals"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True, autoincrement=True)

    day: Mapped[date] = mapped_column(sa.Date, nullable=False)
    entity_id: Mapped[int] = mapped_column(ForeignKey("entities.id"), nullable=False)

    mention_count: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)

    sentiment_mean: Mapped[Optional[float]] = mapped_column(sa.Float, nullable=True)
    sentiment_weighted: Mapped[Optional[float]] = mapped_column(sa.Float, nullable=True)

    impact_total: Mapped[Optional[float]] = mapped_column(sa.Float, nullable=True)
    impact_weighted: Mapped[Optional[float]] = mapped_column(sa.Float, nullable=True)

    top_news_item_ids: Mapped[Optional[List[int]]] = mapped_column(sa.JSON, nullable=True)

    entity: Mapped["Entity"] = relationship(back_populates="signals")
    news_links: Mapped[List["SignalNewsLink"]] = relationship(
        back_populates="signal", cascade="all, delete-orphan"
    )

    __table_args__ = (
        UniqueConstraint("day", "entity_id", name="uq_daily_entity_signals_day_entity"),
        sa.Index("ix_daily_signals_day", "day"),
    )


class SignalNewsLink(Base):
    """
    Link table: a DailyEntitySignal is explained by (ranked) supporting NewsItem(s).

    runner.py expects:
      - SignalNewsLink.signal_id
      - SignalNewsLink.news_id
      - SignalNewsLink.rank
    """
    __tablename__ = "signal_news_links"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True, autoincrement=True)

    signal_id: Mapped[int] = mapped_column(ForeignKey("daily_entity_signals.id"), nullable=False)
    news_id: Mapped[int] = mapped_column(ForeignKey("news_items.id"), nullable=False)

    # lower rank = earlier in list (1..N)
    rank: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=1)

    # optional extra scoring / weighting info (safe to ignore if not used)
    score: Mapped[Optional[float]] = mapped_column(sa.Float, nullable=True)

    signal: Mapped["DailyEntitySignal"] = relationship(back_populates="news_links")
    news_item: Mapped["NewsItem"] = relationship(back_populates="signal_links")

    __table_args__ = (
        UniqueConstraint("signal_id", "news_id", name="uq_signal_news_links_signal_news"),
        sa.Index("ix_signal_news_links_signal_rank", "signal_id", "rank"),
        sa.Index("ix_signal_news_links_news", "news_id"),
    )


# ---- Runs / decisions ----

class Run(Base):
    __tablename__ = "runs"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True, autoincrement=True)

    run_type: Mapped[str] = mapped_column(sa.String(20), nullable=False)  # decision|recap|backfill
    asof_date: Mapped[date] = mapped_column(sa.Date, nullable=False)

    started_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    ended_at: Mapped[Optional[datetime]] = mapped_column(sa.DateTime(timezone=True), nullable=True)

    status: Mapped[str] = mapped_column(sa.String(20), nullable=False, default="ok")  # ok|warning|error
    config_hash: Mapped[str] = mapped_column(sa.String(32), nullable=False)

    notes: Mapped[Optional[str]] = mapped_column(sa.Text, nullable=True)

    decisions: Mapped[List["Decision"]] = relationship(back_populates="run")
    transactions: Mapped[List["Transaction"]] = relationship(back_populates="run")
    posts: Mapped[List["Post"]] = relationship(back_populates="run")

    __table_args__ = (
        sa.Index("ix_runs_asof_type", "asof_date", "run_type"),
    )


class Decision(Base):
    def __init__(self, **kwargs):
        # Backwards-compat: some code paths pass asof_date.
        # Map it to an actual column if present; otherwise ignore it.
        if 'asof_date' in kwargs:
            v = kwargs.pop('asof_date')
            if hasattr(self.__class__, 'asof') and 'asof' not in kwargs:
                kwargs['asof'] = v
            elif hasattr(self.__class__, 'asof_dt') and 'asof_dt' not in kwargs:
                kwargs['asof_dt'] = v
            elif hasattr(self.__class__, 'trade_date') and 'trade_date' not in kwargs:
                kwargs['trade_date'] = v

        # Ensure universe_hash is always set (DB requires NOT NULL)
        if kwargs.get('universe_hash') in (None, ''):
            src = kwargs.get('inputs_summary')
            uh = None
            if isinstance(src, dict):
                uh = src.get('universe_hash') or src.get('config_hash')
            elif isinstance(src, str):
                try:
                    import json
                    d = json.loads(src)
                    if isinstance(d, dict):
                        uh = d.get('universe_hash') or d.get('config_hash')
                except Exception:
                    pass
            if uh is None:
                # deterministic fallback (stable, avoids random/None)
                import hashlib
                base = f"{kwargs.get('strategy_name','')}|{kwargs.get('asof') or kwargs.get('trade_date') or ''}"
                uh = hashlib.sha256(base.encode('utf-8')).hexdigest()[:12]
            kwargs['universe_hash'] = str(uh)

        # Drop unknown kwargs so we never crash on inserts again
        try:
            mapper = self.__mapper__
            valid = set(mapper.columns.keys()) | set(mapper.relationships.keys())
            kwargs = {k: v for k, v in kwargs.items() if k in valid}
        except Exception:
            pass

        super().__init__(**kwargs)

    __tablename__ = "decisions"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True, autoincrement=True)

    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id"), nullable=False)

    strategy_name: Mapped[str] = mapped_column(sa.String(50), nullable=False)
    universe_hash: Mapped[str] = mapped_column(sa.String(32), nullable=False)

    inputs_summary: Mapped[Optional[Dict[str, Any]]] = mapped_column(sa.JSON, nullable=True)
    candidates: Mapped[Optional[Dict[str, Any]]] = mapped_column(sa.JSON, nullable=True)
    selected_trades: Mapped[Optional[Dict[str, Any]]] = mapped_column(sa.JSON, nullable=True)
    explanations: Mapped[Optional[Dict[str, Any]]] = mapped_column(sa.JSON, nullable=True)

    run: Mapped["Run"] = relationship(back_populates="decisions")

    __table_args__ = (
        sa.Index("ix_decisions_run", "run_id"),
    )


# ---- Portfolio / trading ledger ----

class Account(Base):
    __tablename__ = "accounts"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True, autoincrement=True)

    name: Mapped[str] = mapped_column(sa.String(100), nullable=False, unique=True)
    base_currency: Mapped[str] = mapped_column(sa.String(8), nullable=False, default="USD")
    initial_capital: Mapped[float] = mapped_column(sa.Float, nullable=False)

    positions: Mapped[List["Position"]] = relationship(back_populates="account")
    transactions: Mapped[List["Transaction"]] = relationship(back_populates="account")
    daily: Mapped[List["PortfolioDaily"]] = relationship(back_populates="account")


class Position(Base):
    def __init__(self, **kwargs):
        # Backwards-compat: older code may pass last_mark.
        # Marks are computed during valuation, so ignore it here.
        kwargs.pop('last_mark', None)
        super().__init__(**kwargs)

    __tablename__ = "positions"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True, autoincrement=True)

    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), nullable=False)

    symbol: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    asset_type: Mapped[str] = mapped_column(sa.String(20), nullable=False)  # stock|etf|crypto|metal

    quantity: Mapped[float] = mapped_column(sa.Float, nullable=False, default=0.0)
    qty = synonym("quantity")  # compat alias used by runner.py

    avg_cost: Mapped[float] = mapped_column(sa.Float, nullable=False, default=0.0)

    opened_at: Mapped[Optional[datetime]] = mapped_column(sa.DateTime(timezone=True), nullable=True)

    account: Mapped["Account"] = relationship(back_populates="positions")

    __table_args__ = (
        UniqueConstraint("account_id", "symbol", "asset_type", name="uq_positions_account_symbol_type"),
        sa.Index("ix_positions_account", "account_id"),
    )


class Transaction(Base):
    def __init__(self, **kwargs):
        # Ensure ts is always populated (DB requires NOT NULL)
        from datetime import datetime
        if kwargs.get('ts') is None:
            # Prefer provided created_at if present; otherwise use utc now
            ca = kwargs.get('created_at')
            kwargs['ts'] = ca if ca is not None else datetime.utcnow()

        # Ensure ref_price is always populated (DB requires NOT NULL)
        if kwargs.get('ref_price') is None:
            fp = kwargs.get('fill_price')
            if fp is not None:
                kwargs['ref_price'] = fp
            else:
                q = kwargs.get('quantity') or kwargs.get('shares')
                gn = kwargs.get('gross_notional')
                if q and gn:
                    try:
                        kwargs['ref_price'] = float(gn) / float(q)
                    except Exception:
                        kwargs['ref_price'] = 0.0
                else:
                    kwargs['ref_price'] = 0.0

        kwargs.pop('created_at', None)
        # Backwards-compat: some code paths may pass qty.
        # Map to the real column name if present.
        if 'qty' in kwargs and 'quantity' not in kwargs and 'shares' not in kwargs:
            v = kwargs.pop('qty')
            if hasattr(self.__class__, 'quantity'):
                kwargs['quantity'] = v
            elif hasattr(self.__class__, 'shares'):
                kwargs['shares'] = v
            else:
                # No obvious destination; ignore rather than crashing.
                pass
        else:
            kwargs.pop('qty', None)
        super().__init__(**kwargs)

    __tablename__ = "transactions"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True, autoincrement=True)

    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), nullable=False)
    run_id: Mapped[Optional[int]] = mapped_column(ForeignKey("runs.id"), nullable=True)

    ts: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    trade_date: Mapped[date] = mapped_column(sa.Date, nullable=False)

    symbol: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    asset_type: Mapped[str] = mapped_column(sa.String(20), nullable=False)

    side: Mapped[str] = mapped_column(sa.String(10), nullable=False)  # buy|sell
    quantity: Mapped[float] = mapped_column(sa.Float, nullable=False)

    ref_price: Mapped[float] = mapped_column(sa.Float, nullable=False)
    fill_price: Mapped[float] = mapped_column(sa.Float, nullable=False)

    gross_notional: Mapped[float] = mapped_column(sa.Float, nullable=False)

    fees_fixed: Mapped[float] = mapped_column(sa.Float, nullable=False, default=0.0)
    fees_percent: Mapped[float] = mapped_column(sa.Float, nullable=False, default=0.0)
    spread_cost: Mapped[float] = mapped_column(sa.Float, nullable=False, default=0.0)
    total_cost: Mapped[float] = mapped_column(sa.Float, nullable=False, default=0.0)

    # Cash delta applied to account cash (buy is negative, sell is positive net of costs)
    net_cash_delta: Mapped[float] = mapped_column(sa.Float, nullable=False)

    reason: Mapped[Optional[str]] = mapped_column(sa.String(500), nullable=True)
    meta: Mapped[Optional[Dict[str, Any]]] = mapped_column(sa.JSON, nullable=True)

    account: Mapped["Account"] = relationship(back_populates="transactions")
    run: Mapped[Optional["Run"]] = relationship(back_populates="transactions")

    __table_args__ = (
        sa.Index("ix_transactions_trade_date", "trade_date"),
        sa.Index("ix_transactions_symbol_date", "symbol", "trade_date"),
    )


class PortfolioDaily(Base):
    __tablename__ = "portfolio_daily"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True, autoincrement=True)

    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), nullable=False)

    # Canonical column name is `day`…
    day: Mapped[date] = mapped_column(sa.Date, nullable=False)
    # …but some code still references `asof_date` (compat alias).
    asof_date = synonym("day")  # type: ignore[assignment]

    equity: Mapped[float] = mapped_column(sa.Float, nullable=False)
    cash: Mapped[float] = mapped_column(sa.Float, nullable=False)

    gross_exposure: Mapped[Optional[float]] = mapped_column(sa.Float, nullable=True)
    net_exposure: Mapped[Optional[float]] = mapped_column(sa.Float, nullable=True)

    daily_return: Mapped[Optional[float]] = mapped_column(sa.Float, nullable=True)
    cum_return: Mapped[Optional[float]] = mapped_column(sa.Float, nullable=True)
    drawdown: Mapped[Optional[float]] = mapped_column(sa.Float, nullable=True)
    turnover: Mapped[Optional[float]] = mapped_column(sa.Float, nullable=True)

    holdings_json: Mapped[Optional[Dict[str, Any]]] = mapped_column(sa.JSON, nullable=True)

    account: Mapped["Account"] = relationship(back_populates="daily")

    __table_args__ = (
        UniqueConstraint("account_id", "day", name="uq_portfolio_daily_account_day"),
        sa.Index("ix_portfolio_daily_day", "day"),
    )


# ---- Posting state (idempotency + retry) ----

class Post(Base):
    __tablename__ = "posts"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True, autoincrement=True)

    run_id: Mapped[Optional[int]] = mapped_column(ForeignKey("runs.id"), nullable=True)
    asof_date: Mapped[date] = mapped_column(sa.Date, nullable=False)

    post_type: Mapped[str] = mapped_column(sa.String(20), nullable=False)  # decision|recap|weekly
    status: Mapped[str] = mapped_column(sa.String(20), nullable=False, default="draft")  # draft|posted|failed|skipped

    thread_root_tweet_id: Mapped[Optional[str]] = mapped_column(sa.String(64), nullable=True)
    tweet_ids: Mapped[Optional[List[str]]] = mapped_column(sa.JSON, nullable=True)

    attempts: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)
    last_error: Mapped[Optional[str]] = mapped_column(sa.Text, nullable=True)

    content_hash: Mapped[Optional[str]] = mapped_column(sa.String(64), nullable=True)

    run: Mapped[Optional["Run"]] = relationship(back_populates="posts")

    __table_args__ = (
        UniqueConstraint("asof_date", "post_type", name="uq_posts_asof_type"),
        sa.Index("ix_posts_status", "status"),
    )
