# src/krystalball2/portfolio/costs.py
"""
Transaction cost model for simulated fills.

We model:
- fixed fee per trade
- percent fee (each side)
- slippage (bps each side)
- spread (bps each side)
- metals: buy at spot*(1+spread), sell at spot*(1-spread)

All outputs are explicit so performance attribution is transparent.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from krystalball2.config import CostModelConfig


Side = Literal["buy", "sell"]


@dataclass(frozen=True)
class FillCosts:
    ref_price: float
    fill_price: float

    gross_notional: float  # abs(qty) * fill_price
    fees_fixed: float
    fees_percent: float
    spread_cost: float
    total_cost: float
    net_cash_delta: float  # + for sells, - for buys (includes costs)


def _bps_to_frac(bps: float) -> float:
    return float(bps) / 10_000.0


def apply_equity_fill(
    cfg: CostModelConfig,
    *,
    side: Side,
    quantity: float,
    ref_price: float,
) -> FillCosts:
    """
    Equity/ETF/Crypto fill model.

    We model fill_price as ref_price adjusted for:
      - spread bps (buy worse, sell worse)
      - slippage bps (buy worse, sell worse)

    Fees:
      - fixed fee
      - percent fee on gross notional
    """
    q = float(quantity)
    if q <= 0:
        raise ValueError("quantity must be > 0")
    p = float(ref_price)
    if p <= 0:
        raise ValueError("ref_price must be > 0")

    spread = _bps_to_frac(cfg.spread_bps)
    slip = _bps_to_frac(cfg.slippage_bps)

    # Worst-case execution directionally
    if side == "buy":
        fill_price = p * (1.0 + spread + slip)
        gross = q * fill_price
        spread_cost = q * p * spread  # attribution approx vs mid
        fees_percent = gross * float(cfg.percent_fee)
        fees_fixed = float(cfg.fixed_fee_per_trade)
        total_cost = fees_fixed + fees_percent + spread_cost
        net_cash_delta = -(gross + fees_fixed + fees_percent)  # spread already in fill_price
    elif side == "sell":
        fill_price = p * (1.0 - spread - slip)
        gross = q * fill_price
        spread_cost = q * p * spread
        fees_percent = gross * float(cfg.percent_fee)
        fees_fixed = float(cfg.fixed_fee_per_trade)
        total_cost = fees_fixed + fees_percent + spread_cost
        net_cash_delta = +(gross - fees_fixed - fees_percent)
    else:
        raise ValueError(f"bad side: {side}")

    return FillCosts(
        ref_price=p,
        fill_price=float(fill_price),
        gross_notional=float(gross),
        fees_fixed=float(fees_fixed),
        fees_percent=float(fees_percent),
        spread_cost=float(spread_cost),
        total_cost=float(total_cost),
        net_cash_delta=float(net_cash_delta),
    )


def apply_metal_fill(
    cfg: CostModelConfig,
    *,
    side: Side,
    quantity: float,
    spot: float,
) -> FillCosts:
    """
    Metals fill model: buy at spot*(1+metals_spread_pct), sell at spot*(1-metals_spread_pct).
    We keep percent_fee/fixed_fee as well for consistency (configurable).
    """
    q = float(quantity)
    if q <= 0:
        raise ValueError("quantity must be > 0")
    s = float(spot)
    if s <= 0:
        raise ValueError("spot must be > 0")

    msp = float(cfg.metals_spread_pct)

    if side == "buy":
        fill_price = s * (1.0 + msp)
        gross = q * fill_price
        spread_cost = q * s * msp
        fees_percent = gross * float(cfg.percent_fee)
        fees_fixed = float(cfg.fixed_fee_per_trade)
        total_cost = fees_fixed + fees_percent + spread_cost
        net_cash_delta = -(gross + fees_fixed + fees_percent)
    elif side == "sell":
        fill_price = s * (1.0 - msp)
        gross = q * fill_price
        spread_cost = q * s * msp
        fees_percent = gross * float(cfg.percent_fee)
        fees_fixed = float(cfg.fixed_fee_per_trade)
        total_cost = fees_fixed + fees_percent + spread_cost
        net_cash_delta = +(gross - fees_fixed - fees_percent)
    else:
        raise ValueError(f"bad side: {side}")

    return FillCosts(
        ref_price=s,
        fill_price=float(fill_price),
        gross_notional=float(gross),
        fees_fixed=float(fees_fixed),
        fees_percent=float(fees_percent),
        spread_cost=float(spread_cost),
        total_cost=float(total_cost),
        net_cash_delta=float(net_cash_delta),
    )
