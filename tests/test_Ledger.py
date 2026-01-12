# tests/test_ledger.py
from __future__ import annotations

from datetime import datetime, timezone

import sqlalchemy as sa

from krystalball2.config import AppConfig
from krystalball2.db.engine import create_session_factory
from krystalball2.db.models import Base, Account
from krystalball2.portfolio.ledger import compute_cash, execute_trade, list_positions


def _make_cfg() -> AppConfig:
    # default config is fine for unit tests
    return AppConfig()


def _make_engine():
    # in-memory sqlite for tests
    eng = sa.create_engine("sqlite+pysqlite:///:memory:", future=True)
    Base.metadata.create_all(eng)
    return eng


def _bootstrap_account(session, cfg: AppConfig) -> None:
    session.add(Account(name="paper", base_currency="USD", initial_capital=float(cfg.initial_capital)))
    session.flush()


def test_buy_then_sell_updates_position_and_cash() -> None:
    cfg = _make_cfg()
    eng = _make_engine()
    SessionFactory = create_session_factory(eng)

    ts = datetime(2026, 1, 11, 12, 0, tzinfo=timezone.utc)
    trade_date = ts.date()

    with SessionFactory() as s:
        _bootstrap_account(s, cfg)
        s.commit()

    with SessionFactory() as s:
        # Buy 10 @ 100
        r1 = execute_trade(
            cfg,
            s,
            ts=ts,
            trade_date=trade_date,
            symbol="AAPL",
            asset_type="stock",
            side="buy",
            quantity=10,
            ref_price=100.0,
        )
        s.commit()

        positions = list_positions(s)
        assert len(positions) == 1
        assert positions[0].symbol == "AAPL"
        assert positions[0].quantity == 10

        cash_after_buy = compute_cash(s)
        assert cash_after_buy < cfg.initial_capital

    with SessionFactory() as s:
        # Sell 5 @ 110
        r2 = execute_trade(
            cfg,
            s,
            ts=ts,
            trade_date=trade_date,
            symbol="AAPL",
            asset_type="stock",
            side="sell",
            quantity=5,
            ref_price=110.0,
        )
        s.commit()

        positions = list_positions(s)
        assert len(positions) == 1
        assert positions[0].quantity == 5

        cash_after_sell = compute_cash(s)
        assert cash_after_sell > cash_after_buy

        # realized pnl should be positive if fill_price > avg_cost
        assert r2.realized_pnl != 0.0
