# src/krystalball2/scheduler/runner.py
"""
Run lifecycle orchestration for KrystalBall2.

Implemented steps:
- Create a Run row
- Ensure default 'paper' account exists
- Ingest NEWS (RSS) into DB
- Ingest PRICES (daily OHLC via provider) into DB
- NLP daily signals (DailyEntitySignal) from ingested news
- DECISION run: generate trades + execute paper transactions + write Decision
- Value portfolio and upsert PortfolioDaily snapshot
- Draft a daily post thread (stored in Decision.explanations; Post row stores hash/status)
- Mark ended_at + status + notes

Safety / behavior:
- If timezone data missing on Windows, falls back to UTC date (and notes it).
- Ingestion failures do NOT crash the process; they downgrade status to "warning" and record the error.
- If data is missing and cfg.no_trade_on_missing_data is True, the bot will NO-TRADE and draft a data-issue update.
- No “guaranteed profit” language; posts end with required disclaimer.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from hashlib import sha256
from logging.handlers import RotatingFileHandler
from math import floor, sqrt
from pathlib import Path
from typing import Optional

import logging
import sqlalchemy as sa
from sqlalchemy.orm import Session

from krystalball2.config import AppConfig, RunType
from krystalball2.data.news import ingest_news
from krystalball2.data.prices import ingest_prices
from krystalball2.db.engine import create_engine_from_config, create_session_factory, session_scope
from krystalball2.db.models import (
    Account,
    DailyEntitySignal,
    Decision,
    Entity,
    NewsItem,
    PortfolioDaily,
    Position,
    Post,
    PriceBarDaily,
    Run,
    SignalNewsLink,
    Transaction,
)

try:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
except Exception:  # pragma: no cover
    ZoneInfo = None  # type: ignore
    ZoneInfoNotFoundError = Exception  # type: ignore

# Optional NLP step (module may not exist early in bootstrap)
try:  # pragma: no cover
    from krystalball2.nlp.pipeline import run_daily_nlp
except Exception:  # pragma: no cover
    run_daily_nlp = None  # type: ignore

from krystalball2.portfolio.valuation import value_portfolio, write_daily_snapshot

logger = logging.getLogger(__name__)


def _setup_file_logging(cfg: AppConfig) -> None:
    """
    Ensure we have a rotating file log at ./data/krystalball2.log.

    We keep this light and non-invasive:
    - If user already configured logging handlers elsewhere, we don't override them.
    - If no file handler exists, we add one.
    """
    try:
        root = logging.getLogger()
        # If any handler already exists, keep it — but ensure we have a file handler for monitoring.
        have_file = any(isinstance(h, RotatingFileHandler) for h in root.handlers)

        if not have_file:
            data_dir = Path.cwd() / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            log_path = data_dir / "krystalball2.log"

            fh = RotatingFileHandler(
                log_path,
                maxBytes=5 * 1024 * 1024,  # 5MB
                backupCount=5,
                encoding="utf-8",
            )
            fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
            fh.setFormatter(fmt)
            fh.setLevel(logging.INFO)

            # If no handlers at all, also add a basic console handler (dev-friendly).
            if not root.handlers:
                ch = logging.StreamHandler()
                ch.setFormatter(fmt)
                ch.setLevel(logging.INFO)
                root.addHandler(ch)

            root.addHandler(fh)

        # Ensure root level isn't too restrictive
        if root.level > logging.INFO:
            root.setLevel(logging.INFO)

    except Exception:
        # Logging must never break the bot.
        return


@dataclass(frozen=True)
class RunResult:
    run_id: int
    run_type: str
    asof_date: date
    status: str
    notes: Optional[str] = None


@dataclass(frozen=True)
class TradeLine:
    symbol: str
    side: str  # "buy" | "sell"
    qty: float
    ref_price: float
    gross: float
    fees_fixed: float
    fees_percent: float
    spread_cost: float
    total_cost: float
    net_cash_delta: float
    reason: str


@dataclass(frozen=True)
class DecisionSummary:
    strategy: str
    trades: list[TradeLine]
    top_headlines: list[str]
    note: str


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _today_local(cfg: AppConfig) -> tuple[date, Optional[str]]:
    tz_name = cfg.schedule.timezone

    if ZoneInfo is None:
        return datetime.now(timezone.utc).date(), "ZoneInfo unavailable; using UTC date."

    try:
        tz = ZoneInfo(tz_name)
        return datetime.now(tz).date(), None
    except ZoneInfoNotFoundError:
        return (
            datetime.now(timezone.utc).date(),
            f"tzdata missing for '{tz_name}'; using UTC date. (Install: pip install tzdata)",
        )


def _ensure_default_account(session: Session, cfg: AppConfig) -> Account:
    name = "paper"
    acct = session.execute(sa.select(Account).where(Account.name == name)).scalar_one_or_none()
    if acct is None:
        acct = Account(name=name, base_currency="USD", initial_capital=float(cfg.initial_capital))
        session.add(acct)
        session.flush()
    return acct


def _zscores(values: dict[str, float]) -> dict[str, float]:
    if not values:
        return {}
    xs = list(values.values())
    mu = sum(xs) / len(xs)
    var = sum((x - mu) ** 2 for x in xs) / max(1, (len(xs) - 1))
    sd = sqrt(var) if var > 0 else 0.0
    if sd <= 0:
        return {k: 0.0 for k in values}
    return {k: (v - mu) / sd for k, v in values.items()}


def _fetch_closes(
    session: Session,
    *,
    provider: str,
    symbol: str,
    asof_day: date,
    lookback_days: int,
) -> list[float]:
    rows = (
        session.execute(
            sa.select(PriceBarDaily.day, PriceBarDaily.close)
            .where(
                PriceBarDaily.provider == provider,
                PriceBarDaily.ticker == symbol,
                PriceBarDaily.day <= asof_day,
                PriceBarDaily.close.is_not(None),
            )
            .order_by(PriceBarDaily.day.desc())
            .limit(int(lookback_days))
        )
        .all()
    )
    # rows are newest->oldest; return oldest->newest
    rows = list(reversed(rows))
    return [float(r[1]) for r in rows if r[1] is not None]


def _momentum_lookback(closes: list[float]) -> float:
    if len(closes) < 2:
        return 0.0
    first = closes[0]
    last = closes[-1]
    if first <= 0:
        return 0.0
    return (last / first) - 1.0


def _volatility(closes: list[float]) -> float:
    if len(closes) < 3:
        return 0.0
    rets: list[float] = []
    for i in range(1, len(closes)):
        p0 = closes[i - 1]
        p1 = closes[i]
        if p0 <= 0:
            continue
        rets.append((p1 / p0) - 1.0)
    if len(rets) < 2:
        return 0.0
    mu = sum(rets) / len(rets)
    var = sum((r - mu) ** 2 for r in rets) / max(1, (len(rets) - 1))
    return sqrt(var)


def _costs_for_trade(cfg: AppConfig, *, side: str, asset_type: str, gross: float) -> tuple[float, float, float, float]:
    """
    Returns: fees_fixed, fees_percent, spread_cost, total_cost
    spread_cost models bid/ask + slippage impact as a pure cost (doesn't change fill_price).
    """
    fees_fixed = float(cfg.costs.fixed_fee_per_trade)
    fees_percent = float(gross) * float(cfg.costs.percent_fee)

    if asset_type == "metal":
        spread_cost = 0.0
    else:
        bps = float(cfg.costs.slippage_bps) + (float(cfg.costs.spread_bps) / 2.0)
        spread_cost = float(gross) * (bps / 10_000.0)

    total_cost = fees_fixed + fees_percent + spread_cost
    return fees_fixed, fees_percent, spread_cost, total_cost


def _determine_asset_type(cfg: AppConfig, symbol: str) -> str:
    if symbol in set(cfg.universe.metals):
        return "metal"
    if symbol.upper().endswith("-USD"):
        return "crypto"
    return "equity"


def _get_ref_price(session: Session, *, provider: str, symbol: str, asof_day: date) -> Optional[float]:
    row = session.execute(
        sa.select(PriceBarDaily.close)
        .where(
            PriceBarDaily.provider == provider,
            PriceBarDaily.ticker == symbol,
            PriceBarDaily.day <= asof_day,
            PriceBarDaily.close.is_not(None),
        )
        .order_by(PriceBarDaily.day.desc())
        .limit(1)
    ).scalar_one_or_none()
    return float(row) if row is not None else None


def _get_cash(session: Session, *, account_id: int, initial_capital: float, asof_day: date) -> float:
    delta = session.execute(
        sa.select(sa.func.coalesce(sa.func.sum(Transaction.net_cash_delta), 0.0))
        .where(Transaction.account_id == account_id, Transaction.trade_date <= asof_day)
    ).scalar_one()
    return float(initial_capital) + float(delta or 0.0)


def _get_positions(session: Session, *, account_id: int) -> dict[str, Position]:
    rows = session.execute(sa.select(Position).where(Position.account_id == account_id)).scalars().all()
    return {p.symbol: p for p in rows}


def _compute_equity(
    session: Session,
    *,
    cfg: AppConfig,
    provider: str,
    account_id: int,
    asof_day: date,
) -> tuple[float, float, dict[str, float]]:
    pos = _get_positions(session, account_id=account_id)
    cash = _get_cash(session, account_id=account_id, initial_capital=float(cfg.initial_capital), asof_day=asof_day)

    prices: dict[str, float] = {}
    mv = 0.0
    for sym, p in pos.items():
        if float(p.qty) == 0:
            continue
        ref = _get_ref_price(session, provider=provider, symbol=sym, asof_day=asof_day)
        if ref is None:
            continue
        prices[sym] = ref
        mv += float(p.qty) * float(ref)

    equity = cash + mv
    return equity, cash, prices


def _top_headlines_for_day(session: Session, *, asof_day: date, limit: int = 5) -> list[str]:
    """
    Uses DailyEntitySignal -> SignalNewsLink -> NewsItem to pick top headlines.
    """
    sig_rows = (
        session.execute(
            sa.select(DailyEntitySignal.id)
            .where(DailyEntitySignal.day == asof_day)
            .order_by(sa.desc(sa.func.abs(sa.coalesce(DailyEntitySignal.sentiment_weighted, 0.0))))
            .limit(25)
        )
        .scalars()
        .all()
    )
    if not sig_rows:
        return []

    news_ids = (
        session.execute(
            sa.select(SignalNewsLink.news_id)
            .where(SignalNewsLink.signal_id.in_(list(sig_rows)))
            .order_by(SignalNewsLink.rank.asc())
        )
        .scalars()
        .all()
    )
    if not news_ids:
        return []

    seen: set[int] = set()
    uniq: list[int] = []
    for nid in news_ids:
        if nid in seen:
            continue
        seen.add(int(nid))
        uniq.append(int(nid))
        if len(uniq) >= limit:
            break

    items = session.execute(sa.select(NewsItem).where(NewsItem.id.in_(uniq))).scalars().all()
    by_id = {int(i.id): i for i in items}

    out: list[str] = []
    for nid in uniq:
        it = by_id.get(int(nid))
        if it is None:
            continue
        title = (it.title or "").strip()
        if title:
            out.append(title)
    return out


def _decide_trades(
    session: Session,
    *,
    cfg: AppConfig,
    provider: str,
    account_id: int,
    asof_day: date,
    equity: float,
    cash: float,
    current_prices: dict[str, float],
) -> tuple[list[TradeLine], dict]:
    """
    Returns: (trade_lines, decision_payload_for_db)
    """
    universe = [t for t in cfg.effective_universe() if t not in set(cfg.universe.metals)]
    strat = cfg.strategy.name.lower().strip()

    mom: dict[str, float] = {}
    vol: dict[str, float] = {}
    last_px: dict[str, float] = {}
    for sym in universe:
        closes = _fetch_closes(
            session,
            provider=provider,
            symbol=sym,
            asof_day=asof_day,
            lookback_days=int(cfg.strategy.lookback_days),
        )
        if len(closes) < 2:
            continue
        m = _momentum_lookback(closes)
        v = _volatility(closes)
        mom[sym] = m
        vol[sym] = v
        last_px[sym] = closes[-1]

    news_raw: dict[str, float] = {}
    if strat in ("news", "news_tilt", "newstilt"):
        rows = (
            session.execute(
                sa.select(DailyEntitySignal, Entity)
                .join(Entity, Entity.id == DailyEntitySignal.entity_id)
                .where(DailyEntitySignal.day == asof_day, Entity.ticker.is_not(None))
            )
            .all()
        )
        for sig, ent in rows:
            t = (ent.ticker or "").strip().upper()
            if not t or t not in universe:
                continue
            news_raw[t] = float(sig.sentiment_weighted or 0.0)

    k = int(cfg.strategy.target_position_count)
    max_vol = float(cfg.strategy.max_volatility)

    targets: dict[str, float] = {}

    if strat == "baseline":
        picks = [
            s for s in mom.keys()
            if mom.get(s, 0.0) > 0.0 and vol.get(s, 0.0) <= max_vol and s in last_px
        ]
        picks.sort(key=lambda s: mom.get(s, 0.0), reverse=True)
        picks = picks[:k]

        if picks:
            investable = 1.0 - float(cfg.risk.min_cash_reserve_pct)
            per = min(investable / len(picks), float(cfg.risk.max_position_pct))
            for s in picks:
                targets[s] = per

    else:
        mom_z = _zscores({s: mom[s] for s in mom if s in last_px})
        news_z = _zscores(news_raw)
        scores: dict[str, float] = {}
        for s in set(mom_z) | set(news_z):
            scores[s] = float(cfg.strategy.momentum_weight) * mom_z.get(s, 0.0) + float(cfg.strategy.news_weight) * news_z.get(s, 0.0)

        picks = [s for s in scores if s in last_px and vol.get(s, 0.0) <= max_vol]
        picks.sort(key=lambda s: scores.get(s, 0.0), reverse=True)
        picks = picks[:k]

        if picks:
            investable = 1.0 - float(cfg.risk.min_cash_reserve_pct)
            per = min(investable / len(picks), float(cfg.risk.max_position_pct))
            for s in picks:
                if scores.get(s, 0.0) > 0.0:
                    targets[s] = per

    held = _get_positions(session, account_id=account_id)
    if cfg.risk.enable_stops:
        for sym, p in held.items():
            if float(p.qty) <= 0:
                continue
            px = current_prices.get(sym) or last_px.get(sym)
            if px is None or float(p.avg_cost) <= 0:
                continue
            ret = (float(px) / float(p.avg_cost)) - 1.0
            if ret <= -float(cfg.risk.stop_loss_pct):
                targets.pop(sym, None)
            if ret >= float(cfg.risk.take_profit_pct):
                targets.pop(sym, None)

    investable_equity = float(equity) * (1.0 - float(cfg.risk.min_cash_reserve_pct))
    max_pos_value = float(equity) * float(cfg.risk.max_position_pct)

    cur_values: dict[str, float] = {}
    for sym, p in held.items():
        px = current_prices.get(sym) or last_px.get(sym)
        if px is None:
            continue
        cur_values[sym] = float(p.qty) * float(px)

    all_syms = set(cur_values) | set(targets)

    desired_value: dict[str, float] = {}
    for sym in all_syms:
        w = float(targets.get(sym, 0.0))
        v = min(investable_equity * w, max_pos_value) if w > 0 else 0.0
        desired_value[sym] = float(v)

    intents: list[tuple[str, str, float, float, str]] = []
    for sym in sorted(all_syms):
        px = current_prices.get(sym) or last_px.get(sym)
        if px is None or px <= 0:
            continue
        cur_v = float(cur_values.get(sym, 0.0))
        des_v = float(desired_value.get(sym, 0.0))
        delta = des_v - cur_v

        if abs(delta) < 25.0:
            continue

        side = "buy" if delta > 0 else "sell"
        qty = abs(delta) / float(px)

        if not cfg.strategy.allow_fractional_shares:
            qty = float(floor(qty))

        if qty <= 0:
            continue

        if side == "sell":
            held_qty = float(held.get(sym).qty) if sym in held else 0.0
            if not cfg.strategy.allow_fractional_shares:
                held_qty = float(floor(held_qty))
            qty = min(qty, held_qty)
            if qty <= 0:
                continue

        reason = (
            f"strategy={cfg.strategy.name}"
            + (f", mom={mom.get(sym, 0.0):+.2%}" if sym in mom else "")
            + (f", news={news_raw.get(sym, 0.0):+.2f}" if sym in news_raw else "")
        )
        intents.append((sym, side, float(qty), float(px), reason))

    sells = [x for x in intents if x[1] == "sell"]
    buys = [x for x in intents if x[1] == "buy"]

    reserve = float(equity) * float(cfg.risk.min_cash_reserve_pct)
    spendable = max(0.0, float(cash) - reserve)

    est_total = 0.0
    for sym, side, qty, px, _ in buys:
        asset_type = _determine_asset_type(cfg, sym)
        gross = float(qty) * float(px)
        _, _, _, tot = _costs_for_trade(cfg, side=side, asset_type=asset_type, gross=gross)
        est_total += gross + tot

    scale = 1.0
    if est_total > 0 and est_total > spendable:
        scale = spendable / est_total

    trades: list[TradeLine] = []

    def _add_trade(sym: str, side: str, qty: float, px: float, reason: str) -> None:
        asset_type = _determine_asset_type(cfg, sym)

        if asset_type == "metal":
            px_eff = float(px) * (1.0 + float(cfg.costs.metals_spread_pct)) if side == "buy" else float(px) * (1.0 - float(cfg.costs.metals_spread_pct))
        else:
            px_eff = float(px)

        gross = float(qty) * float(px_eff)
        fees_fixed, fees_percent, spread_cost, total_cost = _costs_for_trade(cfg, side=side, asset_type=asset_type, gross=gross)

        if side == "buy":
            net = -(gross + total_cost)
        else:
            net = gross - total_cost

        trades.append(
            TradeLine(
                symbol=sym,
                side=side,
                qty=float(qty),
                ref_price=float(px_eff),
                gross=float(gross),
                fees_fixed=float(fees_fixed),
                fees_percent=float(fees_percent),
                spread_cost=float(spread_cost),
                total_cost=float(total_cost),
                net_cash_delta=float(net),
                reason=reason,
            )
        )

    for sym, side, qty, px, reason in sells:
        _add_trade(sym, side, qty, px, reason)

    for sym, side, qty, px, reason in buys:
        q = float(qty) * float(scale)
        if not cfg.strategy.allow_fractional_shares:
            q = float(floor(q))
        if q <= 0:
            continue
        _add_trade(sym, side, q, px, reason)

    payload = {
        "strategy": cfg.strategy.name,
        "targets": targets,
        "features": {
            "momentum": {k: float(v) for k, v in mom.items()},
            "volatility": {k: float(v) for k, v in vol.items()},
            "news_raw": {k: float(v) for k, v in news_raw.items()},
        },
    }

    return trades, payload


def _execute_trades(
    session: Session,
    *,
    cfg: AppConfig,
    run_id: int,
    account_id: int,
    asof_day: date,
    trades: list[TradeLine],
) -> int:
    """
    Writes Transaction rows and updates Position rows.
    Idempotency guard: if *any* transactions already exist for this account+day, skip execution.
    """
    existing = session.execute(
        sa.select(sa.func.count(Transaction.id))
        .where(Transaction.account_id == account_id, Transaction.trade_date == asof_day)
    ).scalar_one()
    if int(existing or 0) > 0:
        return 0

    pos = _get_positions(session, account_id=account_id)

    executed = 0
    for t in trades:
        if t.qty <= 0:
            continue

        p = pos.get(t.symbol)
        if p is None:
            p = Position(
                account_id=account_id,
                symbol=t.symbol,
                asset_type=_determine_asset_type(cfg, t.symbol),
                qty=0.0,
                avg_cost=0.0,
                last_mark=None,
                updated_at=_now_utc(),
            )
            session.add(p)
            session.flush()
            pos[t.symbol] = p

        old_qty = float(p.qty)
        old_avg = float(p.avg_cost)

        if t.side == "buy":
            add_cost_basis = float(t.gross) + float(t.total_cost)
            new_qty = old_qty + float(t.qty)
            new_avg = (old_avg * old_qty + add_cost_basis) / new_qty if new_qty > 0 else 0.0
            p.qty = float(new_qty)
            p.avg_cost = float(new_avg)
        else:
            new_qty = old_qty - float(t.qty)
            if new_qty <= 1e-12:
                p.qty = 0.0
                p.avg_cost = 0.0
            else:
                p.qty = float(new_qty)

        p.updated_at = _now_utc()

        tr = Transaction(
            account_id=account_id,
            run_id=run_id,
            trade_date=asof_day,
            symbol=t.symbol,
            asset_type=_determine_asset_type(cfg, t.symbol),
            side=t.side,
            qty=float(t.qty),
            fill_price=float(t.ref_price),
            gross_notional=float(t.gross),
            fees_fixed=float(t.fees_fixed),
            fees_percent=float(t.fees_percent),
            spread_cost=float(t.spread_cost),
            total_cost=float(t.total_cost),
            net_cash_delta=float(t.net_cash_delta),
            meta={"reason": t.reason},
            created_at=_now_utc(),
        )
        session.add(tr)
        executed += 1

    return executed


def _split_thread(lines: list[str], *, max_chars: int) -> list[str]:
    tweets: list[str] = []
    cur = ""
    for line in lines:
        line = line.rstrip()
        if not line:
            line = ""
        add = (line + "\n") if line else "\n"
        if len(cur) + len(add) <= max_chars:
            cur += add
        else:
            if cur.strip():
                tweets.append(cur.strip())
            cur = line + "\n"
    if cur.strip():
        tweets.append(cur.strip())
    return tweets


def _draft_thread(
    *,
    cfg: AppConfig,
    run_type: RunType,
    asof_day: date,
    equity: Optional[float],
    prev_equity: Optional[float],
    decision: Optional[DecisionSummary],
) -> list[str]:
    max_chars = int(cfg.posting.max_chars_per_tweet)
    cost_line = f"Costs: fixed=${cfg.costs.fixed_fee_per_trade:.2f}/trade, fee={cfg.costs.percent_fee*100:.2f}%, slip={cfg.costs.slippage_bps:.0f}bps, spread={cfg.costs.spread_bps:.0f}bps."

    lines: list[str] = []
    header = f"KrystalBall2 (paper) — {asof_day.isoformat()} — {run_type.value.upper()}"
    lines.append(header)

    if equity is None:
        lines.append("Portfolio: unavailable (valuation error).")
    else:
        cum = (float(equity) / float(cfg.initial_capital) - 1.0) * 100.0
        if prev_equity is not None and prev_equity > 0:
            day = (float(equity) / float(prev_equity) - 1.0) * 100.0
            lines.append(f"Equity: ${equity:,.2f} | Day: {day:+.2f}% | Cum: {cum:+.2f}%")
        else:
            lines.append(f"Equity: ${equity:,.2f} | Cum: {cum:+.2f}%")

    if decision is not None:
        lines.append(f"Strategy: {decision.strategy}")
        lines.append(cost_line)

        if decision.trades:
            lines.append("Trades executed (paper):")
            for t in decision.trades[:12]:
                lines.append(
                    f"- {t.side.upper()} {t.symbol} qty={t.qty:g} @ {t.ref_price:.2f} "
                    f"(costs={t.total_cost:.2f})"
                )
            if len(decision.trades) > 12:
                lines.append(f"- (+{len(decision.trades)-12} more)")
        else:
            lines.append("Trades executed (paper): none.")

        if decision.top_headlines:
            lines.append("Top news drivers:")
            for h in decision.top_headlines[:5]:
                lines.append(f"- {h}")

        if decision.note:
            lines.append(f"Note: {decision.note}")

    else:
        lines.append(cost_line)
        lines.append("No decision payload available.")

    lines.append("Simulated paper portfolio. Not financial advice.")

    return _split_thread(lines, max_chars=max_chars)


def run_cycle(
    cfg: AppConfig,
    run_type: RunType,
    *,
    asof_date_override: Optional[date] = None,
    dry_run: bool = False,
    backfill_days: Optional[int] = None,
) -> RunResult:
    _setup_file_logging(cfg)

    if dry_run:
        cfg.posting.dry_run = True
        cfg.posting.enable_posting = False

    engine = create_engine_from_config(cfg)
    SessionFactory = create_session_factory(engine)

    if asof_date_override is not None:
        asof_day = asof_date_override
        tz_note = None
    else:
        asof_day, tz_note = _today_local(cfg)

    started = _now_utc()
    run_id: Optional[int] = None

    status: str = "ok"
    note_parts: list[str] = []

    if run_type == RunType.BACKFILL:
        note_parts.append(f"stub backfill (days={backfill_days})")
    elif run_type == RunType.DECISION:
        note_parts.append("pipeline: ingest news+prices + nlp + decision(trade) + snapshot + draft_post")
    else:
        note_parts.append("pipeline: ingest news+prices + snapshot + draft_post")

    if tz_note:
        note_parts.append(tz_note)

    logger.info("run_start type=%s asof=%s dry_run=%s", run_type.value, asof_day.isoformat(), dry_run)

    try:
        with session_scope(SessionFactory) as s:
            _ensure_default_account(s, cfg)
            r = Run(
                run_type=run_type.value,
                asof_date=asof_day,
                started_at=started,
                ended_at=None,
                status="ok",
                config_hash=cfg.config_hash(),
                notes=None,
            )
            s.add(r)
            s.flush()
            run_id = int(r.id)

        inserted_news = 0
        news_err: Optional[str] = None
        try:
            with session_scope(SessionFactory) as s:
                inserted_news = int(ingest_news(cfg, s))
        except Exception as e:
            status = "warning"
            news_err = f"{type(e).__name__}: {e}"

        note_parts.append(f"news_inserted={inserted_news}")
        if news_err:
            note_parts.append(f"news_error={news_err}")
            logger.warning("news_ingest_error run_id=%s %s", run_id, news_err)

        prices_changed = 0
        prices_err: Optional[str] = None
        try:
            tickers = [t for t in cfg.effective_universe() if t not in set(cfg.universe.metals)]
            with session_scope(SessionFactory) as s:
                prices_changed = int(ingest_prices(cfg, s, tickers))
        except Exception as e:
            status = "warning"
            prices_err = f"{type(e).__name__}: {e}"

        note_parts.append(f"prices_changed={prices_changed}")
        if prices_err:
            note_parts.append(f"prices_error={prices_err}")
            logger.warning("price_ingest_error run_id=%s %s", run_id, prices_err)

        if run_type == RunType.DECISION and run_daily_nlp is not None:
            try:
                nlp_res = run_daily_nlp(cfg, SessionFactory, asof_date=asof_day)
                note_parts.append(
                    f"nlp_items={nlp_res.items_scanned} "
                    f"nlp_mentions={nlp_res.mentions_inserted} "
                    f"nlp_signals={nlp_res.signals_upserted} "
                    f"nlp_entities={nlp_res.entities_touched}"
                )
            except Exception as e:
                status = "warning"
                note_parts.append(f"nlp_error={type(e).__name__}: {e}")
                logger.warning("nlp_error run_id=%s %s", run_id, f"{type(e).__name__}: {e}")
        elif run_type == RunType.DECISION:
            note_parts.append("nlp_skipped=missing_module")

        decision_summary: Optional[DecisionSummary] = None
        trades_executed = 0
        trades_for_log: list[TradeLine] = []

        if run_type == RunType.DECISION:
            try:
                provider = str(cfg.prices.provider.value)
                with session_scope(SessionFactory) as s:
                    acct = _ensure_default_account(s, cfg)

                    equity0, cash0, prices = _compute_equity(
                        s,
                        cfg=cfg,
                        provider=provider,
                        account_id=int(acct.id),
                        asof_day=asof_day,
                    )

                    trades, payload = _decide_trades(
                        s,
                        cfg=cfg,
                        provider=provider,
                        account_id=int(acct.id),
                        asof_day=asof_day,
                        equity=equity0,
                        cash=cash0,
                        current_prices=prices,
                    )

                    if cfg.no_trade_on_missing_data:
                        held = _get_positions(s, account_id=int(acct.id))
                        missing = []
                        for sym, p in held.items():
                            if float(p.qty) <= 0:
                                continue
                            if sym not in prices:
                                if _get_ref_price(s, provider=provider, symbol=sym, asof_day=asof_day) is None:
                                    missing.append(sym)
                        for t in trades:
                            if _get_ref_price(s, provider=provider, symbol=t.symbol, asof_day=asof_day) is None:
                                missing.append(t.symbol)
                        if missing:
                            trades = []
                            payload["no_trade_reason"] = f"missing_prices={sorted(set(missing))}"

                    trades_executed = _execute_trades(
                        s,
                        cfg=cfg,
                        run_id=int(run_id),
                        account_id=int(acct.id),
                        asof_day=asof_day,
                        trades=trades,
                    )

                    trades_for_log = list(trades)

                    top_headlines = _top_headlines_for_day(s, asof_day=asof_day, limit=5)
                    decision_summary = DecisionSummary(
                        strategy=cfg.strategy.name,
                        trades=trades,
                        top_headlines=top_headlines,
                        note=str(payload.get("no_trade_reason") or ""),
                    )

                    d = Decision(
                        run_id=int(run_id),
                        asof_date=asof_day,
                        strategy_name=cfg.strategy.name,
                        inputs_summary={
                            "provider": provider,
                            "universe_hash": cfg.universe_hash(),
                            "config_hash": cfg.config_hash(),
                        },
                        candidates=payload.get("features", {}),
                        selected_trades=[
                            {
                                "symbol": t.symbol,
                                "side": t.side,
                                "qty": t.qty,
                                "ref_price": t.ref_price,
                                "gross": t.gross,
                                "total_cost": t.total_cost,
                                "net_cash_delta": t.net_cash_delta,
                                "reason": t.reason,
                            }
                            for t in trades
                        ],
                        explanations={
                            "top_headlines": top_headlines,
                            "note": decision_summary.note,
                        },
                        created_at=_now_utc(),
                    )
                    s.add(d)

                note_parts.append(f"trades_executed={trades_executed}")

                # Trade monitoring lines (log file)
                if trades_for_log:
                    total_cost = sum(float(t.total_cost) for t in trades_for_log)
                    net_cash = sum(float(t.net_cash_delta) for t in trades_for_log)
                    syms = ",".join([t.symbol for t in trades_for_log[:12]])
                    note_parts.append(f"trade_syms={syms}")
                    note_parts.append(f"trade_cost_total={total_cost:.2f}")
                    note_parts.append(f"trade_net_cash={net_cash:.2f}")

                    logger.info(
                        "trade_batch run_id=%s asof=%s n=%d cost_total=%.2f net_cash=%.2f syms=%s",
                        run_id,
                        asof_day.isoformat(),
                        len(trades_for_log),
                        total_cost,
                        net_cash,
                        syms,
                    )
                    for t in trades_for_log:
                        logger.info(
                            "trade run_id=%s asof=%s side=%s sym=%s qty=%.8f px=%.6f gross=%.2f cost=%.2f net_cash=%.2f reason=%s",
                            run_id,
                            asof_day.isoformat(),
                            t.side,
                            t.symbol,
                            float(t.qty),
                            float(t.ref_price),
                            float(t.gross),
                            float(t.total_cost),
                            float(t.net_cash_delta),
                            (t.reason or "").replace("\n", " "),
                        )
                else:
                    logger.info("trade_batch run_id=%s asof=%s n=0", run_id, asof_day.isoformat())

            except Exception as e:
                status = "warning"
                trade_err = f"{type(e).__name__}: {e}"
                note_parts.append(f"trade_error={trade_err}")
                logger.warning("trade_error run_id=%s %s", run_id, trade_err)

        equity = None
        snap_err: Optional[str] = None
        missing_prices = 0
        prev_equity: Optional[float] = None
        try:
            with session_scope(SessionFactory) as s:
                write_daily_snapshot(s, cfg, asof_date=asof_day)
                val = value_portfolio(s, cfg, asof_date=asof_day)
                equity = float(val.equity)
                missing_prices = len(val.missing_prices)

                acct = _ensure_default_account(s, cfg)
                prev = (
                    s.execute(
                        sa.select(PortfolioDaily.equity)
                        .where(PortfolioDaily.account_id == acct.id, PortfolioDaily.asof_date < asof_day)
                        .order_by(PortfolioDaily.asof_date.desc())
                        .limit(1)
                    )
                    .scalar_one_or_none()
                )
                prev_equity = float(prev) if prev is not None else None

        except Exception as e:
            status = "warning"
            snap_err = f"{type(e).__name__}: {e}"

        if missing_prices:
            status = "warning"
            note_parts.append(f"missing_prices={missing_prices}")
        if equity is not None:
            note_parts.append(f"equity={equity:.2f}")
        if snap_err:
            note_parts.append(f"snapshot_error={snap_err}")
            logger.warning("snapshot_error run_id=%s %s", run_id, snap_err)

        post_err: Optional[str] = None
        try:
            thread = _draft_thread(
                cfg=cfg,
                run_type=run_type,
                asof_day=asof_day,
                equity=equity,
                prev_equity=prev_equity,
                decision=decision_summary,
            )
            content = "\n\n".join(thread).strip()
            h = sha256(content.encode("utf-8")).hexdigest()

            if cfg.posting.dry_run or not cfg.posting.enable_posting:
                print("")
                for i, t in enumerate(thread, start=1):
                    print(f"[draft {i}/{len(thread)}]\n{t}\n")

            with session_scope(SessionFactory) as s:
                d = s.execute(sa.select(Decision).where(Decision.run_id == int(run_id))).scalar_one_or_none()
                if d is not None:
                    ex = dict(d.explanations or {})
                    ex["thread"] = thread
                    d.explanations = ex

                p = s.execute(
                    sa.select(Post).where(Post.asof_date == asof_day, Post.post_type == run_type.value)
                ).scalar_one_or_none()
                if p is None:
                    p = Post(
                        run_id=int(run_id),
                        asof_date=asof_day,
                        post_type=run_type.value,
                        status="draft",
                        platform="x",
                        content_hash=h,
                        tweet_ids=None,
                        last_error=None,
                        posted_at=None,
                        updated_at=_now_utc(),
                    )
                    s.add(p)
                else:
                    p.run_id = int(run_id)
                    p.status = "draft"
                    p.platform = "x"
                    p.content_hash = h
                    p.updated_at = _now_utc()

            note_parts.append("post_draft=1")
        except Exception as e:
            status = "warning"
            post_err = f"{type(e).__name__}: {e}"
            note_parts.append(f"post_error={post_err}")
            logger.warning("post_error run_id=%s %s", run_id, post_err)

        ended = _now_utc()
        notes = " | ".join(note_parts)

        with session_scope(SessionFactory) as s:
            r2 = s.get(Run, run_id)
            if r2 is not None:
                r2.ended_at = ended
                r2.status = status
                r2.notes = notes

        logger.info("run_end run_id=%s type=%s asof=%s status=%s", run_id, run_type.value, asof_day.isoformat(), status)
        return RunResult(run_id=run_id, run_type=run_type.value, asof_date=asof_day, status=status, notes=notes)

    except Exception as e:
        status = "error"
        ended = _now_utc()
        err_notes = f"{type(e).__name__}: {e}"
        notes = " | ".join(note_parts + [err_notes])

        if run_id is not None:
            try:
                with session_scope(SessionFactory) as s:
                    r2 = s.get(Run, run_id)
                    if r2 is not None:
                        r2.ended_at = ended
                        r2.status = status
                        r2.notes = notes
            except Exception:
                pass

        logger.exception("run_fatal run_id=%s type=%s asof=%s", run_id, run_type.value, asof_day.isoformat())
        return RunResult(run_id=run_id or -1, run_type=run_type.value, asof_date=asof_day, status=status, notes=notes)
