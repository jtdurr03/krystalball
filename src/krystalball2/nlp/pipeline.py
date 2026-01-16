# src/krystalball2/nlp/pipeline.py
"""
NLP / signal extraction pipeline (CPU-friendly, explainable).

Goals:
- Extract entities from daily news (tickers + a few macro/sector topics)
- Compute simple sentiment (VADER if available; otherwise lightweight fallback)
- Store:
  - Entity
  - NewsEntityMention (per article)
  - DailyEntitySignal (per entity per day, with top 3 headline IDs)

Design notes:
- Idempotent for a given day: deletes existing mentions/signals for that day window and recomputes
- Explainable: we store top_news_item_ids per entity based on absolute sentiment magnitude
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
import math
import re
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import sqlalchemy as sa
from sqlalchemy.orm import Session, sessionmaker

from krystalball2.config import AppConfig
from krystalball2.db.models import DailyEntitySignal, Entity, NewsEntityMention, NewsItem


# ---------------------------
# Results
# ---------------------------

@dataclass(frozen=True)
class NLPResult:
    # How many news/items were scanned during NLP extraction
    items_scanned: int = 0

    asof_date: date
    news_items_scanned: int
    mentions_inserted: int
    signals_upserted: int
    unique_entities_touched: int


# ---------------------------
# Sentiment (VADER optional)
# ---------------------------

class _Sentiment:
    def score(self, text: str) -> float:
        raise NotImplementedError


class _VaderSentiment(_Sentiment):
    def __init__(self) -> None:
        # Optional dependency
        from vaderSentiment.vaderSentiment import SentimentIntensityAnalyzer  # type: ignore

        self._an = SentimentIntensityAnalyzer()

    def score(self, text: str) -> float:
        if not text.strip():
            return 0.0
        # compound is [-1, 1]
        return float(self._an.polarity_scores(text).get("compound", 0.0))


class _FallbackLexiconSentiment(_Sentiment):
    """
    Tiny, fast, deterministic fallback (NOT a model; just a heuristic).
    Outputs roughly in [-1, 1].
    """

    _POS = {
        "beat",
        "beats",
        "surge",
        "surged",
        "rally",
        "rallies",
        "rallied",
        "record",
        "upgrade",
        "upgrades",
        "upgraded",
        "growth",
        "strong",
        "strength",
        "profit",
        "profits",
        "bull",
        "bullish",
        "rebound",
        "rebounded",
        "optimism",
        "raise",
        "raises",
        "raised",
        "guidance raised",
        "outperform",
        "positive",
    }
    _NEG = {
        "miss",
        "misses",
        "missed",
        "plunge",
        "plunged",
        "selloff",
        "sell-off",
        "downgrade",
        "downgrades",
        "downgraded",
        "decline",
        "declines",
        "declined",
        "weak",
        "warning",
        "warns",
        "warned",
        "loss",
        "losses",
        "bear",
        "bearish",
        "recession",
        "layoff",
        "layoffs",
        "negative",
        "lawsuit",
        "probe",
        "inflation hotter",
    }

    def score(self, text: str) -> float:
        t = (text or "").lower()
        if not t.strip():
            return 0.0

        # quick token-ish counts
        pos = 0
        neg = 0

        # phrase hits first
        for p in ("guidance raised", "inflation hotter"):
            if p in t:
                (pos := pos + 1) if p in self._POS else (neg := neg + 1)

        # word hits
        words = re.findall(r"[a-zA-Z]+", t)
        for w in words:
            if w in self._POS:
                pos += 1
            elif w in self._NEG:
                neg += 1

        if pos == 0 and neg == 0:
            return 0.0

        raw = (pos - neg) / float(pos + neg)
        # clamp (already in [-1, 1])
        return float(max(-1.0, min(1.0, raw)))


def _make_sentiment(cfg: AppConfig) -> _Sentiment:
    # cfg.nlp.sentiment_model currently only "vader"; support fallback when missing
    if cfg.nlp.sentiment_model == "vader":
        try:
            return _VaderSentiment()
        except Exception:
            return _FallbackLexiconSentiment()
    return _FallbackLexiconSentiment()


# ---------------------------
# Entity extraction
# ---------------------------

@dataclass(frozen=True)
class ExtractedEntity:
    name: str
    entity_type: str  # ticker|macro|sector
    ticker: Optional[str]
    confidence: float
    reason_tags: Dict[str, object]


_MACRO_KEYWORDS: Dict[str, List[str]] = {
    "Federal Reserve": ["fed", "federal reserve", "powell", "fomc"],
    "Interest Rates": ["rate cut", "rate hike", "interest rate", "yields", "bond yield"],
    "Inflation": ["inflation", "cpi", "pce", "prices rose", "prices fall"],
    "Jobs / Labor": ["jobs report", "employment", "unemployment", "payrolls", "wages"],
    "Oil / Energy": ["crude", "oil", "opec", "brent", "wti"],
    "Gold": ["gold", "xau"],
    "Silver": ["silver", "xag"],
    "Bitcoin / Crypto": ["bitcoin", "btc", "crypto", "ethereum", "eth"],
}

_SECTOR_KEYWORDS: Dict[str, List[str]] = {
    "Technology": ["tech", "semiconductor", "chips", "ai", "cloud"],
    "Energy": ["energy", "oil", "gas", "opec"],
    "Financials": ["bank", "banks", "financials", "lender"],
    "Healthcare": ["healthcare", "pharma", "drugmaker", "biotech"],
    "Industrials": ["industrial", "aerospace", "defense", "machinery"],
    "Consumer": ["consumer", "retail", "e-commerce", "spending"],
}


def _compile_ticker_patterns(tickers: Sequence[str]) -> Dict[str, re.Pattern]:
    """
    Build regex patterns that handle tickers like BRK-B and avoid matching inside words.
    """
    out: Dict[str, re.Pattern] = {}
    for t in tickers:
        t = t.strip().upper()
        if not t:
            continue
        escaped = re.escape(t)
        # match $TICKER or standalone token-ish: not preceded/followed by alnum/underscore
        pat = rf"(\${escaped})(?![A-Z0-9_])|(?<![A-Z0-9_])({escaped})(?![A-Z0-9_])"
        out[t] = re.compile(pat, flags=re.IGNORECASE)
    return out


def extract_entities(cfg: AppConfig, text: str) -> List[ExtractedEntity]:
    t = text or ""
    t_low = t.lower()
    entities: List[ExtractedEntity] = []

    # Ticketers from universe
    tickers = cfg.effective_universe()
    patterns = _compile_ticker_patterns(tickers)

    seen: set[Tuple[str, str, Optional[str]]] = set()

    for ticker, pat in patterns.items():
        if pat.search(t):
            key = (ticker, "ticker", ticker)
            if key in seen:
                continue
            seen.add(key)
            entities.append(
                ExtractedEntity(
                    name=ticker,
                    entity_type="ticker",
                    ticker=ticker,
                    confidence=0.90,
                    reason_tags={"matched": "universe_ticker"},
                )
            )

    # Macro topics
    for name, kws in _MACRO_KEYWORDS.items():
        if any(kw in t_low for kw in kws):
            key = (name, "macro", None)
            if key in seen:
                continue
            seen.add(key)
            entities.append(
                ExtractedEntity(
                    name=name,
                    entity_type="macro",
                    ticker=None,
                    confidence=0.55,
                    reason_tags={"matched": "macro_keyword"},
                )
            )

    # Sectors
    for name, kws in _SECTOR_KEYWORDS.items():
        if any(kw in t_low for kw in kws):
            key = (name, "sector", None)
            if key in seen:
                continue
            seen.add(key)
            entities.append(
                ExtractedEntity(
                    name=name,
                    entity_type="sector",
                    ticker=None,
                    confidence=0.50,
                    reason_tags={"matched": "sector_keyword"},
                )
            )

    return entities


# ---------------------------
# Day window helper
# ---------------------------

def _local_day_bounds_utc(asof: date, tz_name: str) -> Tuple[datetime, datetime]:
    """
    Convert a local day in cfg.schedule.timezone into [start_utc, end_utc).
    """
    try:
        from zoneinfo import ZoneInfo  # py3.9+
        tz = ZoneInfo(tz_name)
    except Exception:
        # fallback: assume UTC day
        start = datetime.combine(asof, time.min, tzinfo=timezone.utc)
        return start, start + timedelta(days=1)

    start_local = datetime.combine(asof, time.min, tzinfo=tz)
    end_local = start_local + timedelta(days=1)
    return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)


# ---------------------------
# DB upserts
# ---------------------------

def _get_or_create_entity(session: Session, e: ExtractedEntity) -> Entity:
    if e.ticker:
        ent = session.execute(
            sa.select(Entity).where(Entity.ticker == e.ticker).limit(1)
        ).scalar_one_or_none()
        if ent:
            return ent

    ent = session.execute(
        sa.select(Entity).where(Entity.name == e.name, Entity.entity_type == e.entity_type).limit(1)
    ).scalar_one_or_none()
    if ent:
        return ent

    ent = Entity(name=e.name, ticker=e.ticker, entity_type=e.entity_type)
    session.add(ent)
    session.flush()
    return ent


# ---------------------------
# Main pipeline
# ---------------------------

def run_daily_nlp(
    cfg: AppConfig,
    session_factory: sessionmaker[Session],
    asof_date: date,
) -> NLPResult:
    """
    Reads NewsItem in the asof_date local window, extracts entities, computes sentiment,
    writes mentions + daily signals.
    """
    cfg.ensure_dirs()
    sentiment = _make_sentiment(cfg)

    start_utc, end_utc = _local_day_bounds_utc(asof_date, cfg.schedule.timezone)

    with session_factory() as session:
        # Pull news for this local-day window. (We base on fetched_at for reproducibility.)
        q = (
            sa.select(NewsItem)
            .where(NewsItem.fetched_at >= start_utc, NewsItem.fetched_at < end_utc)
            .order_by(NewsItem.fetched_at.desc())
            .limit(int(cfg.news.max_items_per_run))
        )
        news_items: List[NewsItem] = list(session.execute(q).scalars().all())
        news_item_ids = [ni.id for ni in news_items]

        # Idempotency: delete existing mentions tied to these news items
        if news_item_ids:
            session.execute(
                sa.delete(NewsEntityMention).where(NewsEntityMention.news_item_id.in_(news_item_ids))
            )

        # Also delete signals for that day (we will recompute)
        session.execute(sa.delete(DailyEntitySignal).where(DailyEntitySignal.day == asof_date))

        mentions_inserted = 0
        entities_touched: set[int] = set()

        # Build mentions
        for ni in news_items:
            text = f"{ni.title or ''}\n{ni.summary or ''}".strip()
            ents = extract_entities(cfg, text)
            if not ents:
                continue

            s = sentiment.score(text)
            for e in ents:
                ent = _get_or_create_entity(session, e)
                entities_touched.add(ent.id)

                m = NewsEntityMention(
                    news_item_id=ni.id,
                    entity_id=ent.id,
                    confidence=float(e.confidence),
                    sentiment=float(s),
                    impact=float(abs(s)),  # mention-level impact (simple, explainable)
                    reason_tags=dict(e.reason_tags),
                )
                session.add(m)
                mentions_inserted += 1

        session.flush()

        # Aggregate into DailyEntitySignal
        signals_upserted = 0
        if entities_touched:
            # Pull mentions for day
            m_q = (
                sa.select(NewsEntityMention, NewsItem)
                .join(NewsItem, NewsItem.id == NewsEntityMention.news_item_id)
                .where(NewsItem.fetched_at >= start_utc, NewsItem.fetched_at < end_utc)
            )
            rows = session.execute(m_q).all()

            by_entity: Dict[int, List[Tuple[NewsEntityMention, NewsItem]]] = {}
            for m, ni in rows:
                by_entity.setdefault(m.entity_id, []).append((m, ni))

            max_count = max((len(v) for v in by_entity.values()), default=1)

            for entity_id, items in by_entity.items():
                count = len(items)
                sentiments = [float(m.sentiment or 0.0) for (m, _) in items]
                impacts = [float(m.impact or 0.0) for (m, _) in items]

                s_mean = sum(sentiments) / count if count else 0.0
                s_weighted = s_mean * math.sqrt(count) if count else 0.0

                impact_total = sum(impacts) if count else 0.0

                # frequency term normalized to [0,1]
                freq = count / float(max_count) if max_count else 0.0

                # signed impact_weighted: freq increases magnitude, sentiment sets direction
                sign = 0.0
                if s_mean > 0:
                    sign = 1.0
                elif s_mean < 0:
                    sign = -1.0

                mag = (
                    float(cfg.nlp.impact_weight_sentiment) * abs(s_weighted)
                    + float(cfg.nlp.impact_weight_frequency) * float(freq)
                )
                impact_weighted = sign * mag

                # top headlines (by absolute sentiment, tie-breaker newest fetched)
                items_sorted = sorted(
                    items,
                    key=lambda x: (abs(float(x[0].sentiment or 0.0)), x[1].fetched_at),
                    reverse=True,
                )
                top_ids = [ni.id for (_, ni) in items_sorted[: int(cfg.nlp.max_headlines_per_entity)]]

                # upsert (delete already done above)
                sig = DailyEntitySignal(
                    day=asof_date,
                    entity_id=entity_id,
                    mention_count=int(count),
                    sentiment_mean=float(s_mean),
                    sentiment_weighted=float(s_weighted),
                    impact_total=float(impact_total),
                    impact_weighted=float(impact_weighted),
                    top_news_item_ids=top_ids,
                )
                session.add(sig)
                signals_upserted += 1

        session.commit()

    return NLPResult(
        asof_date=asof_date,
        news_items_scanned=len(news_items),
        mentions_inserted=mentions_inserted,
        signals_upserted=signals_upserted,
        unique_entities_touched=len(entities_touched),
    )
