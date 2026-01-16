from __future__ import annotations

import argparse
import csv
import io
import json
import os
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Iterable
from urllib.parse import parse_qs, urlparse


# ----------------------------
# Core goals (keep stable 24/7)
# ----------------------------
# - Read-only SQLite access (safe and fast)
# - Schema detection (tables/cols can vary slightly)
# - Never crash the server if DB is missing pieces
# - Gamified UI: scoreboard + leaderboards + highlights + blotter
# - Correct realized P/L (Option 2) from ALL transactions:
#     BUY: weighted avg_cost update + fees
#     SELL: realized_pnl = (sell_px - avg_cost) * qty_sold - fees
# - CSV export must match blotter table exactly


# ----------------------------
# Utilities
# ----------------------------

def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_now_iso() -> str:
    return _utc_now().isoformat(timespec="seconds")


def _json_bytes(payload: dict) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _open_db(db_path: str) -> sqlite3.Connection:
    """
    Open SQLite connection. We only do reads.
    check_same_thread=False allows ThreadingHTTPServer to query safely.
    """
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def _list_tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    return {r["name"] for r in rows}


def _table_cols(conn: sqlite3.Connection, table: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {r["name"] for r in rows}


def _pick_table(tables: set[str], candidates: list[str]) -> str | None:
    for t in candidates:
        if t in tables:
            return t
    return None


def _pick_col(cols: set[str], candidates: list[str]) -> str | None:
    for c in candidates:
        if c in cols:
            return c
    return None


def _safe_float(x) -> float | None:
    if x is None:
        return None
    try:
        return float(x)
    except Exception:
        return None


def _safe_int(x) -> int | None:
    if x is None:
        return None
    try:
        return int(x)
    except Exception:
        return None


def _short(s: Any, n: int = 160) -> str:
    if s is None:
        return ""
    t = str(s)
    return t if len(t) <= n else (t[: n - 3] + "...")


def _parse_run_notes(notes: str | None) -> dict[str, str]:
    """
    Parse pipe-delimited "key=value" tokens out of runs.notes.
    Example:
      "... | news_inserted=0 | prices_changed=1400 | trade_syms=CAT,XOM | ..."
    """
    out: dict[str, str] = {}
    if not notes:
        return out

    parts = [p.strip() for p in str(notes).split("|")]
    for p in parts:
        if "=" not in p:
            continue
        k, v = p.split("=", 1)
        k = k.strip()
        v = v.strip()
        if not k:
            continue
        out[k] = v
    return out


def _parse_dt(x: Any) -> datetime | None:
    """
    Best-effort timestamp parsing.
    Handles:
      - ISO strings (with or without timezone)
      - 'Z' suffix
      - sqlite datetime strings
      - numeric epoch seconds
    """
    if x is None:
        return None

    # already datetime
    if isinstance(x, datetime):
        return x if x.tzinfo else x.replace(tzinfo=timezone.utc)

    # numeric epoch seconds
    if isinstance(x, (int, float)):
        try:
            return datetime.fromtimestamp(float(x), tz=timezone.utc)
        except Exception:
            return None

    s = str(x).strip()
    if not s:
        return None

    # normalize Z
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"

    # try python iso parse
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        pass

    # try common sqlite formats
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
            return dt
        except Exception:
            continue

    return None


def _dt_iso(dt: datetime | None) -> str:
    if not dt:
        return ""
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _clamp(n: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, n))


def _send_json(handler: BaseHTTPRequestHandler, payload: dict, status: int = 200, head_only: bool = False) -> None:
    data = _json_bytes(payload)
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    if not head_only:
        handler.wfile.write(data)


def _send_html(handler: BaseHTTPRequestHandler, body: str, status: int = 200, head_only: bool = False) -> None:
    data = body.encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    if not head_only:
        handler.wfile.write(data)


def _send_csv_attachment(handler: BaseHTTPRequestHandler, csv_text: str, filename: str, status: int = 200, head_only: bool = False) -> None:
    data = csv_text.encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "text/csv; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Disposition", f'attachment; filename="{filename}"')
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    if not head_only:
        handler.wfile.write(data)


def _rows_to_csv(rows: list[dict], headers: list[str]) -> str:
    """
    Convert list of dict rows -> CSV text with stable headers.
    """
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(headers)
    for r in rows:
        w.writerow([r.get(h, "") for h in headers])
    return buf.getvalue()


# ----------------------------
# Gamified HTML (no external libs)
# ----------------------------

HTML_PAGE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>KrystalBall2 — Arena</title>
  <style>
    :root{
      --bg:#0b0d12;
      --panel:#121521;
      --panel2:#0f1220;
      --text:#e9eefb;
      --muted:#9aa4bd;
      --border:rgba(255,255,255,0.09);

      --good:#40f3a1;
      --bad:#ff6b6b;
      --warn:#ffd166;

      --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", "Courier New", monospace;
      --sans: system-ui, -apple-system, Segoe UI, Roboto, Helvetica, Arial, "Apple Color Emoji","Segoe UI Emoji";
    }

    body{
      margin:0;
      color:var(--text);
      font-family:var(--sans);
      background:
        radial-gradient(900px 600px at 20% 0%, rgba(255,255,255,0.05), transparent 55%),
        radial-gradient(900px 600px at 90% 20%, rgba(0,160,255,0.08), transparent 55%),
        radial-gradient(900px 600px at 20% 100%, rgba(120,0,255,0.08), transparent 55%),
        var(--bg);
    }

    header{
      position:sticky;
      top:0;
      z-index:10;
      display:flex;
      align-items:center;
      justify-content:space-between;
      gap:14px;
      padding:14px 18px;
      border-bottom:1px solid var(--border);
      background:rgba(10,12,18,0.65);
      backdrop-filter: blur(10px);
    }

    .brand{
      display:flex;
      align-items:baseline;
      gap:12px;
      flex-wrap:wrap;
    }

    .brand .title{
      font-weight:900;
      letter-spacing:0.6px;
      font-size:18px;
      white-space:nowrap;
    }

    .brand .tag{
      font-family:var(--mono);
      font-size:12px;
      color:var(--muted);
    }

    .rightmeta{
      display:flex;
      align-items:center;
      gap:10px;
      flex-wrap:wrap;
      justify-content:flex-end;
      font-family:var(--mono);
      font-size:12px;
      color:var(--muted);
    }

    .pill{
      padding:7px 10px;
      border:1px solid var(--border);
      border-radius:999px;
      background:rgba(255,255,255,0.03);
      color:var(--text);
      white-space:nowrap;
    }

    .pill.ok{ color:var(--good); border-color:rgba(64,243,161,0.35); background:rgba(64,243,161,0.07); }
    .pill.bad{ color:var(--bad); border-color:rgba(255,107,107,0.35); background:rgba(255,107,107,0.08); }
    .pill.warn{ color:var(--warn); border-color:rgba(255,209,102,0.35); background:rgba(255,209,102,0.08); }

    a.btn{
      color:var(--text);
      text-decoration:none;
      border:1px solid var(--border);
      background:rgba(255,255,255,0.04);
      padding:8px 10px;
      border-radius:12px;
      font-family:var(--mono);
      font-size:12px;
    }
    a.btn:hover{
      background:rgba(255,255,255,0.07);
      border-color:rgba(255,255,255,0.20);
    }

    .wrap{
      max-width:1380px;
      margin:0 auto;
      padding:16px;
      display:grid;
      gap:14px;
    }

    .card{
      border:1px solid var(--border);
      border-radius:18px;
      background:linear-gradient(180deg, rgba(255,255,255,0.03), rgba(255,255,255,0.00));
      box-shadow:0 16px 40px rgba(0,0,0,0.50);
      padding:14px 14px;
    }

    .card h2{
      margin:0 0 12px 0;
      font-size:12px;
      letter-spacing:0.7px;
      color:var(--muted);
      font-weight:900;
      text-transform:uppercase;
    }

    .scoreboard{
      display:grid;
      grid-template-columns: repeat(6, 1fr);
      gap:10px;
    }

    .tile{
      padding:12px;
      border-radius:16px;
      border:1px solid rgba(255,255,255,0.08);
      background:rgba(0,0,0,0.18);
      min-height:84px;
      display:flex;
      flex-direction:column;
      justify-content:space-between;
    }

    .tile .k{
      font-size:12px;
      color:var(--muted);
      display:flex;
      gap:8px;
      align-items:center;
    }

    .tile .v{
      font-family:var(--mono);
      font-weight:900;
      font-size:18px;
      line-height:1.15;
      margin-top:8px;
      white-space:nowrap;
      overflow:hidden;
      text-overflow:ellipsis;
    }

    .tile .sub{
      margin-top:6px;
      font-family:var(--mono);
      font-size:11px;
      color:var(--muted);
      white-space:nowrap;
      overflow:hidden;
      text-overflow:ellipsis;
    }

    .good{ color:var(--good); }
    .bad{ color:var(--bad); }
    .warn{ color:var(--warn); }
    .muted{ color:var(--muted); }

    .grid2{
      display:grid;
      grid-template-columns: 1fr 1fr;
      gap:14px;
    }

    .toggleRow{
      display:flex;
      align-items:center;
      justify-content:space-between;
      gap:10px;
      flex-wrap:wrap;
      margin-bottom:10px;
    }

    .toggles{
      display:flex;
      gap:8px;
      flex-wrap:wrap;
    }

    button.tgl{
      background:rgba(255,255,255,0.03);
      color:var(--text);
      border:1px solid var(--border);
      border-radius:12px;
      padding:8px 10px;
      font-family:var(--mono);
      font-size:12px;
      cursor:pointer;
    }
    button.tgl.active{
      background:rgba(255,255,255,0.08);
      border-color:rgba(255,255,255,0.22);
    }

    table{
      width:100%;
      border-collapse:collapse;
      font-family:var(--mono);
      font-size:12px;
    }
    th, td{
      padding:9px 8px;
      border-bottom:1px solid rgba(255,255,255,0.07);
      text-align:left;
      vertical-align:top;
    }
    th{
      color:var(--muted);
      font-size:11px;
      letter-spacing:0.5px;
      text-transform:uppercase;
      font-weight:900;
      white-space:nowrap;
    }

    td.right, th.right { text-align:right; }

    .rowGood{ color:var(--good); }
    .rowBad{ color:var(--bad); }

    .hiGrid{
      display:grid;
      grid-template-columns: repeat(5, 1fr);
      gap:10px;
    }

    .hi{
      padding:12px;
      border-radius:16px;
      border:1px solid rgba(255,255,255,0.08);
      background:rgba(0,0,0,0.15);
      min-height:80px;
    }
    .hi .k{
      font-size:12px;
      color:var(--muted);
      display:flex;
      gap:8px;
      align-items:center;
    }
    .hi .v{
      margin-top:10px;
      font-family:var(--mono);
      font-weight:900;
      font-size:14px;
      line-height:1.2;
      white-space:nowrap;
      overflow:hidden;
      text-overflow:ellipsis;
    }
    .hi .sub{
      margin-top:6px;
      font-family:var(--mono);
      font-size:11px;
      color:var(--muted);
      white-space:nowrap;
      overflow:hidden;
      text-overflow:ellipsis;
    }

    .footerNote{
      margin-top:10px;
      font-family:var(--mono);
      font-size:11px;
      color:var(--muted);
    }

    @media (max-width: 1200px){
      .scoreboard{ grid-template-columns: repeat(3, 1fr); }
      .hiGrid{ grid-template-columns: repeat(2, 1fr); }
    }

    @media (max-width: 900px){
      .grid2{ grid-template-columns: 1fr; }
      .scoreboard{ grid-template-columns: repeat(2, 1fr); }
    }

    @media (max-width: 520px){
      header{ align-items:flex-start; flex-direction:column; }
      .rightmeta{ justify-content:flex-start; }
    }
  </style>
</head>
<body>
  <header>
    <div class="brand">
      <div class="title">KrystalBall2 — Arena</div>
      <div class="tag">athens • paper trading • scoreboard mode</div>
    </div>

    <div class="rightmeta">
      <a class="btn" href="/download/master_log.csv">Download master_log.csv</a>
      <span id="statusPill" class="pill warn">STATUS: LOADING…</span>
      <span id="statusReason" class="pill">reason: —</span>
      <span class="pill" id="lastUpdated">updated: —</span>
      <span class="pill muted">auto: 5m</span>
    </div>
  </header>

  <div class="wrap">
    <div class="card">
      <h2>Scoreboard</h2>
      <div class="scoreboard">
        <div class="tile">
          <div class="k">💰 Equity</div>
          <div class="v" id="sbEquity">$—</div>
          <div class="sub" id="sbEquitySub">portfolio value</div>
        </div>

        <div class="tile">
          <div class="k">📈 Today P/L</div>
          <div class="v" id="sbTodayPnL">$—</div>
          <div class="sub" id="sbTodayPct">—%</div>
        </div>

        <div class="tile">
          <div class="k">✅ Realized P/L (Today)</div>
          <div class="v" id="sbRealizedToday">$—</div>
          <div class="sub">sold wins/losses today</div>
        </div>

        <div class="tile">
          <div class="k">⚡ Unrealized P/L (Now)</div>
          <div class="v" id="sbUnrealNow">$—</div>
          <div class="sub">open positions right now</div>
        </div>

        <div class="tile">
          <div class="k">🎯 Win Rate</div>
          <div class="v" id="sbWinRate">—%</div>
          <div class="sub" id="sbWinRateSub">profitable sells / sells</div>
        </div>

        <div class="tile">
          <div class="k">🧠 Last Run</div>
          <div class="v" id="sbLastRun">—</div>
          <div class="sub" id="sbLastRunSub">run status + last event</div>
        </div>
      </div>
      <div class="footerNote">This is a “highlights reel” view. The blotter below is the truth.</div>
    </div>

    <div class="card">
      <div class="toggleRow">
        <h2 style="margin:0;">Biggest Winners / Losers</h2>
        <div class="toggles">
          <button class="tgl" data-window="1d">1D</button>
          <button class="tgl active" data-window="7d">7D</button>
          <button class="tgl" data-window="30d">30D</button>
          <button class="tgl" data-window="all">ALL</button>
        </div>
      </div>

      <div class="grid2">
        <div class="card" style="margin:0; padding:12px;">
          <h2>🏆 Winners</h2>
          <table>
            <thead>
              <tr>
                <th>Symbol</th>
                <th class="right">P/L</th>
                <th class="right">P/L %</th>
                <th class="right">Trades</th>
                <th class="right">Last</th>
              </tr>
            </thead>
            <tbody id="winBody">
              <tr><td colspan="5" class="muted">Loading…</td></tr>
            </tbody>
          </table>
        </div>

        <div class="card" style="margin:0; padding:12px;">
          <h2>💀 Losers</h2>
          <table>
            <thead>
              <tr>
                <th>Symbol</th>
                <th class="right">P/L</th>
                <th class="right">P/L %</th>
                <th class="right">Trades</th>
                <th class="right">Last</th>
              </tr>
            </thead>
            <tbody id="loseBody">
              <tr><td colspan="5" class="muted">Loading…</td></tr>
            </tbody>
          </table>
        </div>
      </div>
      <div class="footerNote muted">Leaderboard shows realized P/L in window + unrealized P/L now (when positions/marks are available).</div>
    </div>

    <div class="card">
      <h2>Highlight Reel</h2>
      <div class="hiGrid">
        <div class="hi">
          <div class="k">🏆 MVP Trade</div>
          <div class="v" id="hiMvp">—</div>
          <div class="sub" id="hiMvpSub">—</div>
        </div>

        <div class="hi">
          <div class="k">💀 Worst Trade</div>
          <div class="v" id="hiWorst">—</div>
          <div class="sub" id="hiWorstSub">—</div>
        </div>

        <div class="hi">
          <div class="k">🔁 Most Traded</div>
          <div class="v" id="hiMostTraded">—</div>
          <div class="sub" id="hiMostTradedSub">—</div>
        </div>

        <div class="hi">
          <div class="k">🎯 Win Rate (Window)</div>
          <div class="v" id="hiWinRate">—%</div>
          <div class="sub" id="hiWinRateSub">—</div>
        </div>

        <div class="hi">
          <div class="k">🔥 Streak</div>
          <div class="v" id="hiStreak">—</div>
          <div class="sub" id="hiStreakSub">consecutive positive days</div>
        </div>
      </div>
    </div>

    <div class="card">
      <h2>Blotter / Master Log (truth table)</h2>
      <table>
        <thead>
          <tr>
            <th>Time</th>
            <th>Symbol</th>
            <th>Side</th>
            <th class="right">Qty</th>
            <th class="right">Fill</th>
            <th class="right">Notional</th>
            <th class="right">Fees</th>
            <th class="right">Realized P/L</th>
            <th class="right">Pos After</th>
            <th class="right">Avg Cost After</th>
          </tr>
        </thead>
        <tbody id="blotterBody">
          <tr><td colspan="10" class="muted">Loading…</td></tr>
        </tbody>
      </table>
      <div class="footerNote">Export button downloads this exact table as CSV.</div>
    </div>
  </div>

<script>
  const fmtUSD = (x) => {
    if (x === null || x === undefined || Number.isNaN(x)) return "—";
    return new Intl.NumberFormat("en-US", { style:"currency", currency:"USD", maximumFractionDigits:2 }).format(x);
  };

  const fmtPct = (x) => {
    if (x === null || x === undefined || Number.isNaN(x)) return "—";
    const p = (x * 100);
    const sign = p >= 0 ? "+" : "";
    return sign + p.toFixed(2) + "%";
  };

  const clsPnL = (x) => {
    if (x === null || x === undefined || Number.isNaN(x)) return "warn";
    return (x >= 0) ? "good" : "bad";
  };

  async function jget(url) {
    const r = await fetch(url, { cache:"no-store" });
    return await r.json();
  }

  function setStatus(status, reason) {
    const pill = document.getElementById("statusPill");
    const rsn = document.getElementById("statusReason");

    const s = (status || "UNKNOWN").toUpperCase();
    pill.textContent = "STATUS: " + s;

    pill.classList.remove("ok","warn","bad");
    if (s === "OK") pill.classList.add("ok");
    else if (s === "WARNING") pill.classList.add("warn");
    else pill.classList.add("bad");

    rsn.textContent = "reason: " + (reason || "—");
  }

  function renderScoreboard(sum) {
    document.getElementById("sbEquity").textContent = fmtUSD(sum.equity);
    document.getElementById("sbTodayPnL").textContent = fmtUSD(sum.today_pnl_usd);
    document.getElementById("sbTodayPnL").className = "v " + clsPnL(sum.today_pnl_usd);
    document.getElementById("sbTodayPct").textContent = fmtPct(sum.today_pnl_pct);

    document.getElementById("sbRealizedToday").textContent = fmtUSD(sum.realized_pnl_today);
    document.getElementById("sbRealizedToday").className = "v " + clsPnL(sum.realized_pnl_today);

    document.getElementById("sbUnrealNow").textContent = fmtUSD(sum.unrealized_pnl_now);
    document.getElementById("sbUnrealNow").className = "v " + clsPnL(sum.unrealized_pnl_now);

    document.getElementById("sbWinRate").textContent = (sum.win_rate_all === null || sum.win_rate_all === undefined)
      ? "—"
      : (sum.win_rate_all * 100).toFixed(1) + "%";

    document.getElementById("sbWinRateSub").textContent =
      sum.win_rate_all_detail ? sum.win_rate_all_detail : "profitable sells / sells";

    document.getElementById("sbLastRun").textContent = sum.last_run_compact || "—";
    document.getElementById("sbLastRunSub").textContent = sum.last_run_detail || "—";
  }

  function renderLeaderboard(tblId, rows) {
    const body = document.getElementById(tblId);
    if (!rows || rows.length === 0) {
      body.innerHTML = `<tr><td colspan="5" class="muted">No data</td></tr>`;
      return;
    }
    body.innerHTML = rows.map(r => {
      const pnlCls = (r.pnl_usd >= 0) ? "rowGood" : "rowBad";
      const last = r.last_action ? r.last_action.replace("T"," ").replace("+00:00","Z") : "—";
      const pct = (r.pnl_pct === null || r.pnl_pct === undefined) ? "—" : fmtPct(r.pnl_pct);
      return `
        <tr>
          <td><b>${r.symbol || ""}</b></td>
          <td class="right ${pnlCls}"><b>${fmtUSD(r.pnl_usd)}</b></td>
          <td class="right">${pct}</td>
          <td class="right">${(r.trades_count ?? 0)}</td>
          <td class="right muted">${last}</td>
        </tr>
      `;
    }).join("");
  }

  function renderHighlights(h) {
    // MVP
    if (h.mvp_trade) {
      document.getElementById("hiMvp").textContent = `${h.mvp_trade.symbol} ${fmtUSD(h.mvp_trade.realized_pnl)}`;
      document.getElementById("hiMvpSub").textContent = `${h.mvp_trade.qty} @ ${h.mvp_trade.price} • ${h.mvp_trade.ts || ""}`;
    } else {
      document.getElementById("hiMvp").textContent = "—";
      document.getElementById("hiMvpSub").textContent = "no sells in window";
    }

    // Worst
    if (h.worst_trade) {
      document.getElementById("hiWorst").textContent = `${h.worst_trade.symbol} ${fmtUSD(h.worst_trade.realized_pnl)}`;
      document.getElementById("hiWorstSub").textContent = `${h.worst_trade.qty} @ ${h.worst_trade.price} • ${h.worst_trade.ts || ""}`;
    } else {
      document.getElementById("hiWorst").textContent = "—";
      document.getElementById("hiWorstSub").textContent = "no sells in window";
    }

    // Most traded
    document.getElementById("hiMostTraded").textContent = h.most_traded_symbol || "—";
    document.getElementById("hiMostTradedSub").textContent = h.most_traded_detail || "—";

    // Win rate window
    if (h.win_rate_window !== null && h.win_rate_window !== undefined) {
      document.getElementById("hiWinRate").textContent = (h.win_rate_window * 100).toFixed(1) + "%";
      document.getElementById("hiWinRateSub").textContent = h.win_rate_detail || "—";
    } else {
      document.getElementById("hiWinRate").textContent = "—%";
      document.getElementById("hiWinRateSub").textContent = "no sells in window";
    }

    // Streak
    document.getElementById("hiStreak").textContent = (h.positive_day_streak ?? 0) + " day(s)";
    document.getElementById("hiStreakSub").textContent = h.streak_detail || "consecutive positive days";
  }

  function renderBlotter(rows) {
    const body = document.getElementById("blotterBody");
    if (!rows || rows.length === 0) {
      body.innerHTML = `<tr><td colspan="10" class="muted">No trades yet</td></tr>`;
      return;
    }
    body.innerHTML = rows.map(r => {
      const side = (r.side || "").toUpperCase();
      const pnl = r.realized_pnl;
      const pnlCls = (pnl === null || pnl === undefined) ? "" : (pnl >= 0 ? "rowGood" : "rowBad");
      const t = (r.time || "").replace("T"," ").replace("+00:00","Z");
      return `
        <tr>
          <td class="muted">${t}</td>
          <td><b>${r.symbol || ""}</b></td>
          <td>${side}</td>
          <td class="right">${(r.qty !== null && r.qty !== undefined) ? Number(r.qty).toFixed(4) : "—"}</td>
          <td class="right">${(r.fill_price !== null && r.fill_price !== undefined) ? Number(r.fill_price).toFixed(4) : "—"}</td>
          <td class="right">${(r.notional !== null && r.notional !== undefined) ? fmtUSD(r.notional) : "—"}</td>
          <td class="right">${(r.fees !== null && r.fees !== undefined) ? fmtUSD(r.fees) : "—"}</td>
          <td class="right ${pnlCls}"><b>${(pnl !== null && pnl !== undefined) ? fmtUSD(pnl) : "—"}</b></td>
          <td class="right">${(r.pos_qty_after !== null && r.pos_qty_after !== undefined) ? Number(r.pos_qty_after).toFixed(4) : "—"}</td>
          <td class="right">${(r.avg_cost_after !== null && r.avg_cost_after !== undefined) ? Number(r.avg_cost_after).toFixed(4) : "—"}</td>
        </tr>
      `;
    }).join("");
  }

  let currentWindow = "7d";

  async function loadAll() {
    try {
      const sum = await jget("/api/summary");
      setStatus(sum.status || "UNKNOWN", sum.status_reason || "—");
      document.getElementById("lastUpdated").textContent = "updated: " + new Date().toLocaleString();
      renderScoreboard(sum);

      const lb = await jget("/api/leaderboard?window=" + currentWindow);
      renderLeaderboard("winBody", lb.winners || []);
      renderLeaderboard("loseBody", lb.losers || []);
      renderHighlights(lb.highlights || {});

      const bl = await jget("/api/blotter?limit=200");
      renderBlotter(bl.rows || []);

    } catch (e) {
      console.error(e);
      setStatus("ERROR", "dashboard fetch failed");
    }
  }

  document.querySelectorAll("button.tgl").forEach(b => {
    b.addEventListener("click", async () => {
      currentWindow = b.dataset.window;
      document.querySelectorAll("button.tgl").forEach(x => x.classList.remove("active"));
      b.classList.add("active");
      await loadAll();
    });
  });

  loadAll();
  setInterval(loadAll, 300000); // 5 minutes
</script>
</body>
</html>
"""


# ----------------------------
# Data model for blotter rows
# ----------------------------

@dataclass
class TxRow:
    ts: datetime | None
    symbol: str
    side: str
    qty: float
    price: float
    fees: float
    cash_delta: float | None
    raw: dict[str, Any]


def _normalize_side(side: Any, qty: Any, cash_delta: Any) -> str:
    """
    Normalize side to BUY/SELL.
    If missing, infer from cash_delta:
      cash_delta < 0 => BUY
      cash_delta > 0 => SELL
    """
    s = (str(side).strip().lower() if side is not None else "")
    if s in ("buy", "b"):
        return "BUY"
    if s in ("sell", "s"):
        return "SELL"

    # infer from cash delta if present
    cd = _safe_float(cash_delta)
    if cd is not None:
        return "BUY" if cd < 0 else "SELL"

    # default
    return "BUY"


def _derive_fees(side: str, qty: float, price: float, fee_col_val: Any, total_cost_val: Any, cash_delta_val: Any) -> float:
    """
    Best-effort fee extraction.
    Priority:
      1) explicit fee/commission column
      2) derive from cash_delta if present
      3) derive from total_cost if it looks like (notional+fees)
      4) fallback 0
    """
    fv = _safe_float(fee_col_val)
    if fv is not None:
        return max(0.0, float(fv))

    notional = abs(qty * price)
    cd = _safe_float(cash_delta_val)

    # If cash delta is available, it usually tells the truth:
    # BUY: cash_delta = -(notional + fees)
    # SELL: cash_delta = +(notional - fees)
    if cd is not None:
        if side == "BUY":
            fee = (-cd) - notional
            return max(0.0, float(fee))
        else:
            fee = notional - cd
            return max(0.0, float(fee))

    # Sometimes total_cost is actually "fees_total" or "notional+fees"
    tc = _safe_float(total_cost_val)
    if tc is not None:
        # If it's small relative to notional, treat as fee-only
        if notional > 0 and abs(tc) < notional * 0.10:
            return max(0.0, float(abs(tc)))

        # else assume it might include notional+fees (buy) or notional-fee (sell)
        if side == "BUY":
            fee = abs(tc) - notional
            return max(0.0, float(fee))
        else:
            # can't reliably derive without cash delta; safest treat as 0 fee
            return 0.0

    return 0.0


# ----------------------------
# Dashboard Handler
# ----------------------------

class DashboardHandler(BaseHTTPRequestHandler):
    DB_PATH: str = ""

    # Cache expensive cost-basis rebuilds (they require scanning ALL transactions)
    _CACHE_LOCK = threading.Lock()
    _CACHE_BLOTTER_TS = 0.0
    _CACHE_BLOTTER_FULL: list[dict] = []
    _CACHE_META: dict[str, Any] = {}

    def log_message(self, fmt: str, *args) -> None:
        # silence default HTTP logging for long-running service
        return

    # ----------------------------
    # HTTP methods
    # ----------------------------

    def do_HEAD(self) -> None:
        self._dispatch(head_only=True)

    def do_GET(self) -> None:
        self._dispatch(head_only=False)

    def _dispatch(self, head_only: bool) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        try:
            # root UI
            if path == "/":
                return _send_html(self, HTML_PAGE, head_only=head_only)

            # simple health
            if path == "/api/health":
                return _send_json(self, {"ok": True, "ts_utc": _utc_now_iso()}, head_only=head_only)

            # required APIs
            if path == "/api/summary":
                return _send_json(self, self._build_summary(), head_only=head_only)

            if path == "/api/leaderboard":
                window = (qs.get("window", ["7d"])[0] or "7d").lower().strip()
                if window not in ("1d", "7d", "30d", "all"):
                    window = "7d"
                return _send_json(self, self._build_leaderboard(window=window), head_only=head_only)

            if path == "/api/blotter":
                limit = 200
                try:
                    limit = int(qs.get("limit", ["200"])[0])
                except Exception:
                    limit = 200
                limit = _clamp(limit, 1, 2000)
                return _send_json(self, self._build_blotter(limit=limit), head_only=head_only)

            if path == "/download/master_log.csv":
                # Must match blotter exactly (same headers + ordering + limit)
                csv_text, filename = self._build_blotter_csv(limit=200)
                return _send_csv_attachment(self, csv_text, filename, head_only=head_only)

            # Backwards-compatible aliases from older versions (won't hurt)
            if path == "/export/master_log.csv":
                csv_text, filename = self._build_blotter_csv(limit=200)
                return _send_csv_attachment(self, csv_text, filename, head_only=head_only)

            # unknown
            return _send_json(self, {"error": "not_found", "path": path}, status=404, head_only=head_only)

        except Exception as e:
            return _send_json(self, {"error": "server_error", "detail": str(e), "path": path}, status=500, head_only=head_only)

    # ----------------------------
    # Core builders
    # ----------------------------

    def _build_summary(self) -> dict:
        """
        Scoreboard stats + status + last run info.
        """
        payload: dict[str, Any] = {
            "updated_utc": _utc_now_iso(),
            "db_path": self.DB_PATH,

            # Scoreboard fields
            "equity": None,
            "today_pnl_usd": None,
            "today_pnl_pct": None,
            "realized_pnl_today": None,
            "unrealized_pnl_now": None,
            "win_rate_all": None,
            "win_rate_all_detail": None,

            # status fields
            "status": "WARNING",
            "status_reason": "loading",
            "last_run_compact": None,
            "last_run_detail": None,
        }

        db_path = self.DB_PATH
        try:
            conn = _open_db(db_path)
            tables = _list_tables(conn)

            # --- Equity / daily return ---
            equity, today_pnl_usd, today_pnl_pct = self._compute_equity_today(conn, tables)
            payload["equity"] = equity
            payload["today_pnl_usd"] = today_pnl_usd
            payload["today_pnl_pct"] = today_pnl_pct

            # --- Unrealized now (positions snapshot) ---
            payload["unrealized_pnl_now"] = self._compute_unrealized_now(conn, tables)

            # --- Rebuild blotter once (cached) ---
            full_blotter = self._get_blotter_full(conn, tables)

            # --- Realized P/L today (UTC day) ---
            payload["realized_pnl_today"] = self._compute_realized_today(full_blotter)

            # --- Win rate all-time (based on sells) ---
            wr, detail = self._compute_win_rate(full_blotter, window="all")
            payload["win_rate_all"] = wr
            payload["win_rate_all_detail"] = detail

            # --- Status from runs table ---
            status, reason, compact, detail = self._compute_status(conn, tables)
            payload["status"] = status
            payload["status_reason"] = reason
            payload["last_run_compact"] = compact
            payload["last_run_detail"] = detail

            conn.close()
            return payload

        except Exception as e:
            payload["status"] = "ERROR"
            payload["status_reason"] = f"summary_error: {str(e)}"
            return payload

    def _build_leaderboard(self, window: str) -> dict:
        """
        Winners/losers + highlights.
        window: 1d|7d|30d|all
        """
        out: dict[str, Any] = {
            "updated_utc": _utc_now_iso(),
            "window": window,
            "winners": [],
            "losers": [],
            "highlights": {
                "mvp_trade": None,
                "worst_trade": None,
                "most_traded_symbol": None,
                "most_traded_detail": None,
                "win_rate_window": None,
                "win_rate_detail": None,
                "positive_day_streak": 0,
                "streak_detail": None,
            },
        }

        try:
            conn = _open_db(self.DB_PATH)
            tables = _list_tables(conn)

            # full blotter (cached)
            full_blotter = self._get_blotter_full(conn, tables)

            # positions map (for unrealized now)
            pos_map = self._read_positions_map(conn, tables)

            # filter by window
            since_dt = self._window_since_dt(window)
            rows_win = [r for r in full_blotter if self._row_in_window(r, since_dt)]

            # per-symbol aggregates
            per: dict[str, dict[str, Any]] = {}

            # track highlights
            mvp = None
            worst = None

            for r in rows_win:
                sym = r.get("symbol") or ""
                if not sym:
                    continue
                p = per.setdefault(sym, {
                    "symbol": sym,
                    "realized_pnl": 0.0,
                    "realized_basis": 0.0,
                    "trades_count": 0,
                    "last_action": None,
                    "last_action_dt": None,
                })

                p["trades_count"] += 1

                ts = _parse_dt(r.get("time"))
                if ts and (p["last_action_dt"] is None or ts > p["last_action_dt"]):
                    p["last_action_dt"] = ts
                    p["last_action"] = _dt_iso(ts)

                # realized P/L only exists on sells (we store None for buys)
                rp = _safe_float(r.get("realized_pnl"))
                if rp is not None:
                    p["realized_pnl"] += rp

                    basis = _safe_float(r.get("_basis_sold"))  # internal helper we keep in cache
                    if basis is not None:
                        p["realized_basis"] += abs(basis)

                    # MVP / Worst = best single realized trade
                    trade_obj = {
                        "ts": r.get("time"),
                        "symbol": sym,
                        "qty": r.get("qty"),
                        "price": r.get("fill_price"),
                        "fees": r.get("fees"),
                        "realized_pnl": rp,
                    }
                    if mvp is None or rp > mvp["realized_pnl"]:
                        mvp = trade_obj
                    if worst is None or rp < worst["realized_pnl"]:
                        worst = trade_obj

            # enrich with unrealized now (if available)
            # combined P/L = realized(window) + unrealized(now)
            items = []
            for sym, p in per.items():
                unreal = None
                unreal_basis = 0.0

                pos = pos_map.get(sym)
                if pos:
                    qty = _safe_float(pos.get("qty")) or 0.0
                    avg = _safe_float(pos.get("avg_cost"))
                    mark = _safe_float(pos.get("mark"))
                    if avg is not None and mark is not None:
                        unreal = (mark - avg) * qty
                        unreal_basis = abs(avg * qty)

                total_pnl = float(p["realized_pnl"]) + (float(unreal) if unreal is not None else 0.0)

                denom = float(p["realized_basis"]) + float(unreal_basis)
                pnl_pct = (total_pnl / denom) if denom > 0 else None

                items.append({
                    "symbol": sym,
                    "pnl_usd": total_pnl,
                    "pnl_pct": pnl_pct,
                    "trades_count": p["trades_count"],
                    "last_action": p["last_action"],
                    "realized_pnl": p["realized_pnl"],
                    "unrealized_pnl": unreal,
                })

            # sort winners & losers
            items_sorted = sorted(items, key=lambda x: (x["pnl_usd"], x["trades_count"]), reverse=True)
            winners = items_sorted[:10]

            losers = sorted(items, key=lambda x: (x["pnl_usd"], -x["trades_count"]))[:10]

            out["winners"] = winners
            out["losers"] = losers

            # highlights: most traded
            if items:
                most = max(items, key=lambda x: x["trades_count"])
                out["highlights"]["most_traded_symbol"] = most["symbol"]
                out["highlights"]["most_traded_detail"] = f"{most['trades_count']} trades in {window.upper()}"

            out["highlights"]["mvp_trade"] = mvp
            out["highlights"]["worst_trade"] = worst

            # win rate window
            wr, detail = self._compute_win_rate(full_blotter, window=window)
            out["highlights"]["win_rate_window"] = wr
            out["highlights"]["win_rate_detail"] = detail

            # streak (optional): consecutive positive equity days
            streak, streak_detail = self._compute_positive_day_streak(conn, tables)
            out["highlights"]["positive_day_streak"] = streak
            out["highlights"]["streak_detail"] = streak_detail

            conn.close()
            return out

        except Exception as e:
            out["error"] = str(e)
            return out

    def _build_blotter(self, limit: int) -> dict:
        """
        Returns master truth table, newest first.
        """
        out: dict[str, Any] = {
            "updated_utc": _utc_now_iso(),
            "headers": self._blotter_headers(),
            "rows": [],
        }

        try:
            conn = _open_db(self.DB_PATH)
            tables = _list_tables(conn)

            full = self._get_blotter_full(conn, tables)
            conn.close()

            # newest first
            rows = list(reversed(full))
            out["rows"] = rows[:limit]
            return out

        except Exception as e:
            out["error"] = str(e)
            return out

    def _build_blotter_csv(self, limit: int) -> tuple[str, str]:
        """
        CSV export must match blotter exactly.
        """
        filename = f"master_log_{_utc_now().strftime('%Y%m%d_%H%M%SZ')}.csv"
        try:
            data = self._build_blotter(limit=limit)
            rows = data.get("rows") or []
            headers = self._blotter_headers()
            return _rows_to_csv(rows, headers), filename
        except Exception as e:
            headers = self._blotter_headers()
            err = [{"time": "", "symbol": "", "side": "", "qty": "", "fill_price": "", "notional": "", "fees": "",
                    "realized_pnl": "", "pos_qty_after": "", "avg_cost_after": "", "error": str(e)}]
            return _rows_to_csv(err, headers), filename

    # ----------------------------
    # Blotter core (Option 2 P/L)
    # ----------------------------

    def _blotter_headers(self) -> list[str]:
        # Must match UI table exactly
        return [
            "time",
            "symbol",
            "side",
            "qty",
            "fill_price",
            "notional",
            "fees",
            "realized_pnl",
            "pos_qty_after",
            "avg_cost_after",
        ]

    def _get_blotter_full(self, conn: sqlite3.Connection, tables: set[str]) -> list[dict]:
        """
        Cached full blotter rebuild.
        This scans ALL transactions and rebuilds cost basis per symbol.
        """
        now = time.time()
        with self._CACHE_LOCK:
            # keep cache short-lived so DB changes are reflected
            if (now - self._CACHE_BLOTTER_TS) < 10.0 and self._CACHE_BLOTTER_FULL:
                return self._CACHE_BLOTTER_FULL

        # rebuild outside lock
        full, meta = self._rebuild_blotter(conn, tables)

        with self._CACHE_LOCK:
            self._CACHE_BLOTTER_TS = time.time()
            self._CACHE_BLOTTER_FULL = full
            self._CACHE_META = meta

        return full

    def _rebuild_blotter(self, conn: sqlite3.Connection, tables: set[str]) -> tuple[list[dict], dict[str, Any]]:
        """
        Build blotter rows oldest->newest with:
          - position qty AFTER trade
          - avg cost AFTER trade
          - realized pnl for sells
        """
        tx_tbl = _pick_table(tables, ["transactions", "fills", "executions", "trades", "orders"])
        if not tx_tbl:
            return [], {"tx_table": None}

        cols = _table_cols(conn, tx_tbl)

        ts_col = _pick_col(cols, ["ts", "created_at", "executed_at", "filled_at", "time", "timestamp"])
        sym_col = _pick_col(cols, ["symbol", "ticker", "asset", "security"])
        side_col = _pick_col(cols, ["side", "action"])
        qty_col = _pick_col(cols, ["quantity", "qty", "shares", "size"])
        px_col = _pick_col(cols, ["fill_price", "price", "ref_price", "avg_fill_price"])
        fee_col = _pick_col(cols, ["fees", "fee", "commission", "fees_total", "total_fees"])
        total_cost_col = _pick_col(cols, ["total_cost", "cost", "gross_cost"])
        cash_col = _pick_col(cols, ["net_cash_delta", "cash_delta", "cash_change", "net_cash"])

        # Must have at least symbol + qty + price
        if not sym_col or not qty_col or not px_col:
            return [], {"tx_table": tx_tbl, "missing_cols": True}

        order_col = ts_col or "ROWID"

        sel = []
        if ts_col:
            sel.append(f"{ts_col} AS ts")
        else:
            sel.append("NULL AS ts")
        sel += [
            f"{sym_col} AS symbol",
            (f"{side_col} AS side" if side_col else "NULL AS side"),
            f"{qty_col} AS qty",
            f"{px_col} AS price",
            (f"{fee_col} AS fee_col" if fee_col else "NULL AS fee_col"),
            (f"{total_cost_col} AS total_cost" if total_cost_col else "NULL AS total_cost"),
            (f"{cash_col} AS cash_delta" if cash_col else "NULL AS cash_delta"),
        ]

        rows = conn.execute(
            f"SELECT {', '.join(sel)} FROM {tx_tbl} ORDER BY {order_col} ASC"
        ).fetchall()

        # Option 2 cost basis rebuild
        state: dict[str, dict[str, float]] = {}  # sym -> {"qty": float, "avg": float}

        out: list[dict] = []

        for r in rows:
            sym = str(r["symbol"] or "").strip()
            if not sym:
                continue

            qty_raw = _safe_float(r["qty"])
            px = _safe_float(r["price"])

            if qty_raw is None or px is None:
                continue

            ts = _parse_dt(r["ts"])
            side = _normalize_side(r["side"], qty_raw, r["cash_delta"])

            qty = float(abs(qty_raw))
            price = float(px)

            fees = _derive_fees(
                side=side,
                qty=qty,
                price=price,
                fee_col_val=r["fee_col"],
                total_cost_val=r["total_cost"],
                cash_delta_val=r["cash_delta"],
            )

            st = state.get(sym, {"qty": 0.0, "avg": 0.0})
            prev_qty = float(st["qty"])
            prev_avg = float(st["avg"])

            notional = qty * price

            realized_pnl: float | None = None
            basis_sold: float | None = None

            if side == "BUY":
                new_qty = prev_qty + qty
                # fees increase cost basis on BUY
                if new_qty != 0:
                    new_avg = (prev_avg * prev_qty + notional + fees) / new_qty
                else:
                    new_avg = 0.0

                st["qty"] = new_qty
                st["avg"] = new_avg
                state[sym] = st

            else:  # SELL
                # Broker-style realized pnl
                realized_pnl = (price - prev_avg) * qty - fees
                basis_sold = prev_avg * qty

                new_qty = prev_qty - qty
                # Keep avg cost for remaining shares; reset to 0 if flat
                new_avg = prev_avg if abs(new_qty) > 1e-12 else 0.0

                # Edge case: selling more than held can create negatives.
                # We keep avg cost stable; this is "best effort" for unknown short logic.
                st["qty"] = new_qty
                st["avg"] = new_avg
                state[sym] = st

            out.append({
                "time": _dt_iso(ts) if ts else "",
                "symbol": sym,
                "side": side,
                "qty": qty,
                "fill_price": price,
                "notional": notional,
                "fees": fees,
                "realized_pnl": realized_pnl,
                "pos_qty_after": state[sym]["qty"],
                "avg_cost_after": state[sym]["avg"],

                # internal helpers (not exposed via CSV headers)
                "_basis_sold": basis_sold,
            })

        meta = {"tx_table": tx_tbl, "tx_rows": len(rows), "symbols": len(state)}
        return out, meta

    # ----------------------------
    # Supporting computations
    # ----------------------------

    def _window_since_dt(self, window: str) -> datetime | None:
        now = _utc_now()
        if window == "1d":
            return now - timedelta(days=1)
        if window == "7d":
            return now - timedelta(days=7)
        if window == "30d":
            return now - timedelta(days=30)
        return None  # all

    def _row_in_window(self, row: dict, since_dt: datetime | None) -> bool:
        if since_dt is None:
            return True
        ts = _parse_dt(row.get("time"))
        if not ts:
            return False
        return ts >= since_dt

    def _read_positions_map(self, conn: sqlite3.Connection, tables: set[str]) -> dict[str, dict[str, float | None]]:
        """
        Get current positions snapshot for unrealized P/L now.
        """
        pos_tbl = _pick_table(tables, ["positions", "position", "holdings", "portfolio_positions"])
        if not pos_tbl:
            return {}

        cols = _table_cols(conn, pos_tbl)

        sym = _pick_col(cols, ["symbol", "ticker", "asset"])
        qty = _pick_col(cols, ["quantity", "qty", "shares"])
        avg = _pick_col(cols, ["avg_cost", "avg_price", "cost_basis"])
        mark = _pick_col(cols, ["last_mark", "mark", "price", "last_price"])

        if not sym or not qty:
            return {}

        # try latest-asof filtering if such a column exists
        asof_col = _pick_col(cols, ["asof", "asof_date", "trade_date", "day", "date"])
        where = ""
        if asof_col:
            where = f"WHERE {asof_col} = (SELECT MAX({asof_col}) FROM {pos_tbl})"

        sel = [f"{sym} AS symbol", f"{qty} AS qty"]
        if avg:
            sel.append(f"{avg} AS avg_cost")
        else:
            sel.append("NULL AS avg_cost")
        if mark:
            sel.append(f"{mark} AS mark")
        else:
            sel.append("NULL AS mark")

        rows = conn.execute(f"SELECT {', '.join(sel)} FROM {pos_tbl} {where}").fetchall()

        out: dict[str, dict[str, float | None]] = {}
        for r in rows:
            s = str(r["symbol"] or "").strip()
            if not s:
                continue
            out[s] = {
                "qty": _safe_float(r["qty"]),
                "avg_cost": _safe_float(r["avg_cost"]),
                "mark": _safe_float(r["mark"]),
            }
        return out

    def _compute_unrealized_now(self, conn: sqlite3.Connection, tables: set[str]) -> float | None:
        """
        Unrealized P/L now = sum((mark - avg_cost) * qty) over positions.
        """
        pos_map = self._read_positions_map(conn, tables)
        if not pos_map:
            return None

        total = 0.0
        any_ok = False
        for sym, p in pos_map.items():
            qty = _safe_float(p.get("qty")) or 0.0
            avg = _safe_float(p.get("avg_cost"))
            mark = _safe_float(p.get("mark"))
            if avg is None or mark is None:
                continue
            total += (mark - avg) * qty
            any_ok = True

        return total if any_ok else None

    def _compute_realized_today(self, full_blotter: list[dict]) -> float | None:
        """
        Realized P/L today (UTC midnight -> now) from sells.
        """
        now = _utc_now()
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        total = 0.0
        any_ok = False

        for r in full_blotter:
            rp = _safe_float(r.get("realized_pnl"))
            if rp is None:
                continue
            ts = _parse_dt(r.get("time"))
            if not ts:
                continue
            if ts >= start:
                total += rp
                any_ok = True

        return total if any_ok else 0.0

    def _compute_win_rate(self, full_blotter: list[dict], window: str) -> tuple[float | None, str | None]:
        """
        Win rate = profitable sells / total sells
        """
        since_dt = self._window_since_dt(window)
        wins = 0
        sells = 0

        for r in full_blotter:
            if not self._row_in_window(r, since_dt):
                continue
            rp = _safe_float(r.get("realized_pnl"))
            if rp is None:
                continue  # not a sell
            sells += 1
            if rp > 0:
                wins += 1

        if sells == 0:
            return None, "0 sells"

        wr = wins / sells
        return wr, f"{wins} / {sells} sells"

    def _compute_equity_today(self, conn: sqlite3.Connection, tables: set[str]) -> tuple[float | None, float | None, float | None]:
        """
        Best-effort equity + today pnl $ and %.
        Tries portfolio_daily-like tables if present.
        """
        eq_tbl = _pick_table(
            tables,
            [
                "portfolio_daily",
                "portfolio_dailies",
                "portfolio_snapshots",
                "daily_snapshots",
                "portfolio_values",
            ],
        )
        if not eq_tbl:
            return None, None, None

        cols = _table_cols(conn, eq_tbl)
        dcol = _pick_col(cols, ["asof", "date", "day", "ts"])
        ecol = _pick_col(cols, ["equity", "total_equity", "nav"])
        dayret_col = _pick_col(cols, ["day_return", "daily_return", "ret_day"])

        if not dcol or not ecol:
            return None, None, None

        # latest two points
        rows = conn.execute(
            f"SELECT {dcol} AS d, {ecol} AS equity"
            + (f", {dayret_col} AS day_return" if dayret_col else "")
            + f" FROM {eq_tbl} ORDER BY d DESC LIMIT 2"
        ).fetchall()

        if not rows:
            return None, None, None

        eq_now = _safe_float(rows[0]["equity"])
        if eq_now is None:
            return None, None, None

        # try compute from previous equity
        if len(rows) >= 2:
            eq_prev = _safe_float(rows[1]["equity"])
            if eq_prev is not None and eq_prev != 0:
                pnl_usd = eq_now - eq_prev
                pnl_pct = (eq_now / eq_prev) - 1.0
                return eq_now, pnl_usd, pnl_pct

        # fallback: day_return column if present
        if dayret_col and "day_return" in rows[0].keys():
            dr = _safe_float(rows[0]["day_return"])
            if dr is not None:
                pnl_pct = dr
                pnl_usd = eq_now * dr
                return eq_now, pnl_usd, pnl_pct

        return eq_now, None, None

    def _compute_status(self, conn: sqlite3.Connection, tables: set[str]) -> tuple[str, str, str | None, str | None]:
        """
        Status = OK / WARNING / ERROR
        Includes short reason derived from latest run notes or errors.
        """
        run_tbl = _pick_table(tables, ["runs", "run"])
        if not run_tbl:
            # If we can't find runs, still run dashboard.
            return "WARNING", "runs table not found", None, None

        cols = _table_cols(conn, run_tbl)
        tcol = _pick_col(cols, ["type", "run_type"])
        scol = _pick_col(cols, ["status"])
        asof_col = _pick_col(cols, ["asof", "asof_date", "trade_date"])
        rid_col = _pick_col(cols, ["id", "run_id"])
        note_col = _pick_col(cols, ["notes"])
        st_col = _pick_col(cols, ["started_at", "start_ts", "started"])
        en_col = _pick_col(cols, ["ended_at", "end_ts", "ended"])

        if not scol:
            return "WARNING", "run status column missing", None, None

        sel = []
        sel.append(f"{scol} AS s")
        sel.append((f"{tcol} AS t" if tcol else "NULL AS t"))
        sel.append((f"{asof_col} AS a" if asof_col else "NULL AS a"))
        sel.append((f"{rid_col} AS r" if rid_col else "NULL AS r"))
        sel.append((f"{note_col} AS n" if note_col else "NULL AS n"))
        sel.append((f"{st_col} AS st" if st_col else "NULL AS st"))
        sel.append((f"{en_col} AS en" if en_col else "NULL AS en"))

        row = conn.execute(
            f"SELECT {', '.join(sel)} FROM {run_tbl} ORDER BY id DESC LIMIT 1"
        ).fetchone()

        if not row:
            return "WARNING", "no runs yet", None, None

        raw_status = str(row["s"] or "").strip().lower()

        # normalize status
        if raw_status in ("ok", "success", "succeeded", "done"):
            status = "OK"
        elif "warn" in raw_status:
            status = "WARNING"
        elif raw_status in ("error", "failed", "fail"):
            status = "ERROR"
        else:
            status = "WARNING"

        notes_txt = row["n"] if "n" in row.keys() else None
        kv = _parse_run_notes(notes_txt)

        # build reason
        reason = ""
        last_error = kv.get("trade_error") or kv.get("news_error") or kv.get("error") or ""

        trades_ex = kv.get("trades_executed")
        prices_changed = kv.get("prices_changed")
        news_ins = kv.get("news_inserted")

        if status == "OK":
            reason = "healthy"
        else:
            if last_error:
                reason = _short(last_error, 110)
            elif trades_ex == "0":
                reason = "no trades executed"
            elif prices_changed == "0":
                reason = "no price updates"
            elif news_ins == "0":
                reason = "no news ingested"
            else:
                reason = _short(notes_txt, 110) if notes_txt else "check last run notes"

        # compact run display
        parts = []
        if row["r"] is not None:
            parts.append(f"#{row['r']}")
        if row["t"]:
            parts.append(str(row["t"]))
        parts.append(status)
        compact = " ".join([p for p in parts if p])

        # detail
        st = row["st"] if "st" in row.keys() else None
        en = row["en"] if "en" in row.keys() else None
        a = row["a"] if "a" in row.keys() else None

        detail_parts = []
        if a:
            detail_parts.append(f"asof={a}")
        if st:
            detail_parts.append(f"start={st}")
        if en:
            detail_parts.append(f"end={en}")
        if trades_ex is not None:
            detail_parts.append(f"trades={trades_ex}")
        detail = " | ".join(detail_parts) if detail_parts else None

        return status, reason, compact, detail

    def _compute_positive_day_streak(self, conn: sqlite3.Connection, tables: set[str]) -> tuple[int, str | None]:
        """
        Optional: consecutive positive days from equity history.
        If portfolio_daily table exists, compute equity deltas.
        """
        eq_tbl = _pick_table(
            tables,
            [
                "portfolio_daily",
                "portfolio_dailies",
                "portfolio_snapshots",
                "daily_snapshots",
                "portfolio_values",
            ],
        )
        if not eq_tbl:
            return 0, "no equity history"

        cols = _table_cols(conn, eq_tbl)
        dcol = _pick_col(cols, ["asof", "date", "day", "ts"])
        ecol = _pick_col(cols, ["equity", "total_equity", "nav"])
        if not dcol or not ecol:
            return 0, "equity cols missing"

        # pull recent ~90 rows for streak calc
        rows = conn.execute(
            f"SELECT {dcol} AS d, {ecol} AS equity FROM {eq_tbl} ORDER BY d DESC LIMIT 120"
        ).fetchall()

        if len(rows) < 2:
            return 0, "not enough data"

        equities = []
        for r in reversed(rows):  # oldest -> newest
            eq = _safe_float(r["equity"])
            if eq is None:
                continue
            equities.append(eq)

        if len(equities) < 2:
            return 0, "not enough valid equity rows"

        # compute daily pnl (approx)
        streak = 0
        for i in range(len(equities) - 1, 0, -1):
            pnl = equities[i] - equities[i - 1]
            if pnl > 0:
                streak += 1
            else:
                break

        return streak, "equity-based streak"

    # ----------------------------
    # Endpoints must be stable
    # ----------------------------


def run_server(host: str, port: int, db_path: str) -> None:
    db_path = os.path.abspath(os.path.expanduser(db_path))
    DashboardHandler.DB_PATH = db_path

    httpd = ThreadingHTTPServer((host, port), DashboardHandler)
    print(f"[krystalball2] dashboard serving on http://{host}:{port}")
    print(f"[krystalball2] db: {db_path}")
    print("[krystalball2] Ctrl+C to stop")
    httpd.serve_forever()


def main() -> None:
    default_db = os.environ.get(
        "KRYSTALBALL2_DB",
        "/home/athens/krystalball2/data/krystalball2.sqlite",
    )

    ap = argparse.ArgumentParser(description="KrystalBall2 dashboard (gamified, read-only)")
    ap.add_argument("--host", default="0.0.0.0", help="bind host (default: 0.0.0.0)")
    ap.add_argument("--port", type=int, default=8081, help="bind port (default: 8081)")
    ap.add_argument("--db", default=default_db, help=f"sqlite path (default: {default_db})")
    args = ap.parse_args()

    run_server(args.host, args.port, args.db)


if __name__ == "__main__":
    main()
