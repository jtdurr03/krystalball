# src/krystalball2/portfolio/ledger.py
"""
Portfolio ledger utilities.

This module is the single source of truth for:
- cash balance evolution
- position quantity + average cost updates
- realized P&L on sells
- writing Transactions + updating Positions in the DB

We keep it deterministic and well-tested.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Optional

import sqlalchemy as sa

from krystalball2.config import AppConfig
from krystalball2.db.models import Account, Position, Transaction
from krystalball2.portfolio.costs import FillCosts, apply_equity_fill, apply_metal_fill

Side = Literal["buy", "sell"]
AssetType = Literal["stock", "etf", "crypto", "metal"]


@dataclass(frozen=True)
class ExecutionResult:
    tx_id: int
    symbol: str
    asset_type: str
    side: str
    quantity: float
    ref_price: float
    fill_price: float
    net_cash_delta: float
    total_cost: float
    realized_pnl: float


def _get_or_create_position(session, account_id: int, symbol: str, asset_type: str) -> Position:
    pos = session.execute(
        sa.select(Position).where(
            Position.account_id == account_id,
            Position.symbol == symbol,
            Position.asset_type == asset_type,
        )
    ).scalar_one_or_none()

    if pos is None:
        pos = Position(
            account_id=account_id,
            symbol=symbol,
            asset_type=asset_type,
            quantity=0.0,
            avg_cost=0.0,
            opened_at=None,
        )
        session.add(pos)
        session.flush()
    return pos


def _get_account(session, name: str = "paper") -> Account:
    acct = session.execute(sa.select(Account).where(Account.name == name)).scalar_one()
    return acct


def execute_trade(
    cfg: AppConfig,
    session,
    *,
    ts: datetime,
    trade_date,
    symbol: str,
    asset_type: AssetType,
    side: Side,
    quantity: float,
    ref_price: float,
    reason: Optional[str] = None,
    meta: Optional[dict] = None,
    account_name: str = "paper",
) -> ExecutionResult:
    """
    Execute a simulated trade and write it to DB:
    - updates Position quantity/avg_cost
    - writes Transaction row

    Notes:
    - We do NOT yet maintain a separate cash table; cash will be computed from:
      initial_capital + sum(net_cash_delta) across transactions.
      (We can add cached daily snapshots later for speed.)
    """
    acct = _get_account(session, account_name)
    pos = _get_or_create_position(session, acct.id, symbol, asset_type)

    q = float(quantity)
    if q <= 0:
        raise ValueError("quantity must be > 0")

    # Costs/fill
    if asset_type == "metal":
        costs: FillCosts = apply_metal_fill(cfg.costs, side=side, quantity=q, spot=ref_price)
    else:
        costs = apply_equity_fill(cfg.costs, side=side, quantity=q, ref_price=ref_price)

    fill_price = costs.fill_price

    # Position math + realized pnl
    realized_pnl = 0.0

    if side == "buy":
        new_qty = float(pos.quantity) + q
        if new_qty <= 0:
            raise RuntimeError("buy resulted in non-positive quantity (should not happen)")

        # Weighted average cost uses FILL price (includes spread/slippage), excludes fees
        # Fees are tracked separately in the transaction costs.
        prev_cost_basis = float(pos.avg_cost) * float(pos.quantity)
        add_cost_basis = q * float(fill_price)
        pos.avg_cost = (prev_cost_basis + add_cost_basis) / new_qty
        pos.quantity = new_qty
        if pos.opened_at is None:
            pos.opened_at = ts

    elif side == "sell":
        if q > float(pos.quantity) + 1e-12:
            raise ValueError(f"insufficient quantity to sell: have={pos.quantity} sell={q}")

        # Realized P&L against avg_cost, using fill_price
        realized_pnl = q * (float(fill_price) - float(pos.avg_cost))

        new_qty = float(pos.quantity) - q
        pos.quantity = new_qty

        # If fully closed, reset avg_cost
        if new_qty <= 1e-12:
            pos.quantity = 0.0
            pos.avg_cost = 0.0
            pos.opened_at = None
    else:
        raise ValueError(f"bad side: {side}")

    # Persist transaction
    tx = Transaction(
        account_id=acct.id,
        run_id=None,
        ts=ts,
        trade_date=trade_date,
        symbol=symbol,
        asset_type=asset_type,
        side=side,
        quantity=q,
        ref_price=float(costs.ref_price),
        fill_price=float(costs.fill_price),
        gross_notional=float(costs.gross_notional),
        fees_fixed=float(costs.fees_fixed),
        fees_percent=float(costs.fees_percent),
        spread_cost=float(costs.spread_cost),
        total_cost=float(costs.total_cost),
        net_cash_delta=float(costs.net_cash_delta),
        reason=reason,
        meta=meta,
    )
    session.add(tx)
    session.flush()

    return ExecutionResult(
        tx_id=int(tx.id),
        symbol=symbol,
        asset_type=asset_type,
        side=side,
        quantity=q,
        ref_price=float(costs.ref_price),
        fill_price=float(costs.fill_price),
        net_cash_delta=float(costs.net_cash_delta),
        total_cost=float(costs.total_cost),
        realized_pnl=float(realized_pnl),
    )


def compute_cash(session, account_name: str = "paper") -> float:
    """
    Cash = initial_capital + sum(net_cash_delta)
    """
    acct = _get_account(session, account_name)
    total = session.execute(
        sa.select(sa.func.coalesce(sa.func.sum(Transaction.net_cash_delta), 0.0)).where(Transaction.account_id == acct.id)
    ).scalar_one()
    return float(acct.initial_capital) + float(total)


def list_positions(session, account_name: str = "paper") -> list[Position]:
    acct = _get_account(session, account_name)
    return list(
        session.execute(
            sa.select(Position).where(
                Position.account_id == acct.id,
                Position.quantity > 1e-12,
            )
        ).scalars().all()
    )
