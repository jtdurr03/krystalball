# src/krystalball2/config.py
"""
Central configuration for KrystalBall2.

- Uses pydantic-settings (env/.env driven)
- Keeps ALL knobs configurable (no hardcoded secrets)
- Designed to run on Windows now and Kubuntu 24/7 later
"""

from __future__ import annotations

import hashlib
import json
from enum import Enum
from pathlib import Path
from typing import List, Literal, Optional

from pydantic import BaseModel, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _repo_root_from_here() -> Path:
    # src/krystalball2/config.py -> repo root is two levels up from src/
    return Path(__file__).resolve().parents[2]


class PriceProviderName(str, Enum):
    YFINANCE = "yfinance"
    STOOQ = "stooq"


class NewsProviderName(str, Enum):
    RSS = "rss"
    API = "api"  # optional paid/free provider; implemented later


class MetalsProviderName(str, Enum):
    BASIC = "basic"


class StrategyName(str, Enum):
    BASELINE_TREND = "baseline_trend"
    NEWS_TILT = "news_tilt"


class RunType(str, Enum):
    DECISION = "decision"
    RECAP = "recap"
    BACKFILL = "backfill"


class PathsConfig(BaseModel):
    """
    All paths are relative to repo root by default to keep it portable.
    In production you can override via env vars.
    """

    base_dir: Path = Field(default_factory=_repo_root_from_here)
    data_dir: Path = Field(default_factory=lambda: _repo_root_from_here() / "data")
    cache_dir: Path = Field(default_factory=lambda: _repo_root_from_here() / "data" / "cache")
    exports_dir: Path = Field(default_factory=lambda: _repo_root_from_here() / "data" / "exports")
    logs_dir: Path = Field(default_factory=lambda: _repo_root_from_here() / "data" / "logs")

    db_path: Path = Field(default_factory=lambda: _repo_root_from_here() / "data" / "krystalball2.sqlite")

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.exports_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)


class UniverseConfig(BaseModel):
    """
    Tradable universe (typical Robinhood/Cash App tickers).
    Keep modest by default; you can expand freely.
    """

    tickers: List[str] = Field(
        default_factory=lambda: [
            "SPY",
            "QQQ",
            "IWM",
            "DIA",
            "TLT",
            "HYG",
            "GLD",
            "SLV",
            # mega-cap / liquid
            "AAPL",
            "MSFT",
            "AMZN",
            "GOOGL",
            "META",
            "NVDA",
            "TSLA",
            "BRK-B",
            # finance/energy/industrials
            "JPM",
            "XOM",
            "CVX",
            "BA",
            "CAT",
            # healthcare/consumer
            "JNJ",
            "UNH",
            "PG",
            "KO",
        ]
    )
    sector_etfs: List[str] = Field(
        default_factory=lambda: [
            "XLK",
            "XLF",
            "XLE",
            "XLI",
            "XLV",
            "XLY",
            "XLP",
            "XLB",
            "XLU",
            "XLRE",
        ]
    )

    enable_crypto: bool = False
    crypto_tickers: List[str] = Field(default_factory=lambda: ["BTC-USD", "ETH-USD"])

    enable_metals: bool = True
    metals: List[Literal["XAU", "XAG"]] = Field(default_factory=lambda: ["XAU", "XAG"])

    @field_validator("tickers", "sector_etfs", "crypto_tickers", mode="before")
    @classmethod
    def _normalize_symbols(cls, v):
        if v is None:
            return v
        out: List[str] = []
        for s in list(v):
            s2 = str(s).strip().upper()
            if s2:
                out.append(s2)
        seen = set()
        dedup: List[str] = []
        for s in out:
            if s not in seen:
                seen.add(s)
                dedup.append(s)
        return dedup

    def effective_universe(self) -> List[str]:
        u = list(self.tickers) + list(self.sector_etfs)
        if self.enable_crypto:
            u += list(self.crypto_tickers)
        if self.enable_metals:
            u += list(self.metals)
        seen = set()
        out: List[str] = []
        for s in u:
            if s not in seen:
                seen.add(s)
                out.append(s)
        return out

    def universe_hash(self) -> str:
        payload = {
            "tickers": self.tickers,
            "sector_etfs": self.sector_etfs,
            "enable_crypto": self.enable_crypto,
            "crypto_tickers": self.crypto_tickers,
            "enable_metals": self.enable_metals,
            "metals": self.metals,
        }
        raw = json.dumps(payload, sort_keys=True).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:16]


class RiskConfig(BaseModel):
    max_position_pct: float = 0.20
    max_positions: int = 8
    min_cash_reserve_pct: float = 0.10

    enable_stops: bool = False
    stop_loss_pct: float = 0.10
    take_profit_pct: float = 0.20

    allow_fractional: bool = True

    @field_validator("max_position_pct", "min_cash_reserve_pct")
    @classmethod
    def _pct_bounds(cls, v):
        v = float(v)
        if not (0.0 <= v <= 1.0):
            raise ValueError("percentage must be between 0 and 1")
        return v


class CostModelConfig(BaseModel):
    fixed_fee_per_trade: float = 0.0
    percent_fee: float = 0.001  # 0.10% each side
    slippage_bps: float = 0.0
    spread_bps: float = 0.0

    metals_spread_pct: float = 0.003  # 0.30%

    @field_validator("percent_fee", "metals_spread_pct")
    @classmethod
    def _nonneg_pct(cls, v):
        v = float(v)
        if v < 0:
            raise ValueError("must be >= 0")
        return v

    @field_validator("slippage_bps", "spread_bps")
    @classmethod
    def _nonneg_bps(cls, v):
        v = float(v)
        if v < 0:
            raise ValueError("bps must be >= 0")
        return v


class ScheduleConfig(BaseModel):
    timezone: str = "America/Chicago"
    decision_time_local: str = "08:30"
    recap_time_local: str = "16:15"
    weekdays_only: bool = True
    recap_reply_in_thread: bool = True


class NewsConfig(BaseModel):
    provider: NewsProviderName = NewsProviderName.RSS

    rss_feeds: List[str] = Field(
        default_factory=lambda: [
            "https://feeds.a.dj.com/rss/RSSMarketsMain.xml",
            "https://www.cnbc.com/id/100003114/device/rss/rss.html",
            "https://www.marketwatch.com/rss/topstories",
            "https://www.ft.com/?format=rss",
            "https://www.reutersagency.com/feed/?taxonomy=best-sectors&post_type=best",
        ]
    )

    api_base_url: Optional[str] = None
    api_key: Optional[str] = None
    api_timeout_sec: int = 20

    max_items_per_run: int = 200

    @field_validator("rss_feeds", mode="before")
    @classmethod
    def _normalize_urls(cls, v):
        if v is None:
            return []
        out: List[str] = []
        for u in list(v):
            u2 = str(u).strip()
            if u2:
                out.append(u2)
        seen = set()
        dedup: List[str] = []
        for u in out:
            if u not in seen:
                seen.add(u)
                dedup.append(u)
        return dedup


class PricesConfig(BaseModel):
    provider: PriceProviderName = PriceProviderName.YFINANCE
    history_days: int = 90
    quote_timeout_sec: int = 20


class MetalsConfig(BaseModel):
    provider: MetalsProviderName = MetalsProviderName.BASIC
    currency: str = "USD"
    timeout_sec: int = 20


class NLPConfig(BaseModel):
    use_spacy: bool = False
    spacy_model: str = "en_core_web_sm"

    sentiment_model: Literal["vader"] = "vader"

    impact_weight_sentiment: float = 0.6
    impact_weight_frequency: float = 0.4
    max_headlines_per_entity: int = 3


class StrategyConfig(BaseModel):
    # Whether execution is allowed to buy fractional shares.
    # True is convenient for ETFs in paper trading; set False to force whole shares.
    allow_fractional_shares: bool = True

    # How many calendar days of price history the strategy can use
    # (default chosen to keep the MVP stable)
    lookback_days: int = 30

    name: StrategyName = StrategyName.BASELINE_TREND

    momentum_lookback_days: int = 20
    volatility_lookback_days: int = 20
    max_volatility: float = 0.08
    rebalance_interval_days: int = 1

    news_weight: float = 0.5
    momentum_weight: float = 0.5
    min_score_to_buy: float = 0.25

    target_position_count: int = 6


class MLConfig(BaseModel):
    enable_ml: bool = False
    model_name: Optional[str] = None


class PostingConfig(BaseModel):
    enable_posting: bool = False
    dry_run: bool = True

    x_bearer_token: Optional[str] = None
    x_api_key: Optional[str] = None
    x_api_secret: Optional[str] = None
    x_access_token: Optional[str] = None
    x_access_token_secret: Optional[str] = None

    max_tweets_per_thread: int = 8
    max_chars_per_tweet: int = 280
    retry_max_attempts: int = 5
    retry_backoff_sec: float = 2.0

    compliance_footer: str = "Simulated paper portfolio. Not financial advice."
    include_educational_disclaimer_line: bool = True


class AppConfig(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="KRYSTALBALL2_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "krystalball2"
    initial_capital: float = 10000.0

    paths: PathsConfig = Field(default_factory=PathsConfig)
    universe: UniverseConfig = Field(default_factory=UniverseConfig)
    risk: RiskConfig = Field(default_factory=RiskConfig)
    costs: CostModelConfig = Field(default_factory=CostModelConfig)
    schedule: ScheduleConfig = Field(default_factory=ScheduleConfig)

    news: NewsConfig = Field(default_factory=NewsConfig)
    prices: PricesConfig = Field(default_factory=PricesConfig)
    metals: MetalsConfig = Field(default_factory=MetalsConfig)

    nlp: NLPConfig = Field(default_factory=NLPConfig)
    strategy: StrategyConfig = Field(default_factory=StrategyConfig)
    ml: MLConfig = Field(default_factory=MLConfig)
    posting: PostingConfig = Field(default_factory=PostingConfig)

    no_trade_on_missing_data: bool = True

    def ensure_dirs(self) -> None:
        self.paths.ensure_dirs()

    def config_hash(self) -> str:
        safe = self.model_dump()
        safe.get("news", {}).pop("api_key", None)
        posting = safe.get("posting", {})
        for k in [
            "x_bearer_token",
            "x_api_key",
            "x_api_secret",
            "x_access_token",
            "x_access_token_secret",
        ]:
            posting.pop(k, None)
        raw = json.dumps(safe, sort_keys=True, default=str).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:16]

    def required_disclaimer_footer(self) -> str:
        return self.posting.compliance_footer

    def effective_universe(self) -> List[str]:
        return self.universe.effective_universe()

    def universe_hash(self) -> str:
        return self.universe.universe_hash()


def load_config() -> AppConfig:
    cfg = AppConfig()
    cfg.ensure_dirs()
    return cfg
