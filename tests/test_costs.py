# tests/test_costs.py
from __future__ import annotations

from krystalball2.config import CostModelConfig
from krystalball2.portfolio.costs import apply_equity_fill, apply_metal_fill


def test_equity_buy_increases_fill_price_and_negative_cash() -> None:
    cfg = CostModelConfig(
        fixed_fee_per_trade=0.0,
        percent_fee=0.001,
        slippage_bps=10.0,  # 0.10%
        spread_bps=10.0,    # 0.10%
        metals_spread_pct=0.003,
    )
    res = apply_equity_fill(cfg, side="buy", quantity=10, ref_price=100.0)

    assert res.fill_price > 100.0
    assert res.gross_notional > 0
    assert res.net_cash_delta < 0
    assert res.fees_percent > 0
    assert res.total_cost > 0


def test_equity_sell_decreases_fill_price_and_positive_cash() -> None:
    cfg = CostModelConfig(
        fixed_fee_per_trade=1.0,
        percent_fee=0.001,
        slippage_bps=5.0,
        spread_bps=5.0,
        metals_spread_pct=0.003,
    )
    res = apply_equity_fill(cfg, side="sell", quantity=2, ref_price=50.0)

    assert res.fill_price < 50.0
    assert res.net_cash_delta > 0
    assert res.fees_fixed == 1.0
    assert res.total_cost > 0


def test_metal_spread_applies() -> None:
    cfg = CostModelConfig(
        fixed_fee_per_trade=0.0,
        percent_fee=0.0,
        slippage_bps=0.0,
        spread_bps=0.0,
        metals_spread_pct=0.01,  # 1%
    )

    buy = apply_metal_fill(cfg, side="buy", quantity=1, spot=2000.0)
    sell = apply_metal_fill(cfg, side="sell", quantity=1, spot=2000.0)

    assert buy.fill_price == 2000.0 * 1.01
    assert sell.fill_price == 2000.0 * 0.99
