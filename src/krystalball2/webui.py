"""
KrystalBall2 Web UI (stdlib-only).

Run:
  python -m krystalball2.webui --db .\\data\\krystalball2.sqlite --port 8000

Design goals:
- No heavy deps: stdlib http.server + sqlite3
- Chart.js via CDN (browser-side only)
- Schema-tolerant: best-effort introspection; if missing data -> "No data"
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sqlite3
import sys
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import parse_qs, urlparse


# ----------------------------
# Datetime helpers
# ----------------------------

def _parse_dt(val: Any) -> Optional[dt.datetime]:
    if val is None:
        return None
    if isinstance(val, dt.datetime):
        return val
    if isinstance(val, (int, float)):
        try:
            if val > 1_000_000_000_000:  # ms
                return dt.datetime.utcfromtimestamp(val / 1000.0)
            if val > 1_000_000_000:  # seconds
                return dt.datetime.utcfromtimestamp(val)
        except Exception:
            return None
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        s = s.replace("Z", "+00:00")
        try:
            return dt.datetime.fromisoformat(s)
        except Exception:
            pass
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%m/%d/%Y %H:%M:%S"):
            try:
                return dt.datetime.strptime(s, fmt)
            except Exception:
                continue
    return None


def _iso(val: Optional[dt.datetime]) -> Optional[str]:
    return val.isoformat() if val else None


# ----------------------------
# SQLite helpers / introspection
# ----------------------------

def _connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def _list_tables(conn: sqlite3.Connection) -> List[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master "
        "WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    return [r["name"] for r in rows]


def _table_columns(conn: sqlite3.Connection, table: str) -> List[str]:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return [r["name"] for r in rows]


def _pick_column(cols: Sequence[str], candidates: Sequence[str]) -> Optional[str]:
    cmap = {c.lower(): c for c in cols}
    for cand in candidates:
        if cand.lower() in cmap:
            return cmap[cand.lower()]
    return None


def _find_table_by_columns(
    conn: sqlite3.Connection,
    required_any: Sequence[str],
    required_timeish: Sequence[str] = (),
    table_name_hints: Sequence[str] = (),
) -> Optional[str]:
    tables = _list_tables(conn)
    req_any = {c.lower() for c in required_any}
    timeish = {c.lower() for c in required_timeish}
    hints = [h.lower() for h in table_name_hints]

    best_score = 0
    best_table: Optional[str] = None

    for t in tables:
        cols = _table_columns(conn, t)
        cols_l = [c.lower() for c in cols]
        colset = set(cols_l)

        # must contain at least one of required_any
        if not (colset & req_any):
            continue

        score = 0
        score += 10 * len(colset & req_any)
        if timeish:
            score += 5 * len(colset & timeish)

        tl = t.lower()
        for h in hints:
            if h and h in tl:
                score += 7

        if score > best_score:
            best_score = score
            best_table = t

    return best_table


def _latest_row(conn: sqlite3.Connection, table: str, time_col: str) -> Optional[sqlite3.Row]:
    return conn.execute(f"SELECT * FROM {table} ORDER BY {time_col} DESC LIMIT 1").fetchone()


def _sum_cost_fields(rows: Iterable[sqlite3.Row], cols: Sequence[str]) -> float:
    total = 0.0
    for r in rows:
        for c in cols:
            try:
                v = r[c]
            except Exception:
                v = None
            if v is None:
                continue
            try:
                total += float(v)
            except Exception:
                continue
    return total


# ----------------------------
# Schema guessing + data access
# ----------------------------

@dataclass(frozen=True)
class SchemaGuess:
    equity_table: Optional[str]
    trades_table: Optional[str]
    positions_table: Optional[str]
    runs_table: Optional[str]


def _guess_schema(conn: sqlite3.Connection) -> SchemaGuess:
    equity_table = _find_table_by_columns(
        conn,
        required_any=("equity", "total_equity", "portfolio_value", "value"),
        required_timeish=("ts", "timestamp", "created_at", "as_of", "date", "dt", "run_at"),
        table_name_hints=("snapshot", "snapshots", "portfolio", "equity", "valuation"),
    )

    trades_table = _find_table_by_columns(
        conn,
        required_any=("symbol", "ticker", "qty", "quantity"),
        required_timeish=("ts", "timestamp", "created_at", "executed_at", "as_of", "date", "dt"),
        table_name_hints=("trade", "trades", "transaction", "transactions", "fill", "fills", "ledger"),
    )

    positions_table = _find_table_by_columns(
        conn,
        required_any=("symbol", "ticker", "qty", "quantity"),
        required_timeish=("ts", "timestamp", "created_at", "as_of", "date", "dt"),
        table_name_hints=("position", "positions", "holding", "holdings", "portfolio"),
    )

    runs_table = _find_table_by_columns(
        conn,
        required_any=("status", "run_type", "type"),
        required_timeish=("ts", "timestamp", "created_at", "started_at", "ended_at", "run_at"),
        table_name_hints=("run", "runs"),
    )

    if positions_table and trades_table and positions_table == trades_table:
        positions_table = None

    return SchemaGuess(equity_table=equity_table, trades_table=trades_table,
                       positions_table=positions_table, runs_table=runs_table)


def _fetch_equity_series(
    conn: sqlite3.Connection,
    table: str,
    time_col: str,
    equity_col: str,
    range_key: str,
) -> List[Dict[str, Any]]:
    latest = _latest_row(conn, table, time_col)
    if not latest:
        return []

    latest_dt = _parse_dt(latest[time_col])
    rng = (range_key or "ALL").upper()
    delta_map = {
        "1D": dt.timedelta(days=1),
        "1W": dt.timedelta(days=7),
        "1M": dt.timedelta(days=30),
        "1Y": dt.timedelta(days=365),
        "ALL": None,
    }
    if rng not in delta_map:
        rng = "ALL"

    if latest_dt and delta_map[rng]:
        start_dt = latest_dt - delta_map[rng]
        rows = conn.execute(
            f"SELECT {time_col} AS t, {equity_col} AS v FROM {table} "
            f"WHERE {equity_col} IS NOT NULL AND {time_col} >= ? "
            f"ORDER BY {time_col} ASC",
            (start_dt.isoformat(),),
        ).fetchall()
    else:
        rows = conn.execute(
            f"SELECT {time_col} AS t, {equity_col} AS v FROM {table} "
            f"WHERE {equity_col} IS NOT NULL ORDER BY {time_col} ASC"
        ).fetchall()

    points: List[Dict[str, Any]] = []
    for r in rows:
        t = _parse_dt(r["t"])
        points.append({"t": _iso(t) or str(r["t"]), "equity": r["v"]})

    # downsample if huge
    max_points = 2000
    n = len(points)
    if n > max_points:
        stride = max(1, n // max_points)
        points = points[::stride]
        if points and points[-1] != points[-1]:
            pass
        # ensure last point is included
        if points and points[-1]["t"] != (points[-1]["t"]):
            pass
        if points and points[-1] != ({"t": points[-1]["t"], "equity": points[-1]["equity"]}):
            pass
        if rows:
            last = rows[-1]
            last_dt = _parse_dt(last["t"])
            last_point = {"t": _iso(last_dt) or str(last["t"]), "equity": last["v"]}
            if points[-1] != last_point:
                points.append(last_point)

    return points


def _compute_metrics(conn: sqlite3.Connection, schema: SchemaGuess) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "equity": None,
        "day_change_pct": None,
        "cumulative_pct": None,
        "cash": None,
        "last_run_status": None,
        "last_run_type": None,
        "last_run_at": None,
        "trades_executed": None,
        "total_costs": None,
        "notes": [],
    }

    # Runs
    if schema.runs_table:
        cols = _table_columns(conn, schema.runs_table)
        time_col = _pick_column(cols, ("ended_at", "run_at", "timestamp", "ts", "created_at", "started_at"))
        status_col = _pick_column(cols, ("status",))
        type_col = _pick_column(cols, ("run_type", "type"))
        if time_col and status_col:
            r = _latest_row(conn, schema.runs_table, time_col)
            if r:
                out["last_run_status"] = r[status_col]
                out["last_run_type"] = r[type_col] if type_col else None
                out["last_run_at"] = str(r[time_col])

    # Equity / cash / changes
    if schema.equity_table:
        cols = _table_columns(conn, schema.equity_table)
        time_col = _pick_column(cols, ("as_of", "timestamp", "ts", "created_at", "date", "dt", "run_at"))
        equity_col = _pick_column(cols, ("equity", "total_equity", "portfolio_value", "value"))
        cash_col = _pick_column(cols, ("cash", "cash_balance", "cash_usd", "cash_value"))
        if time_col and equity_col:
            q = (
                f"SELECT {time_col} AS t, {equity_col} AS e"
                + (f", {cash_col} AS c" if cash_col else "")
                + f" FROM {schema.equity_table} WHERE {equity_col} IS NOT NULL ORDER BY {time_col} ASC"
            )
            rows = conn.execute(q).fetchall()
            if rows:
                first = rows[0]
                last = rows[-1]
                out["equity"] = last["e"]
                if cash_col:
                    out["cash"] = last["c"]
                try:
                    f = float(first["e"])
                    l = float(last["e"])
                    if f != 0:
                        out["cumulative_pct"] = (l / f - 1.0) * 100.0
                except Exception:
                    pass

                last_dt = _parse_dt(last["t"])
                if last_dt:
                    target = last_dt - dt.timedelta(days=1)
                    prev = None
                    for r in reversed(rows[:-1]):
                        rdt = _parse_dt(r["t"])
                        if rdt and rdt <= target:
                            prev = r
                            break
                    if prev:
                        try:
                            pe = float(prev["e"])
                            le = float(last["e"])
                            if pe != 0:
                                out["day_change_pct"] = (le / pe - 1.0) * 100.0
                        except Exception:
                            pass

    # Trades / costs / count
    if schema.trades_table:
        cols = _table_columns(conn, schema.trades_table)
        time_col = _pick_column(cols, ("executed_at", "timestamp", "ts", "created_at", "as_of", "date", "dt"))
        cost_cols = [
            c for c in cols
            if c.lower() in ("fee", "fees", "commission", "commissions", "transaction_cost", "tx_cost", "cost", "total_cost")
        ]
        order = f"ORDER BY {time_col} DESC" if time_col else ""
        try:
            trades = conn.execute(f"SELECT * FROM {schema.trades_table} {order} LIMIT 200").fetchall()
        except Exception:
            trades = []

        if trades:
            out["total_costs"] = _sum_cost_fields(trades, cost_cols) if cost_cols else None

            run_id_col = _pick_column(cols, ("run_id", "runid", "decision_run_id", "decision_id"))
            if run_id_col:
                try:
                    rid_row = conn.execute(
                        f"SELECT {run_id_col} AS rid FROM {schema.trades_table} "
                        f"WHERE {run_id_col} IS NOT NULL "
                        + (f"ORDER BY {time_col} DESC LIMIT 1" if time_col else "LIMIT 1")
                    ).fetchone()
                    if rid_row and rid_row["rid"] is not None:
                        n = conn.execute(
                            f"SELECT COUNT(*) AS n FROM {schema.trades_table} WHERE {run_id_col} = ?",
                            (rid_row["rid"],),
                        ).fetchone()
                        out["trades_executed"] = int(n["n"]) if n else None
                except Exception:
                    pass

            if out["trades_executed"] is None and time_col:
                try:
                    latest_dt = _parse_dt(trades[0][time_col])
                    if latest_dt:
                        start = (latest_dt - dt.timedelta(hours=24)).isoformat()
                        n = conn.execute(
                            f"SELECT COUNT(*) AS n FROM {schema.trades_table} WHERE {time_col} >= ?",
                            (start,),
                        ).fetchone()
                        out["trades_executed"] = int(n["n"]) if n else None
                except Exception:
                    pass

    if not schema.equity_table:
        out["notes"].append("Equity/snapshot table not found; equity chart will show No data.")
    if not schema.trades_table:
        out["notes"].append("Trades table not found; trades/costs will show No data.")
    if not schema.positions_table:
        out["notes"].append("Positions table not found; positions will show No data.")

    return out


def _fetch_positions(conn: sqlite3.Connection, schema: SchemaGuess) -> List[Dict[str, Any]]:
    if not schema.positions_table:
        return []
    table = schema.positions_table
    cols = _table_columns(conn, table)

    sym_col = _pick_column(cols, ("symbol", "ticker"))
    qty_col = _pick_column(cols, ("qty", "quantity", "shares"))
    mv_col = _pick_column(cols, ("market_value", "value", "position_value"))
    avg_col = _pick_column(cols, ("avg_price", "average_price", "cost_basis", "avg_cost"))
    time_col = _pick_column(cols, ("as_of", "timestamp", "ts", "created_at", "date", "dt"))

    if not sym_col or not qty_col:
        return []

    where = ""
    params: Tuple[Any, ...] = ()
    if time_col:
        try:
            latest = _latest_row(conn, table, time_col)
            if latest:
                where = f"WHERE {time_col} = ?"
                params = (latest[time_col],)
        except Exception:
            where = ""
            params = ()

    select_cols = [sym_col, qty_col]
    if mv_col:
        select_cols.append(mv_col)
    if avg_col:
        select_cols.append(avg_col)
    if time_col:
        select_cols.append(time_col)

    q = f"SELECT {', '.join(select_cols)} FROM {table} {where} ORDER BY {sym_col} ASC"
    try:
        rows = conn.execute(q, params).fetchall()
    except Exception:
        return []

    out: List[Dict[str, Any]] = []
    for r in rows:
        out.append({
            "symbol": r[sym_col],
            "quantity": r[qty_col],
            "market_value": r[mv_col] if mv_col else None,
            "avg_price": r[avg_col] if avg_col else None,
            "as_of": str(r[time_col]) if time_col else None,
        })
    return out


def _fetch_trades(conn: sqlite3.Connection, schema: SchemaGuess, limit: int = 50) -> List[Dict[str, Any]]:
    if not schema.trades_table:
        return []
    table = schema.trades_table
    cols = _table_columns(conn, table)

    sym_col = _pick_column(cols, ("symbol", "ticker"))
    qty_col = _pick_column(cols, ("qty", "quantity", "shares"))
    side_col = _pick_column(cols, ("side", "action", "type"))
    price_col = _pick_column(cols, ("price", "fill_price", "executed_price"))
    time_col = _pick_column(cols, ("executed_at", "timestamp", "ts", "created_at", "as_of", "date", "dt"))
    fee_col = _pick_column(cols, ("fee", "commission", "transaction_cost", "cost", "total_cost"))

    order = f"ORDER BY {time_col} DESC" if time_col else ""
    try:
        rows = conn.execute(f"SELECT * FROM {table} {order} LIMIT ?", (int(limit),)).fetchall()
    except Exception:
        try:
            rows = conn.execute(f"SELECT * FROM {table} LIMIT ?", (int(limit),)).fetchall()
        except Exception:
            return []

    out: List[Dict[str, Any]] = []
    for r in rows:
        keys = set(r.keys())
        out.append({
            "ts": str(r[time_col]) if time_col and time_col in keys else None,
            "symbol": r[sym_col] if sym_col and sym_col in keys else None,
            "side": r[side_col] if side_col and side_col in keys else None,
            "quantity": r[qty_col] if qty_col and qty_col in keys else None,
            "price": r[price_col] if price_col and price_col in keys else None,
            "fee": r[fee_col] if fee_col and fee_col in keys else None,
        })
    return out


# ----------------------------
# Frontend (single-file HTML)
# ----------------------------

_DASHBOARD_HTML = """<!doctype html>
<html>
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>KrystalBall2 Dashboard</title>
  <style>
    :root {
      --bg: #1f1f1f;
      --panel: #2a2a2a;
      --text: #e8e8e8;
      --muted: #b8b8b8;
      --border: #3a3a3a;
      --accent: #7aa2ff;
    }
    body { margin:0; font-family: system-ui, -apple-system, Segoe UI, Roboto, Helvetica, Arial, sans-serif; background:var(--bg); color:var(--text); }
    header { padding:14px 18px; border-bottom:1px solid var(--border); display:flex; align-items:baseline; gap:10px; }
    header h1 { font-size:16px; margin:0; font-weight:650; letter-spacing:0.2px; }
    header .meta { color:var(--muted); font-size:12px; }
    .wrap { padding:16px 18px 28px; max-width:1200px; margin:0 auto; }
    .grid { display:grid; grid-template-columns:1fr; gap:14px; }
    @media (min-width: 980px) { .grid { grid-template-columns: 1.2fr 0.8fr; } }
    .card { background:var(--panel); border:1px solid var(--border); border-radius:10px; padding:12px; }
    .card h2 { margin:0 0 10px 0; font-size:13px; color:var(--muted); font-weight:650; letter-spacing:0.25px; text-transform:uppercase; }
    table { width:100%; border-collapse:collapse; font-size:13px; }
    th, td { text-align:left; padding:7px 8px; border-top:1px solid var(--border); vertical-align:top; }
    th { color:var(--muted); font-weight:650; }
    .row { display:flex; gap:8px; align-items:center; flex-wrap:wrap; margin-bottom:8px; }
    .btn { background:transparent; color:var(--text); border:1px solid var(--border); border-radius:8px; padding:6px 10px; cursor:pointer; font-size:12px; }
    .btn.active { border-color:var(--accent); color:var(--accent); }
    .muted { color:var(--muted); }
    .small { font-size:12px; }
    .note { color:var(--muted); font-size:12px; margin-top:8px; line-height:1.35; }
    .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", "Courier New", monospace; }
    canvas { width:100% !important; height:320px !important; }
  </style>
</head>
<body>
  <header>
    <h1>KrystalBall2</h1>
    <div class="meta" id="metaLine">Dashboard</div>
  </header>

  <div class="wrap">
    <div class="card" style="margin-bottom: 14px;">
      <div class="row">
        <div class="small muted">Equity range:</div>
        <button class="btn" data-range="1D">1D</button>
        <button class="btn" data-range="1W">1W</button>
        <button class="btn" data-range="1M">1M</button>
        <button class="btn" data-range="1Y">1Y</button>
        <button class="btn active" data-range="ALL">ALL</button>
        <div style="flex: 1"></div>
        <div class="small muted">DB:</div>
        <div class="small mono" id="dbPath">…</div>
      </div>
      <canvas id="equityChart"></canvas>
      <div class="note" id="schemaNotes"></div>
    </div>

    <div class="grid">
      <div class="card">
        <h2>Key metrics</h2>
        <table id="metricsTable"></table>
      </div>

      <div class="card">
        <h2>Positions</h2>
        <table id="positionsTable"></table>
      </div>

      <div class="card" style="grid-column: 1 / -1;">
        <h2>Recent trades</h2>
        <table id="tradesTable"></table>
      </div>
    </div>
  </div>

  <script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.3/dist/chart.umd.min.js"></script>
  <script>
    let currentRange = "ALL";
    let chart = null;

    function fmtMoney(x) {
      if (x === null || x === undefined || x === "") return "No data";
      const n = Number(x);
      if (Number.isNaN(n)) return String(x);
      return n.toLocaleString(undefined, { style: "currency", currency: "USD" });
    }
    function fmtPct(x) {
      if (x === null || x === undefined || x === "") return "No data";
      const n = Number(x);
      if (Number.isNaN(n)) return String(x);
      return n.toFixed(2) + "%";
    }
    function fmtText(x) {
      if (x === null || x === undefined || x === "") return "No data";
      return String(x);
    }

    function setActiveRangeButtons() {
      document.querySelectorAll("button[data-range]").forEach(btn => {
        btn.classList.toggle("active", btn.dataset.range === currentRange);
      });
    }

    function renderMetrics(m) {
      const tbl = document.getElementById("metricsTable");
      const rows = [
        ["Equity", fmtMoney(m.equity)],
        ["Day change", fmtPct(m.day_change_pct)],
        ["Cumulative", fmtPct(m.cumulative_pct)],
        ["Cash", fmtMoney(m.cash)],
        ["Last run status", fmtText(m.last_run_status)],
        ["Last run type", fmtText(m.last_run_type)],
        ["Last run at", fmtText(m.last_run_at)],
        ["Trades executed", fmtText(m.trades_executed)],
        ["Total costs (recent sample)", (m.total_costs === null || m.total_costs === undefined) ? "No data" : fmtMoney(m.total_costs)],
      ];
      tbl.innerHTML = "<tbody>" + rows.map(r => (
        "<tr><th style='width: 220px;'>" + r[0] + "</th><td>" + r[1] + "</td></tr>"
      )).join("") + "</tbody>";

      const meta = document.getElementById("metaLine");
      const status = m.last_run_status ? String(m.last_run_status) : "No data";
      const at = m.last_run_at ? String(m.last_run_at) : "";
      meta.textContent = at ? ("Last run: " + status + " @ " + at) : ("Last run: " + status);

      const notes = (m.notes || []).map(s => "• " + s).join("<br/>");
      document.getElementById("schemaNotes").innerHTML = notes || "";
    }

    function renderPositions(items) {
      const tbl = document.getElementById("positionsTable");
      if (!items || items.length === 0) {
        tbl.innerHTML = "<tbody><tr><td class='muted'>No data</td></tr></tbody>";
        return;
      }
      const head = "<thead><tr><th>Symbol</th><th>Qty</th><th>Avg</th><th>Value</th><th>As of</th></tr></thead>";
      const body = "<tbody>" + items.map(p => (
        "<tr>" +
          "<td class='mono'>" + fmtText(p.symbol) + "</td>" +
          "<td>" + fmtText(p.quantity) + "</td>" +
          "<td>" + fmtMoney(p.avg_price) + "</td>" +
          "<td>" + fmtMoney(p.market_value) + "</td>" +
          "<td class='small muted'>" + fmtText(p.as_of) + "</td>" +
        "</tr>"
      )).join("") + "</tbody>";
      tbl.innerHTML = head + body;
    }

    function renderTrades(items) {
      const tbl = document.getElementById("tradesTable");
      if (!items || items.length === 0) {
        tbl.innerHTML = "<tbody><tr><td class='muted'>No data</td></tr></tbody>";
        return;
      }
      const head = "<thead><tr><th>Time</th><th>Symbol</th><th>Side</th><th>Qty</th><th>Price</th><th>Fee</th></tr></thead>";
      const body = "<tbody>" + items.map(t => (
        "<tr>" +
          "<td class='small muted'>" + fmtText(t.ts) + "</td>" +
          "<td class='mono'>" + fmtText(t.symbol) + "</td>" +
          "<td>" + fmtText(t.side) + "</td>" +
          "<td>" + fmtText(t.quantity) + "</td>" +
          "<td>" + fmtMoney(t.price) + "</td>" +
          "<td>" + fmtMoney(t.fee) + "</td>" +
        "</tr>"
      )).join("") + "</tbody>";
      tbl.innerHTML = head + body;
    }

    function renderChart(points) {
      const labels = (points || []).map(p => {
        const d = new Date(p.t);
        if (isNaN(d.getTime())) return String(p.t);
        return d.toLocaleString();
      });
      const data = (points || []).map(p => Number(p.equity));

      const ctx = document.getElementById("equityChart").getContext("2d");
      if (chart) chart.destroy();

      chart = new Chart(ctx, {
        type: "line",
        data: {
          labels,
          datasets: [{ label: "Equity", data }]
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          plugins: { legend: { display: true } },
          scales: {
            x: { ticks: { maxRotation: 0, autoSkip: true, maxTicksLimit: 10 } },
            y: { beginAtZero: false }
          }
        }
      });
    }

    async function refreshAll() {
      setActiveRangeButtons();

      const [health, metrics, positions, trades, equity] = await Promise.all([
        fetch("/api/health").then(r => r.json()).catch(() => ({})),
        fetch("/api/metrics").then(r => r.json()).catch(() => ({})),
        fetch("/api/positions").then(r => r.json()).catch(() => ([])),
        fetch("/api/trades?limit=50").then(r => r.json()).catch(() => ([])),
        fetch("/api/equity?range=" + encodeURIComponent(currentRange)).then(r => r.json()).catch(() => ({})),
      ]);

      document.getElementById("dbPath").textContent = (health && health.db_path) ? health.db_path : "…";
      renderMetrics(metrics || {});
      renderPositions(positions || []);
      renderTrades(trades || []);
      renderChart((equity && equity.points) ? equity.points : []);
    }

    document.querySelectorAll("button[data-range]").forEach(btn => {
      btn.addEventListener("click", () => {
        currentRange = btn.dataset.range;
        refreshAll();
      });
    });

    refreshAll();
  </script>
</body>
</html>
"""


# ----------------------------
# HTTP server / handler
# ----------------------------

@dataclass
class _Ctx:
    db_path: str


class Handler(BaseHTTPRequestHandler):
    server_version = "KrystalBall2WebUI/0.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        sys.stderr.write("%s - - [%s] %s\n" % (
            self.client_address[0],
            self.log_date_time_string(),
            fmt % args
        ))

    def _send_json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, separators=(",", ":"), default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html: str, status: int = 200) -> None:
        body = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_text(self, text: str, status: int = 200) -> None:
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        ctx: _Ctx = getattr(self.server, "ctx")  # type: ignore[attr-defined]
        db_path = ctx.db_path

        if path in ("", "/"):
            return self._send_html(_DASHBOARD_HTML)

        if path == "/api/health":
            exists = os.path.exists(db_path)
            return self._send_json(
                {"ok": bool(exists), "db_path": os.path.abspath(db_path)},
                status=200 if exists else 500,
            )

        if not os.path.exists(db_path):
            if path.startswith("/api/"):
                if path == "/api/equity":
                    return self._send_json({"points": []})
                if path == "/api/positions":
                    return self._send_json([])
                if path == "/api/trades":
                    return self._send_json([])
                if path == "/api/metrics":
                    return self._send_json({
                        "equity": None, "day_change_pct": None, "cumulative_pct": None, "cash": None,
                        "last_run_status": None, "last_run_type": None, "last_run_at": None,
                        "trades_executed": None, "total_costs": None,
                        "notes": [f"DB not found at: {db_path}"]
                    })
            return self._send_text("DB not found", status=404)

        try:
            with _connect(db_path) as conn:
                schema = _guess_schema(conn)

                if path == "/api/metrics":
                    return self._send_json(_compute_metrics(conn, schema))

                if path == "/api/positions":
                    return self._send_json(_fetch_positions(conn, schema))

                if path == "/api/trades":
                    try:
                        limit = int(qs.get("limit", ["50"])[0])
                    except Exception:
                        limit = 50
                    limit = max(1, min(limit, 500))
                    return self._send_json(_fetch_trades(conn, schema, limit=limit))

                if path == "/api/equity":
                    range_key = (qs.get("range", ["ALL"])[0] or "ALL").upper()
                    points: List[Dict[str, Any]] = []
                    if schema.equity_table:
                        cols = _table_columns(conn, schema.equity_table)
                        time_col = _pick_column(cols, ("as_of", "timestamp", "ts", "created_at", "date", "dt", "run_at"))
                        equity_col = _pick_column(cols, ("equity", "total_equity", "portfolio_value", "value"))
                        if time_col and equity_col:
                            points = _fetch_equity_series(conn, schema.equity_table, time_col, equity_col, range_key)
                    return self._send_json({"points": points})

        except sqlite3.Error as e:
            if path.startswith("/api/"):
                return self._send_json({"error": str(e)}, status=500)
            return self._send_text(f"SQLite error: {e}", status=500)
        except Exception as e:
            if path.startswith("/api/"):
                return self._send_json({"error": str(e)}, status=500)
            return self._send_text(f"Error: {e}", status=500)

        return self._send_text("Not found", status=HTTPStatus.NOT_FOUND)


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="python -m krystalball2.webui", description="KrystalBall2 Web UI dashboard")
    p.add_argument("--db", required=True, help="Path to SQLite DB (e.g. .\\data\\krystalball2.sqlite)")
    p.add_argument("--port", type=int, default=8000, help="Port to bind (default: 8000)")
    p.add_argument("--host", default="127.0.0.1", help="Host to bind (default: 127.0.0.1)")
    args = p.parse_args(argv)

    httpd = ThreadingHTTPServer((args.host, int(args.port)), Handler)
    httpd.ctx = _Ctx(db_path=args.db)  # type: ignore[attr-defined]

    print(f"[webui] DB: {os.path.abspath(args.db)}")
    print(f"[webui] Serving on http://{args.host}:{int(args.port)}/  (Ctrl+C to stop)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[webui] Stopping...")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
