# src/krystalball2/nlp/sentiment.py
"""
Very lightweight explainable sentiment scoring.

This is not "smart", it's deterministic and cheap:
- counts positive/negative keywords in title+summary
- outputs score in [-1, +1] and an "impact" weight based on intensity

We can replace with VADER or a small transformer later behind a flag.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Tuple

_POS = {
    "beat", "beats", "surge", "surges", "rally", "rallies", "gain", "gains", "up", "upgrade",
    "record", "strong", "bullish", "growth", "profit", "profits", "wins", "win", "positive",
    "outperform", "raises", "raise", "raised",
}
_NEG = {
    "miss", "misses", "plunge", "plunges", "drop", "drops", "down", "downgrade",
    "weak", "bearish", "decline", "loss", "losses", "negative",
    "lawsuit", "investigation", "fraud", "crash", "cuts", "cut", "cutting",
}


@dataclass(frozen=True)
class SentimentResult:
    score: float   # [-1, +1]
    impact: float  # [0, 1+] rough strength
    pos_hits: int
    neg_hits: int


_WORD_RE = re.compile(r"[A-Za-z]{2,}")


def score_text(text: str) -> SentimentResult:
    t = (text or "").lower()
    words = _WORD_RE.findall(t)

    pos = sum(1 for w in words if w in _POS)
    neg = sum(1 for w in words if w in _NEG)

    total = pos + neg
    if total == 0:
        return SentimentResult(score=0.0, impact=0.0, pos_hits=0, neg_hits=0)

    raw = (pos - neg) / total
    # impact rises with hit count but saturates
    impact = min(1.0, total / 6.0)

    # clamp
    score = max(-1.0, min(1.0, raw))
    return SentimentResult(score=float(score), impact=float(impact), pos_hits=int(pos), neg_hits=int(neg))


def score_title_summary(title: str, summary: str | None) -> SentimentResult:
    text = f"{title}\n{summary or ''}"
    return score_text(text)
