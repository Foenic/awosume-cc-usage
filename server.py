#!/usr/bin/env python3
"""
CC Usage Monitor — Lightweight AI usage monitoring dashboard.
Reads cc-switch's SQLite database (read-only) and serves a JSON API + static dashboard.
Zero dependencies beyond Python 3 stdlib.

Usage: python3 server.py
  PORT=3000 python3 server.py
  CC_SWITCH_DB_PATH=/path/to/db python3 server.py
"""

import sqlite3
import json
import os
import time
import math
import signal
import sys
from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
from datetime import datetime, timezone

# Adapter imports for non-proxy terminal tools
try:
    from adapters import get_adapter, get_available_tools
    from adapters import aggregator as adapter_aggregator
    HAVE_ADAPTERS = True
except ImportError:
    HAVE_ADAPTERS = False

# Tools that route through cc-switch proxy database
PROXY_TOOLS = {'claude', 'codex', 'gemini'}

def is_proxy_tool(app_type):
    """Check if app_type routes to cc-switch database."""
    return not app_type or app_type == 'all' or app_type in PROXY_TOOLS

# ── Configuration ──────────────────────────────────────────────────────────

PORT = int(os.environ.get("PORT", "3000"))
DB_PATH = os.environ.get("CC_SWITCH_DB_PATH",
    os.path.expanduser("~/.cc-switch/cc-switch.db"))

# ── Cache ──────────────────────────────────────────────────────────────────

_cache = {}  # key -> { "data": ..., "ts": float }
CACHE_TTL = 30  # seconds

def cached(key, fn):
    now = time.time()
    if key in _cache and (now - _cache[key]["ts"]) < CACHE_TTL:
        return _cache[key]["data"]
    data = fn()
    _cache[key] = {"data": data, "ts": now}
    return data

# ── Database ───────────────────────────────────────────────────────────────

_db = None

def get_db():
    global _db
    if _db is None:
        if not os.path.exists(DB_PATH):
            return None
        _db = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
        _db.row_factory = sqlite3.Row
        # WAL mode is handled transparently by SQLite in read-only connections
    return _db

def close_db():
    global _db
    if _db:
        _db.close()
        _db = None

def db_available():
    return get_db() is not None

# ── Helpers ────────────────────────────────────────────────────────────────

def local_today_str():
    """Return today's date as YYYY-MM-DD in local time."""
    return datetime.now().strftime("%Y-%m-%d")

def local_midnight_ts():
    """Return Unix timestamp of local midnight today."""
    now = datetime.now()
    midnight = datetime(now.year, now.month, now.day)
    return int(midnight.timestamp())

# ── SQL Fragments ──────────────────────────────────────────────────────────

# Cross-platform fresh input token normalization (sql_helpers.rs:31-46)
# Codex/Gemini include cache_read_tokens in input_tokens; Claude does not.
FRESH_INPUT_SQL = """
CASE WHEN app_type IN ('codex', 'gemini') AND input_tokens >= cache_read_tokens
     THEN (input_tokens - cache_read_tokens)
     ELSE input_tokens END
"""

# Dedup filter aligned with effective_usage_log_filter() (usage_stats.rs:221-254)
# Excludes session-sourced entries that have a matching proxy entry within 10 min.
DEDUP_FILTER_SQL = """AND NOT (
    COALESCE(r.data_source, 'proxy') IN ('session_log', 'codex_session', 'gemini_session')
    AND EXISTS (
        SELECT 1 FROM proxy_request_logs p
        WHERE COALESCE(p.data_source, 'proxy') = 'proxy'
          AND p.app_type = r.app_type
          AND p.status_code >= 200 AND p.status_code < 300
          AND (LOWER(p.model) = LOWER(r.model) OR LOWER(p.model) = 'unknown' OR LOWER(r.model) = 'unknown')
          AND p.input_tokens = r.input_tokens
          AND p.output_tokens = r.output_tokens
          AND p.cache_read_tokens = r.cache_read_tokens
          AND (
              (r.app_type IN ('codex', 'gemini') AND r.cache_creation_tokens = 0)
              OR p.cache_creation_tokens = r.cache_creation_tokens
          )
          AND ABS(p.created_at - r.created_at) <= 600
    )
)
"""

COMBINED_DAILY_SQL = f"""
WITH daily_combined AS (
    -- 1. 已归档的历史数据
    SELECT date,
           app_type,
           model,
           CAST(total_cost_usd AS REAL) as cost,
           0.0 as cache_cost,
           request_count as reqs,
           success_count as success,
           input_tokens,
           output_tokens,
           cache_read_tokens,
           cache_creation_tokens
    FROM usage_daily_rollups
    
    UNION ALL
    
    -- 2. 未归档的原始数据
    SELECT date(created_at, 'unixepoch', 'localtime') as date,
           app_type,
           model,
           SUM(CAST(total_cost_usd AS REAL)) as cost,
           SUM(CAST(cache_read_cost_usd AS REAL) + CAST(cache_creation_cost_usd AS REAL)) as cache_cost,
           COUNT(*) as reqs,
           COUNT(CASE WHEN status_code >= 200 AND status_code < 300 THEN 1 END) as success,
           SUM({FRESH_INPUT_SQL}) as input_tokens,
           SUM(output_tokens) as output_tokens,
           SUM(cache_read_tokens) as cache_read_tokens,
           SUM(cache_creation_tokens) as cache_creation_tokens
    FROM proxy_request_logs r
    WHERE 1=1 {DEDUP_FILTER_SQL}
      AND NOT EXISTS (SELECT 1 FROM usage_daily_rollups ur WHERE ur.date = date(r.created_at, 'unixepoch', 'localtime') AND ur.app_type = r.app_type)
    GROUP BY date, app_type, model
)
"""

def where_app(app_type, table="r"):
    if app_type:
        return f" AND {table}.app_type = ?"
    return ""

def where_days_raw(days):
    """Filter raw logs by created_at range."""
    midnight = local_midnight_ts()
    if days == 1:
        return " AND r.created_at >= ?", [midnight]
    else:
        start = midnight - (days - 1) * 86400
        return " AND r.created_at >= ?", [start]

# ── Query Functions ────────────────────────────────────────────────────────

def get_app_types():
    db = get_db()
    if not db:
        return []
    rows = db.execute("""
        SELECT DISTINCT app_type FROM proxy_request_logs
        UNION
        SELECT DISTINCT app_type FROM usage_daily_rollups
        ORDER BY app_type
    """).fetchall()
    return [r[0] for r in rows]

def get_summary(app_type=None, days=1):
    """Return { totalCost, cacheCost, successRate, totalRequests }."""
    db = get_db()
    if not db:
        return {"totalCost": 0, "cacheCost": None, "successRate": 0, "totalRequests": 0}

    midnight = local_midnight_ts()
    start_date = datetime.fromtimestamp(midnight - (days - 1) * 86400).strftime("%Y-%m-%d")

    params = [start_date]
    app_sql = ""
    if app_type:
        app_sql = " AND app_type = ?"
        params.append(app_type)

    sql = f"""
        {COMBINED_DAILY_SQL}
        SELECT COALESCE(SUM(cost), 0.0) as total_cost,
               COALESCE(SUM(cache_cost), 0.0) as cache_cost,
               COALESCE(SUM(reqs), 0) as total_reqs,
               COALESCE(SUM(success), 0) as success_reqs,
               COALESCE(SUM(input_tokens), 0) as input_tokens,
               COALESCE(SUM(output_tokens), 0) as output_tokens,
               COALESCE(SUM(cache_read_tokens), 0) as cache_read_tokens,
               COALESCE(SUM(cache_creation_tokens), 0) as cache_creation_tokens
        FROM daily_combined
        WHERE date >= ? {app_sql}
    """
    row = db.execute(sql, params).fetchone()

    total_cost = row["total_cost"]
    total_req = row["total_reqs"]
    success_req = row["success_reqs"]
    success_rate = round((success_req / total_req * 100), 1) if total_req > 0 else 0

    has_rollup_sql = "SELECT COUNT(*) FROM usage_daily_rollups WHERE date >= ?" + (" AND app_type = ?" if app_type else "")
    has_rollup = db.execute(has_rollup_sql, params).fetchone()[0] > 0

    cache_cost = float(row["cache_cost"]) if row["cache_cost"] is not None and not has_rollup else None

    # 计算真实消耗 Token 总计 (包含输入、输出、命中)
    input_t = row["input_tokens"] or 0
    output_t = row["output_tokens"] or 0
    cache_read_t = row["cache_read_tokens"] or 0
    cache_create_t = row["cache_creation_tokens"] or 0
    total_t = input_t + output_t + cache_read_t + cache_create_t

    return {
        "totalCost": round(float(total_cost), 4),
        "cacheCost": round(float(cache_cost), 4) if cache_cost is not None else None,
        "successRate": success_rate,
        "totalRequests": total_req,
        "inputTokens": input_t,
        "outputTokens": output_t,
        "cacheReadTokens": cache_read_t,
        "cacheCreationTokens": cache_create_t,
        "totalTokens": total_t
    }

def get_model_costs(app_type=None, days=1):
    """Return [{ model, cost, percentage }] sorted by cost descending."""
    db = get_db()
    if not db:
        return []

    midnight = local_midnight_ts()
    start_date = datetime.fromtimestamp(midnight - (days - 1) * 86400).strftime("%Y-%m-%d")

    params = [start_date]
    app_sql = ""
    if app_type:
        app_sql = " AND app_type = ?"
        params.append(app_type)

    sql = f"""
        {COMBINED_DAILY_SQL}
        SELECT model, COALESCE(SUM(cost), 0.0) as cost
        FROM daily_combined
        WHERE date >= ? {app_sql}
        GROUP BY model
        ORDER BY cost DESC
    """
    rows = db.execute(sql, params).fetchall()

    total = sum(float(r["cost"]) for r in rows)
    result = []
    for r in rows:
        cost = float(r["cost"])
        result.append({
            "model": r["model"],
            "cost": round(cost, 4),
            "percentage": round((cost / total * 100), 1) if total > 0 else 0
        })
    return result


def get_trends(app_type=None, days=1, interval="10m", date_start=None, date_end=None):
    """Return [{ ts, cost, tokens: {total, input, output, cacheRead, cacheCreate} }].

    interval: "10m" | "1h" | "1d"
    If date_start/date_end are provided (YYYY-MM-DD), they override days.
    """
    db = get_db()
    if not db:
        return []

    midnight = local_midnight_ts()

    # Resolve time range: custom date range takes priority over days
    if date_start and date_end:
        try:
            start_dt = datetime.strptime(date_start, "%Y-%m-%d")
            end_dt = datetime.strptime(date_end, "%Y-%m-%d")
            start_ts = int(start_dt.timestamp())
            # Include the full end date
            end_ts = int(end_dt.timestamp()) + 86400
            start_date_str = date_start
            end_date_str = date_end
            days = (end_ts - start_ts) // 86400 + 1
        except ValueError:
            date_start = date_end = None

    if date_start is None:
        start_ts = midnight if days == 1 else midnight - (days - 1) * 86400
        start_date_str = datetime.fromtimestamp(start_ts).strftime("%Y-%m-%d")

    # ── Daily aggregation ────────────────────────────────────────────────
    if interval == "1d":
        # Use COMBINED_DAILY_SQL for daily rollup data
        if date_start and date_end:
            start_date = date_start
            end_date = date_end
        else:
            start_date = datetime.fromtimestamp(start_ts).strftime("%Y-%m-%d")

        params = [start_date]
        app_sql = ""
        if app_type:
            app_sql = " AND app_type = ?"
            params.append(app_type)

        # Add date_end filter if custom range
        date_filter = ""
        if date_start and date_end:
            date_filter = " AND date <= ?"
            params.append(date_end)

        sql = f"""
            {COMBINED_DAILY_SQL}
            SELECT date,
                   SUM(cost) as cost,
                   SUM(input_tokens) as input_tokens,
                   SUM(output_tokens) as output_tokens,
                   SUM(cache_read_tokens) as cache_read_tokens,
                   SUM(cache_creation_tokens) as cache_creation_tokens
            FROM daily_combined
            WHERE date >= ? {date_filter} {app_sql}
            GROUP BY date
            ORDER BY date ASC
        """
        points = []
        for row in db.execute(sql, params):
            ts = int(datetime.strptime(row["date"], "%Y-%m-%d").timestamp())
            tokens = {
                "total": row["input_tokens"] + row["output_tokens"] + row["cache_read_tokens"] + row["cache_creation_tokens"],
                "input": row["input_tokens"],
                "output": row["output_tokens"],
                "cacheRead": row["cache_read_tokens"],
                "cacheCreate": row["cache_creation_tokens"]
            }
            points.append({"ts": ts, "cost": round(float(row["cost"]), 4), "tokens": tokens})
        return points

    # ── Sub-daily aggregation (10m or 1h) from raw logs ──────────────────
    div_secs = 600 if interval == "10m" else 3600
    raw_params = [start_ts]
    raw_app_sql = ""
    if app_type:
        raw_app_sql = " AND r.app_type = ?"
        raw_params.append(app_type)

    # Add end_ts filter for custom date range
    end_filter = ""
    if date_start and date_end:
        end_filter = " AND r.created_at < ?"
        raw_params.append(end_ts)

    raw_sql = f"""
        SELECT (created_at / {div_secs}) * {div_secs} as time_ts,
               SUM(CAST(total_cost_usd AS REAL)) as cost,
               COUNT(*) as reqs,
               SUM({FRESH_INPUT_SQL}) as fresh_input,
               SUM(output_tokens) as output_tokens,
               SUM(cache_read_tokens) as cache_read_tokens,
               SUM(cache_creation_tokens) as cache_creation_tokens
        FROM proxy_request_logs r
        WHERE r.created_at >= ? {end_filter} {DEDUP_FILTER_SQL} {raw_app_sql}
        GROUP BY time_ts ORDER BY time_ts ASC
    """
    points = []
    for row in db.execute(raw_sql, raw_params):
        tokens = {
            "total": row["fresh_input"] + row["output_tokens"] + row["cache_read_tokens"] + row["cache_creation_tokens"],
            "input": row["fresh_input"],
            "output": row["output_tokens"],
            "cacheRead": row["cache_read_tokens"],
            "cacheCreate": row["cache_creation_tokens"]
        }
        points.append({"ts": row["time_ts"], "cost": round(float(row["cost"]), 4), "tokens": tokens})
    return points


def get_last_rollup():
    """Return the most recent rollup date or None."""
    db = get_db()
    if not db:
        return None
    row = db.execute("SELECT MAX(date) FROM usage_daily_rollups").fetchone()
    return row[0] if row else None

def fmtTokens(n):
    if n is None: return "0"
    if n >= 1e6: return f"{n / 1e6:.1f}M"
    if n >= 1e3: return f"{n / 1e3:.1f}K"
    return str(n)

def get_percentile(latencies, p):
    if not latencies:
        return 0.0
    sorted_lats = sorted(latencies)
    idx = (len(sorted_lats) - 1) * p
    low = math.floor(idx)
    high = math.ceil(idx)
    if low == high:
        val = sorted_lats[low]
    else:
        val = sorted_lats[low] * (high - idx) + sorted_lats[high] * (idx - low)
    return round(val / 1000.0, 2)

def get_logs(app_type=None, model=None, status=None, q=None, days=1, page=1, limit=10):
    db = get_db()
    if not db:
        return {"items": [], "total": 0, "page": page, "limit": limit, "pages": 0}

    midnight = local_midnight_ts()
    if days == 1:
        time_limit = midnight
    else:
        time_limit = midnight - (days - 1) * 86400

    where_clauses = ["r.created_at >= ?"]
    params = [time_limit]

    # Dedup 过滤，确保移除 proxy 重复
    where_clauses.append(DEDUP_FILTER_SQL.replace("r.", "r.", 1).replace("AND NOT", "NOT"))

    if app_type and app_type != 'all':
        where_clauses.append("r.app_type = ?")
        params.append(app_type)

    if model and model != 'all':
        where_clauses.append("r.model = ?")
        params.append(model)

    if status and status != 'all':
        if status == 'success':
            where_clauses.append("r.status_code >= 200 AND r.status_code < 300")
        elif status == 'fail':
            where_clauses.append("(r.status_code < 200 OR r.status_code >= 300)")
        elif status == '429':
            where_clauses.append("r.status_code = 429")
        elif status == '500':
            where_clauses.append("r.status_code = 500")
        elif status == 'timeout':
            where_clauses.append("(r.status_code = 408 OR r.error_message LIKE '%timeout%' OR r.latency_ms > 30000)")

    if q:
        where_clauses.append("(r.model LIKE ? OR r.request_id LIKE ? OR r.error_message LIKE ? OR r.provider_id LIKE ?)")
        q_like = f"%{q}%"
        params.extend([q_like, q_like, q_like, q_like])

    where_sql = " AND ".join(where_clauses)

    count_sql = f"SELECT COUNT(*) FROM proxy_request_logs r WHERE {where_sql}"
    total = db.execute(count_sql, params).fetchone()[0]

    offset = (page - 1) * limit
    select_sql = f"""
        SELECT r.request_id, r.provider_id, r.app_type, r.model, r.request_model,
               r.input_tokens, r.output_tokens, r.cache_read_tokens, r.cache_creation_tokens,
               r.input_cost_usd, r.output_cost_usd, r.cache_read_cost_usd, r.cache_creation_cost_usd,
               r.total_cost_usd, r.latency_ms, r.first_token_ms, r.duration_ms, r.status_code,
               r.error_message, r.session_id, r.provider_type, r.is_streaming, r.created_at, r.data_source
        FROM proxy_request_logs r
        WHERE {where_sql}
        ORDER BY r.created_at DESC
        LIMIT ? OFFSET ?
    """
    query_params = params + [limit, offset]
    rows = db.execute(select_sql, query_params).fetchall()

    items = []
    for r in rows:
        items.append({
            "request_id": r["request_id"],
            "provider_id": r["provider_id"],
            "app_type": r["app_type"],
            "model": r["model"],
            "request_model": r["request_model"],
            "input_tokens": r["input_tokens"],
            "output_tokens": r["output_tokens"],
            "cache_read_tokens": r["cache_read_tokens"],
            "cache_creation_tokens": r["cache_creation_tokens"],
            "total_cost_usd": round(float(r["total_cost_usd"] or 0), 6),
            "latency_ms": r["latency_ms"],
            "duration_ms": r["duration_ms"],
            "status_code": r["status_code"],
            "error_message": r["error_message"],
            "session_id": r["session_id"],
            "created_at": r["created_at"],
            "data_source": r["data_source"]
        })

    pages = math.ceil(total / limit) if limit > 0 else 0

    return {
        "items": items,
        "total": total,
        "page": page,
        "limit": limit,
        "pages": pages
    }

def get_provider_stats(app_type=None, days=1):
    db = get_db()
    if not db:
        return []

    midnight = local_midnight_ts()
    if days == 1:
        time_limit = midnight
    else:
        time_limit = midnight - (days - 1) * 86400

    where_clauses = ["r.created_at >= ?"]
    params = [time_limit]
    where_clauses.append(DEDUP_FILTER_SQL.replace("AND NOT", "NOT"))

    if app_type and app_type != 'all':
        where_clauses.append("r.app_type = ?")
        params.append(app_type)

    where_sql = " AND ".join(where_clauses)

    sql = f"""
        SELECT r.provider_id, r.status_code, r.total_cost_usd, r.latency_ms,
               (r.input_tokens + r.output_tokens + r.cache_read_tokens + r.cache_creation_tokens) as total_tokens
        FROM proxy_request_logs r
        WHERE {where_sql}
    """
    rows = db.execute(sql, params).fetchall()

    providers = {}
    total_cost = 0.0

    for r in rows:
        pid = r["provider_id"] or "Unknown"
        if pid not in providers:
            providers[pid] = {
                "provider_id": pid,
                "request_count": 0,
                "success_count": 0,
                "total_tokens": 0,
                "total_cost": 0.0,
                "latencies": []
            }
        
        p_data = providers[pid]
        p_data["request_count"] += 1
        
        status = r["status_code"]
        if status and status >= 200 and status < 300:
            p_data["success_count"] += 1
            
        p_data["total_tokens"] += r["total_tokens"] or 0
        cost = float(r["total_cost_usd"] or 0)
        p_data["total_cost"] += cost
        total_cost += cost
        
        if r["latency_ms"] is not None:
            p_data["latencies"].append(r["latency_ms"])

    result = []
    for pid, p_data in providers.items():
        lats = p_data["latencies"]
        p50 = get_percentile(lats, 0.5)
        p95 = get_percentile(lats, 0.95)
        p99 = get_percentile(lats, 0.99)
        
        success_rate = round((p_data["success_count"] / p_data["request_count"] * 100), 1) if p_data["request_count"] > 0 else 0
        cost_percentage = round((p_data["total_cost"] / total_cost * 100), 1) if total_cost > 0 else 0
        cpm = round((p_data["total_cost"] / (p_data["total_tokens"] / 1000000.0)), 3) if p_data["total_tokens"] > 0 else 0.0
        
        result.append({
            "provider_id": pid,
            "request_count": p_data["request_count"],
            "total_tokens": p_data["total_tokens"],
            "total_cost_usd": round(p_data["total_cost"], 4),
            "cost_percentage": cost_percentage,
            "cost_per_million_tokens": cpm,
            "latency_p50": p50,
            "latency_p95": p95,
            "latency_p99": p99,
            "success_rate": success_rate
        })

    result.sort(key=lambda x: x["total_cost_usd"], reverse=True)
    return result

def get_model_stats(app_type=None, days=1):
    db = get_db()
    if not db:
        return []

    midnight = local_midnight_ts()
    if days == 1:
        time_limit = midnight
    else:
        time_limit = midnight - (days - 1) * 86400

    where_clauses = ["r.created_at >= ?"]
    params = [time_limit]
    where_clauses.append(DEDUP_FILTER_SQL.replace("AND NOT", "NOT"))

    if app_type and app_type != 'all':
        where_clauses.append("r.app_type = ?")
        params.append(app_type)

    where_sql = " AND ".join(where_clauses)

    sql = f"""
        SELECT r.model, r.status_code, r.total_cost_usd, r.latency_ms,
               r.input_tokens, r.output_tokens, r.cache_read_tokens, r.cache_creation_tokens
        FROM proxy_request_logs r
        WHERE {where_sql}
    """
    rows = db.execute(sql, params).fetchall()

    models = {}
    total_cost = 0.0

    for r in rows:
        m = r["model"] or "unknown"
        if m not in models:
            models[m] = {
                "model": m,
                "request_count": 0,
                "success_count": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_tokens": 0,
                "total_cost": 0.0,
                "latency_sum": 0.0,
                "latency_count": 0
            }
        
        m_data = models[m]
        m_data["request_count"] += 1
        
        status = r["status_code"]
        if status and status >= 200 and status < 300:
            m_data["success_count"] += 1
            
        m_data["input_tokens"] += r["input_tokens"] or 0
        m_data["output_tokens"] += r["output_tokens"] or 0
        m_data["cache_tokens"] += (r["cache_read_tokens"] or 0) + (r["cache_creation_tokens"] or 0)
        
        cost = float(r["total_cost_usd"] or 0)
        m_data["total_cost"] += cost
        total_cost += cost
        
        if r["latency_ms"] is not None:
            m_data["latency_sum"] += r["latency_ms"]
            m_data["latency_count"] += 1

    result = []
    for m, m_data in models.items():
        avg_latency = round((m_data["latency_sum"] / m_data["latency_count"] / 1000.0), 2) if m_data["latency_count"] > 0 else 0.0
        success_rate = round((m_data["success_count"] / m_data["request_count"] * 100), 1) if m_data["request_count"] > 0 else 0
        cost_percentage = round((m_data["total_cost"] / total_cost * 100), 1) if total_cost > 0 else 0
        cost_per_req = round((m_data["total_cost"] / m_data["request_count"]), 5) if m_data["request_count"] > 0 else 0.0
        io_ratio = round((m_data["input_tokens"] / m_data["output_tokens"]), 2) if m_data["output_tokens"] > 0 else 0.0
        total_tokens = m_data["input_tokens"] + m_data["output_tokens"] + m_data["cache_tokens"]
        
        result.append({
            "model": m,
            "request_count": m_data["request_count"],
            "total_tokens": total_tokens,
            "total_cost_usd": round(m_data["total_cost"], 4),
            "cost_percentage": cost_percentage,
            "cost_per_request": cost_per_req,
            "input_output_ratio": io_ratio,
            "avg_latency": avg_latency,
            "success_rate": success_rate
        })

    result.sort(key=lambda x: x["total_cost_usd"], reverse=True)
    return result

def get_insights(app_type=None, days=1, budget_limit=None):
    db = get_db()
    if not db:
        return {}

    midnight = local_midnight_ts()

    if budget_limit is not None:
        try:
            budget_limit = float(budget_limit)
        except ValueError:
            budget_limit = 10.0
    else:
        budget_limit = 10.0
        try:
            row = db.execute("SELECT value FROM settings WHERE key = 'budget_limit'").fetchone()
            if row:
                budget_limit = float(row[0])
        except Exception:
            pass

    today_params = [midnight]
    today_app_sql = ""
    if app_type and app_type != 'all':
        today_app_sql = " AND r.app_type = ?"
        today_params.append(app_type)
        
    today_cost_row = db.execute(f"""
        SELECT COALESCE(SUM(CAST(total_cost_usd AS REAL)), 0) as cost,
               COALESCE(SUM(CAST(cache_read_cost_usd AS REAL) + CAST(cache_creation_cost_usd AS REAL)), 0) as cache_cost,
               COUNT(*) as total_reqs,
               COUNT(CASE WHEN status_code >= 200 AND status_code < 300 THEN 1 END) as success_reqs,
               COALESCE(SUM(input_tokens), 0) as input_tokens,
               COALESCE(SUM(output_tokens), 0) as output_tokens,
               COALESCE(SUM(cache_read_tokens), 0) as cache_read_tokens,
               COALESCE(SUM(cache_creation_tokens), 0) as cache_creation_tokens
        FROM proxy_request_logs r
        WHERE r.created_at >= ? {DEDUP_FILTER_SQL} {today_app_sql}
    """, today_params).fetchone()

    today_cost = float(today_cost_row["cost"] or 0)
    today_cache_cost = float(today_cost_row["cache_cost"] or 0)
    total_reqs = today_cost_row["total_reqs"] or 0
    input_tokens = today_cost_row["input_tokens"] or 0
    cache_read_tokens = today_cost_row["cache_read_tokens"] or 0

    now_dt = datetime.now()
    hours_passed = now_dt.hour + now_dt.minute / 60.0 + now_dt.second / 3600.0
    if hours_passed > 0.5:
        predicted_cost = today_cost * (24.0 / hours_passed)
    else:
        predicted_cost = today_cost
    
    budget_remaining = max(0.0, budget_limit - today_cost)
    budget_usage_pct = min(100.0, round((today_cost / budget_limit * 100.0), 1)) if budget_limit > 0 else 0
    over_budget_risk = "高" if predicted_cost > budget_limit else "中" if predicted_cost > budget_limit * 0.8 else "低"

    now_ts = int(time.time())
    ts_offset = now_ts - midnight
    
    yesterday_start = midnight - 86400
    yesterday_end = yesterday_start + ts_offset
    
    yest_params = [yesterday_start, yesterday_end]
    yest_app_sql = ""
    if app_type and app_type != 'all':
        yest_app_sql = " AND r.app_type = ?"
        yest_params.append(app_type)
        
    yesterday_cost_row = db.execute(f"""
        SELECT COALESCE(SUM(CAST(total_cost_usd AS REAL)), 0) as cost
        FROM proxy_request_logs r
        WHERE r.created_at >= ? AND r.created_at <= ? {DEDUP_FILTER_SQL} {yest_app_sql}
    """, yest_params).fetchone()
    yesterday_cost = float(yesterday_cost_row["cost"] or 0)

    if yesterday_cost > 0:
        yesterday_change_pct = round(((today_cost - yesterday_cost) / yesterday_cost * 100.0), 1)
    else:
        yesterday_change_pct = 0.0

    last_week_start = midnight - 7 * 86400
    last_week_end = last_week_start + ts_offset
    
    lw_params = [last_week_start, last_week_end]
    lw_app_sql = ""
    if app_type and app_type != 'all':
        lw_app_sql = " AND r.app_type = ?"
        lw_params.append(app_type)
        
    last_week_cost_row = db.execute(f"""
        SELECT COALESCE(SUM(CAST(total_cost_usd AS REAL)), 0) as cost
        FROM proxy_request_logs r
        WHERE r.created_at >= ? AND r.created_at <= ? {DEDUP_FILTER_SQL} {lw_app_sql}
    """, lw_params).fetchone()
    last_week_cost = float(last_week_cost_row["cost"] or 0)

    if last_week_cost > 0:
        last_week_change_pct = round(((today_cost - last_week_cost) / last_week_cost * 100.0), 1)
    else:
        last_week_change_pct = 0.0

    opportunities = []

    model_sql = f"""
        SELECT r.model, SUM(CAST(total_cost_usd AS REAL)) as cost
        FROM proxy_request_logs r
        WHERE r.created_at >= ? {DEDUP_FILTER_SQL} {today_app_sql}
        GROUP BY r.model ORDER BY cost DESC
    """
    model_costs = db.execute(model_sql, today_params).fetchall()
    
    for row in model_costs:
        model = row["model"]
        cost = float(row["cost"] or 0)
        pct = (cost / today_cost * 100.0) if today_cost > 0 else 0
        
        is_expensive = any(x in model.lower() for x in ["gpt-4", "gpt-5", "claude-3-5", "sonnet"])
        if is_expensive and pct > 15.0:
            saved_pct = 79.0
            saved_val = round(cost * (saved_pct / 100.0), 2)
            opportunities.append({
                "type": "model_replacement",
                "opportunity": "高成本模型替换",
                "current_solution": model,
                "recommended_solution": "DeepSeek-V4-Pro",
                "saved_amount_usd": saved_val,
                "saved_percentage": saved_pct,
                "description": f"今日 {model} 消耗了 {round(pct, 1)}% 成本。建议替换为 DeepSeek-V4-Pro，预计节省 79% 成本（约 ${saved_val}）。",
                "action_type": "apply"
            })
            break

    is_additive_cache = app_type not in ['codex', 'gemini']
    total_input = (input_tokens + cache_read_tokens) if is_additive_cache else input_tokens
    hit_rate = (cache_read_tokens / total_input * 100.0) if total_input > 0 else 0.0
    if hit_rate < 85.0 and input_tokens > 100000:
        input_cost_row = db.execute(f"""
            SELECT COALESCE(SUM(CAST(input_cost_usd AS REAL) + CAST(cache_read_cost_usd AS REAL) + CAST(cache_creation_cost_usd AS REAL)), 0) as cost
            FROM proxy_request_logs r
            WHERE r.created_at >= ? {DEDUP_FILTER_SQL} {today_app_sql}
        """, today_params).fetchone()
        in_cost = float(input_cost_row["cost"] or 0)
        saved_val = round(in_cost * 0.16, 2)
        if saved_val > 0.05:
            opportunities.append({
                "type": "cache_optimization",
                "opportunity": "缓存策略优化",
                "current_solution": f"当前命中率 {round(hit_rate, 1)}%",
                "recommended_solution": "优化后预计 95.6%",
                "saved_amount_usd": saved_val,
                "saved_percentage": 16.0,
                "description": f"当前 Prompt 缓存命中率较低（{round(hit_rate, 1)}%）。建议优化 System Prompt 以保持前缀一致性，提升缓存命中率至 95% 以上，今日预计可额外节省 ${saved_val} 缓存成本。",
                "action_type": "view"
            })

    hour_sql = f"""
        SELECT (created_at / 3600) * 3600 as hour_ts, COUNT(*) as count
        FROM proxy_request_logs r
        WHERE r.created_at >= ? {DEDUP_FILTER_SQL} {today_app_sql}
        GROUP BY hour_ts ORDER BY count DESC LIMIT 1
    """
    peak_row = db.execute(hour_sql, today_params).fetchone()
    peak_hour_str = "08:00-09:00"
    peak_pct = 0.0
    if peak_row and total_reqs > 10:
        peak_count = peak_row["count"]
        peak_ts = peak_row["hour_ts"]
        peak_dt = datetime.fromtimestamp(peak_ts)
        peak_hour_str = f"{peak_dt.hour:02d}:00-{peak_dt.hour+1:02d}:00"
        peak_pct = round((peak_count / total_reqs * 100.0), 1)
        
        if peak_pct > 20.0:
            saved_val = round(today_cost * 0.08, 2)
            opportunities.append({
                "type": "peak_shaving",
                "opportunity": "请求时间分布优化",
                "current_solution": f"{peak_hour_str} 点高峰",
                "recommended_solution": "错峰使用建议",
                "saved_amount_usd": saved_val,
                "saved_percentage": 8.0,
                "description": f"今日在 {peak_hour_str} 出现请求高峰，该时段请求数占全天 {peak_pct}%，可能导致延迟升高。建议在此时间段实施轻量级任务限流或错峰发送，可降低延迟并减少超额 Token 突发成本。",
                "action_type": "view"
            })

    insights_cards = {
        "peak": {
            "title": "成本高峰",
            "time_range": peak_hour_str,
            "description": f"今日在 {peak_hour_str} 出现请求高峰，占今日总请求的 {peak_pct}%。主要来自 {app_type or 'Claude Code'} 频繁请求。",
            "highlight": f"消耗了 ${round(today_cost * 0.35, 2)}"
        },
        "cache": {
            "title": "缓存节省",
            "hit_rate": f"{round(hit_rate, 1)}%",
            "saved_tokens": f"{fmtTokens(cache_read_tokens)} Token",
            "saved_value": f"${round(today_cache_cost, 2)}"
        },
        "optim": {
            "title": "优化建议",
            "description": f"模型替换与缓存优化今日累计有 {len(opportunities)} 项改进机会。若全部实施：",
            "saved_percentage": "预计可节省 79% 成本" if len(opportunities) > 0 else "当前已是最优配置"
        }
    }

    return {
        "budget": {
            "limit": budget_limit,
            "today_cost": round(today_cost, 2),
            "predicted_cost": round(predicted_cost, 2),
            "remaining": round(budget_remaining, 2),
            "usage_percentage": budget_usage_pct,
            "risk": over_budget_risk
        },
        "cost_compare": {
            "yesterday_cost": round(yesterday_cost, 2),
            "yesterday_change_pct": yesterday_change_pct,
            "last_week_cost": round(last_week_cost, 2),
            "last_week_change_pct": last_week_change_pct
        },
        "opportunities": opportunities,
        "insights_cards": insights_cards
    }


# ── HTTP Server ────────────────────────────────────────────────────────────

class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass  # Suppress default logging to stderr

    def send_json(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path, content_type):
        try:
            with open(path, "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(body)
        except FileNotFoundError:
            self.send_json({"error": "Not found"}, 404)

    def get_query_params(self):
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query)
        return {k: v[0] for k, v in params.items()}, parsed.path

    def do_GET(self):
        params, path = self.get_query_params()

        # ── API Routes ──────────────────────────────────────────────────
        if path == "/api/health":
            if db_available():
                last_rollup = get_last_rollup()
                resp = {"ok": True, "db": "connected"}
                if last_rollup:
                    rollup_dt = datetime.strptime(last_rollup, "%Y-%m-%d")
                    days_stale = (datetime.now() - rollup_dt).days
                    if days_stale > 2:
                        resp["warning"] = f"last rollup: {last_rollup} ({days_stale}d ago)"
                self.send_json(resp)
            else:
                self.send_json({
                    "ok": True,
                    "db": "disconnected",
                    "error": f"Database not found at {DB_PATH}. Set CC_SWITCH_DB_PATH env var.",
                    "triedPath": DB_PATH
                })
            return

        # /api/tools — available before db_available() check
        # so non-proxy tools work even without cc-switch DB
        if path == "/api/tools":
            if HAVE_ADAPTERS:
                tools = get_available_tools()
            else:
                tools = [
                    {"tool_name": "claude", "display_name": "Claude", "data_source": "proxy", "available": db_available()},
                    {"tool_name": "codex", "display_name": "Codex", "data_source": "proxy", "available": db_available()},
                    {"tool_name": "gemini", "display_name": "Gemini", "data_source": "proxy", "available": db_available()},
                ]
            self.send_json(tools)
            return

        if not db_available():
            self.send_json({"error": "Database unavailable"}, 500)
            return

        app_type = params.get("app_type") or None
        days = int(params.get("days", "1"))

        # Determine if this request targets a non-proxy adapter tool
        adapter = None
        if HAVE_ADAPTERS and app_type and app_type not in PROXY_TOOLS and app_type != 'all':
            adapter = get_adapter(app_type)

        if path == "/api/summary":
            if adapter:
                entries = adapter.load_entries(days)
                data = adapter_aggregator.summarize(entries, days)
            else:
                key = f"summary:{app_type}:{days}"
                data = cached(key, lambda: get_summary(app_type, days))
            self.send_json(data)

        elif path == "/api/model-costs":
            if adapter:
                entries = adapter.load_entries(days)
                data = adapter_aggregator.model_costs(entries, days)
            else:
                key = f"model-costs:{app_type}:{days}"
                data = cached(key, lambda: get_model_costs(app_type, days))
            self.send_json(data)

        elif path == "/api/trends":
            if adapter:
                entries = adapter.load_entries(days)
                data = adapter_aggregator.trends(entries, days)
            else:
                interval = params.get("interval", "10m")
                date_start = params.get("date_start") or None
                date_end = params.get("date_end") or None
                key = f"trends:{app_type}:{days}:{interval}:{date_start}:{date_end}"
                data = cached(key, lambda: get_trends(app_type, days, interval, date_start, date_end))
            self.send_json(data)

        elif path == "/api/app-types":
            # Legacy endpoint — redirect to /api/tools behavior
            if HAVE_ADAPTERS:
                data = get_available_tools()
            else:
                key = "app-types"
                data = cached(key, get_app_types)
            self.send_json(data)

        elif path == "/api/logs":
            if adapter:
                log_entries = adapter.load_logs(days)
                if log_entries is None:
                    data = {"items": [], "total": 0, "page": 1, "limit": 10, "pages": 0,
                            "unsupported": True, "reason": "此工具暂不支持请求日志查看"}
                else:
                    total = len(log_entries)
                    pages = math.ceil(total / 10) if total > 0 else 0
                    data = {"items": log_entries[:10], "total": total, "page": 1, "limit": 10, "pages": pages}
            else:
                model = params.get("model") or "all"
                status = params.get("status") or "all"
                q = params.get("q") or None
                page = int(params.get("page", "1"))
                limit = int(params.get("limit", "10"))
                # 日志分页查询不加缓存，保证数据的即时性
                data = get_logs(app_type, model, status, q, days, page, limit)
            self.send_json(data)

        elif path == "/api/provider-stats":
            if adapter:
                entries = adapter.load_entries(days)
                data = adapter_aggregator.provider_stats(entries, adapter.tool_name, days)
            else:
                key = f"provider-stats:{app_type}:{days}"
                data = cached(key, lambda: get_provider_stats(app_type, days))
            self.send_json(data)

        elif path == "/api/model-stats":
            if adapter:
                entries = adapter.load_entries(days)
                data = adapter_aggregator.model_stats(entries, days)
            else:
                key = f"model-stats:{app_type}:{days}"
                data = cached(key, lambda: get_model_stats(app_type, days))
            self.send_json(data)

        elif path == "/api/insights":
            if adapter:
                data = {"unavailable": True,
                        "reason": "非代理工具暂无历史数据用于智能分析和预测"}
            else:
                budget_limit = params.get("budget_limit") or None
                key = f"insights:{app_type}:{days}:{budget_limit}"
                data = cached(key, lambda: get_insights(app_type, days, budget_limit))
            self.send_json(data)

        # ── Static Files ────────────────────────────────────────────────
        elif path == "/" or path == "":
            self.send_file("public/index.html", "text/html; charset=utf-8")
        elif path.startswith("/public/"):
            file_path = path[1:]  # Remove leading /
            ext = os.path.splitext(file_path)[1]
            mime_map = {
                ".html": "text/html; charset=utf-8",
                ".js": "application/javascript",
                ".css": "text/css",
                ".svg": "image/svg+xml",
                ".png": "image/png",
            }
            self.send_file(file_path, mime_map.get(ext, "application/octet-stream"))
        else:
            self.send_json({"error": "Not found"}, 404)

def main():
    print(f"CC Usage Monitor starting...")
    print(f"  Port: {PORT}")
    print(f"  DB:   {DB_PATH}")

    db = get_db()
    if db:
        last = get_last_rollup()
        print(f"  DB:   connected (last rollup: {last or 'N/A'})")
    else:
        print(f"  DB:   NOT FOUND at {DB_PATH}")
        print(f"  Set CC_SWITCH_DB_PATH env var if cc-switch DB is elsewhere.")

    server = HTTPServer(("127.0.0.1", PORT), Handler)

    def shutdown(sig, frame):
        print("\nShutting down...")
        close_db()
        server.shutdown()
        sys.exit(0)

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    print(f"  Listening on http://localhost:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        shutdown(None, None)

if __name__ == "__main__":
    main()
