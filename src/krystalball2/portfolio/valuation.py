# src/krystalball2/portfolio/valuation.py
"""
Portfolio valuation + daily snapshot writer.

Fixes:
- PortfolioDaily uses `day` (not `asof_date`) in DB schema. :contentReference[oaicite:1]{index=1}
- Stores details in holdings_json.
- Computes daily_return, cum_return, drawdown when possible.

Notes:
- If a price is missing, we fall back to avg_cost for valuation and record it in holdings_json.
  This avoids "guessing" a market price while still producing a stable equity snapshot.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krystalball2.config import AppConfig
from krystalball2.db.models import (
    Account,
    MetalsPriceDaily,
    PortfolioDaily,
    Position,
    PriceBarDaily,
    Transaction,
)

METALS = {"XAU", "XAG"}


@dataclass(frozen=True)
class ValuedPosition:
    symbol: str
    asset_type: str
    quantity: float
    avg_cost: float
    price: float
    price_source: str  # close|spot|avg_cost_fallback
    market_value: float
    unrealized_pnl: float
    unrealized_pnl_pct: Optional[float]


@dataclass(frozen=True)
class PortfolioValuation:
    day: date
    cash: float
    holdings_value: float
    equity: float
    gross_exposure: float
    net_exposure: float
    missing_prices: List[str]
    positions: List[ValuedPosition]


def _get_account(session: Session, name: str = "paper") -> Account:
    acct = session.execute(sa.select(Account).where(Account.name == name)).scalar_one()
    return acct


def _cash_balance(session: Session, account_id: int, initial_capital: float) -> float:
    # cash = initial_capital + sum(net_cash_delta)
    total = session.execute(
        sa.select(sa.func.coalesce(sa.func.sum(Transaction.net_cash_delta), 0.0)).where(
            Transaction.account_id == account_id
        )
    ).scalar_one()
    return float(initial_capital) + float(total)


def _latest_close(
    session: Session, ticker: str, day: date, provider: str
) -> Optional[float]:
    # latest close on or before day
    row = session.execute(
        sa.select(PriceBarDaily.close)
        .where(
            PriceBarDaily.ticker == ticker,
            PriceBarDaily.provider == provider,
            PriceBarDaily.day <= day,
        )
        .order_by(PriceBarDaily.day.desc())
        .limit(1)
    ).first()
    if not row:
        return None
    px = row[0]
    return float(px) if px is not None else None


def _latest_spot(
    session: Session, metal: str, day: date, provider: str
) -> Optional[float]:
    row = session.execute(
        sa.select(MetalsPriceDaily.spot)
        .where(
            MetalsPriceDaily.metal == metal,
            MetalsPriceDaily.provider == provider,
            MetalsPriceDaily.day <= day,
        )
        .order_by(MetalsPriceDaily.day.desc())
        .limit(1)
    ).first()
    if not row:
        return None
    return float(row[0])


def value_portfolio(session: Session, cfg: AppConfig, asof_date: date) -> PortfolioValuation:
    acct = _get_account(session, name="paper")
    cash = _cash_balance(session, acct.id, acct.initial_capital)

    provider_prices = getattr(cfg.prices.provider, "value", str(cfg.prices.provider))
    provider_metals = getattr(cfg.metals.provider, "value", str(cfg.metals.provider))

    positions = session.execute(
        sa.select(Position).where(Position.account_id == acct.id)
    ).scalars().all()

    valued: List[ValuedPosition] = []
    missing: List[str] = []

    holdings_value = 0.0
    gross_exposure = 0.0
    net_exposure = 0.0

    for p in positions:
        qty = float(p.quantity or 0.0)
        if abs(qty) < 1e-12:
            continue

        sym = str(p.symbol).upper()
        asset_type = str(p.asset_type)

        price: Optional[float] = None
        price_source = "close"

        if asset_type == "metal" or sym in METALS:
            price = _latest_spot(session, sym, asof_date, provider_metals)
            price_source = "spot"
        else:
            price = _latest_close(session, sym, asof_date, provider_prices)
            price_source = "close"

        if price is None:
            # fallback: avg_cost (not a "market" guess, but keeps equity stable)
            missing.append(sym)
            price = float(p.avg_cost or 0.0)
            price_source = "avg_cost_fallback"

        mv = qty * float(price)
        holdings_value += mv
        gross_exposure += abs(mv)
        net_exposure += mv

        avg_cost = float(p.avg_cost or 0.0)
        # unrealized PnL vs avg_cost
        unreal = qty * (float(price) - avg_cost)
        pnl_pct = None
        if avg_cost != 0.0:
            pnl_pct = (float(price) / avg_cost) - 1.0

        valued.append(
            ValuedPosition(
                symbol=sym,
                asset_type=asset_type,
                quantity=qty,
                avg_cost=avg_cost,
                price=float(price),
                price_source=price_source,
                market_value=mv,
                unrealized_pnl=unreal,
                unrealized_pnl_pct=pnl_pct,
            )
        )

    equity = cash + holdings_value

    return PortfolioValuation(
        day=asof_date,
        cash=cash,
        holdings_value=holdings_value,
        equity=equity,
        gross_exposure=gross_exposure,
        net_exposure=net_exposure,
        missing_prices=missing,
        positions=valued,
    )


def _compute_return_stats(
    session: Session, account_id: int, day: date, equity: float, initial_capital: float
) -> Tuple[Optional[float], Optional[float], Optional[float]]:
    """
    daily_return: (equity / prev_equity) - 1
    cum_return:   (equity / initial_capital) - 1
    drawdown:     (equity / max_equity_to_date) - 1
    """
    prev = session.execute(
        sa.select(PortfolioDaily)
        .where(PortfolioDaily.account_id == account_id, PortfolioDaily.day < day)
        .order_by(PortfolioDaily.day.desc())
        .limit(1)
    ).scalar_one_or_none()

    daily_ret = None
    if prev is not None and prev.equity:
        prev_eq = float(prev.equity)
        if prev_eq != 0.0:
            daily_ret = (float(equity) / prev_eq) - 1.0

    cum_ret = None
    if initial_capital:
        ic = float(initial_capital)
        if ic != 0.0:
            cum_ret = (float(equity) / ic) - 1.0

    max_eq = session.execute(
        sa.select(sa.func.max(PortfolioDaily.equity)).where(
            PortfolioDaily.account_id == account_id, PortfolioDaily.day <= day
        )
    ).scalar_one_or_none()

    # max_eq will be NULL if there are no rows yet (we're about to insert)
    if max_eq is None:
        max_eq_val = float(equity)
    else:
        max_eq_val = max(float(max_eq), float(equity))

    drawdown = None
    if max_eq_val != 0.0:
        drawdown = (float(equity) / max_eq_val) - 1.0

    return daily_ret, cum_ret, drawdown


def write_daily_snapshot(
    session: Session,
    cfg: AppConfig,
    asof_date: date,
    account_name: str = "paper",
) -> PortfolioDaily:
    """
    Upserts portfolio_daily for (account_id, day).
    """
    acct = session.execute(sa.select(Account).where(Account.name == account_name)).scalar_one()
    val = value_portfolio(session, cfg, asof_date)

    existing = session.execute(
        sa.select(PortfolioDaily).where(
            PortfolioDaily.account_id == acct.id,
            PortfolioDaily.day == asof_date,  # <-- correct column name :contentReference[oaicite:2]{index=2}
        )
    ).scalar_one_or_none()

    daily_ret, cum_ret, drawdown = _compute_return_stats(
        session=session,
        account_id=acct.id,
        day=asof_date,
        equity=val.equity,
        initial_capital=acct.initial_capital,
    )

    holdings_json: Dict[str, Any] = {
        "day": asof_date.isoformat(),
        "cash": val.cash,
        "holdings_value": val.holdings_value,
        "equity": val.equity,
        "gross_exposure": val.gross_exposure,
        "net_exposure": val.net_exposure,
        "missing_prices": list(val.missing_prices),
        "positions": [
            {
                "symbol": vp.symbol,
                "asset_type": vp.asset_type,
                "quantity": vp.quantity,
                "avg_cost": vp.avg_cost,
                "price": vp.price,
                "price_source": vp.price_source,
                "market_value": vp.market_value,
                "unrealized_pnl": vp.unrealized_pnl,
                "unrealized_pnl_pct": vp.unrealized_pnl_pct,
            }
            for vp in val.positions
        ],
    }

    if existing is None:
        row = PortfolioDaily(
            account_id=acct.id,
            day=asof_date,
            equity=val.equity,
            cash=val.cash,
            gross_exposure=val.gross_exposure,
            net_exposure=val.net_exposure,
            daily_return=daily_ret,
            cum_return=cum_ret,
            drawdown=drawdown,
            turnover=None,
            holdings_json=holdings_json,
        )
        session.add(row)
        session.flush()
        return row

    existing.equity = val.equity
    existing.cash = val.cash
    existing.gross_exposure = val.gross_exposure
    existing.net_exposure = val.net_exposure
    existing.daily_return = daily_ret
    existing.cum_return = cum_ret
    existing.drawdown = drawdown
    existing.holdings_json = holdings_json
    session.flush()
    return existing
