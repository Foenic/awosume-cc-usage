"""
Centralized aggregation functions for adapter entries.

Functions mirror the existing server.py API response formats
so adapter data integrates seamlessly with the dashboard.
"""

from collections import defaultdict
from datetime import datetime


def summarize(entries: list[dict], days: int = 1) -> dict:
    """Aggregate entries into summary format matching get_summary().

    Returns: { totalCost, cacheCost, successRate, totalRequests,
               inputTokens, outputTokens, cacheReadTokens, cacheCreationTokens, totalTokens }
    """
    total_cost = 0.0
    total_req = 0
    input_t = 0
    output_t = 0
    cache_read_t = 0
    cache_create_t = 0

    cutoff_date = _cutoff_date_str(days)

    for e in entries:
        if e.get("date", "") < cutoff_date:
            continue
        total_cost += float(e.get("cost_usd", 0) or 0)
        total_req += int(e.get("request_count", 1) or 1)
        tokens = e.get("tokens", {})
        input_t += int(tokens.get("input", 0) or 0)
        output_t += int(tokens.get("output", 0) or 0)
        cache_read_t += int(tokens.get("cache_read", 0) or 0)
        cache_create_t += int(tokens.get("cache_create", 0) or 0)

    total_tokens = input_t + output_t + cache_read_t + cache_create_t
    success_rate = 100.0  # Non-proxy tools don't track HTTP status codes

    return {
        "totalCost": round(total_cost, 4),
        "cacheCost": None,  # Non-proxy tools: no cache cost breakdown available
        "successRate": success_rate,
        "totalRequests": total_req,
        "inputTokens": input_t,
        "outputTokens": output_t,
        "cacheReadTokens": cache_read_t,
        "cacheCreationTokens": cache_create_t,
        "totalTokens": total_tokens,
    }


def model_costs(entries: list[dict], days: int = 1) -> list[dict]:
    """Aggregate entries by model, matching get_model_costs().

    Returns: [{ model, cost, percentage }]
    """
    model_totals = defaultdict(float)
    cutoff_date = _cutoff_date_str(days)

    for e in entries:
        if e.get("date", "") < cutoff_date:
            continue
        model = e.get("model", "unknown")
        model_totals[model] += float(e.get("cost_usd", 0) or 0)

    total = sum(model_totals.values())
    result = []
    for model, cost in sorted(model_totals.items(), key=lambda x: x[1], reverse=True):
        result.append({
            "model": model,
            "cost": round(cost, 4),
            "percentage": round((cost / total * 100), 1) if total > 0 else 0,
        })
    return result


def trends(entries: list[dict], days: int = 1) -> list[dict]:
    """Aggregate entries by day, matching get_trends() format.

    Returns: [{ ts, cost, tokens: {total, input, output, cacheRead, cacheCreate} }]
    """
    day_buckets = defaultdict(lambda: {
        "cost": 0.0,
        "input": 0, "output": 0, "cache_read": 0, "cache_create": 0,
    })
    cutoff_date = _cutoff_date_str(days)

    for e in entries:
        date = e.get("date", "")
        if date < cutoff_date:
            continue
        bucket = day_buckets[date]
        bucket["cost"] += float(e.get("cost_usd", 0) or 0)
        tokens = e.get("tokens", {})
        bucket["input"] += int(tokens.get("input", 0) or 0)
        bucket["output"] += int(tokens.get("output", 0) or 0)
        bucket["cache_read"] += int(tokens.get("cache_read", 0) or 0)
        bucket["cache_create"] += int(tokens.get("cache_create", 0) or 0)

    result = []
    for date in sorted(day_buckets.keys()):
        b = day_buckets[date]
        ts = int(datetime.strptime(date, "%Y-%m-%d").timestamp())
        total_t = b["input"] + b["output"] + b["cache_read"] + b["cache_create"]
        result.append({
            "ts": ts,
            "cost": round(b["cost"], 4),
            "tokens": {
                "total": total_t,
                "input": b["input"],
                "output": b["output"],
                "cacheRead": b["cache_read"],
                "cacheCreate": b["cache_create"],
            },
        })
    return result


def model_stats(entries: list[dict], days: int = 1) -> list[dict]:
    """Aggregate entries into model stats format matching get_model_stats().

    Returns: [{ model, request_count, total_tokens, total_cost_usd,
                cost_percentage, cost_per_request, input_output_ratio,
                avg_latency, success_rate }]
    """
    model_data = defaultdict(lambda: {
        "request_count": 0, "total_cost": 0.0,
        "input_tokens": 0, "output_tokens": 0, "cache_tokens": 0,
    })
    cutoff_date = _cutoff_date_str(days)
    total_cost_all = 0.0

    for e in entries:
        if e.get("date", "") < cutoff_date:
            continue
        model = e.get("model", "unknown")
        m = model_data[model]
        m["request_count"] += int(e.get("request_count", 1) or 1)
        cost = float(e.get("cost_usd", 0) or 0)
        m["total_cost"] += cost
        total_cost_all += cost
        tokens = e.get("tokens", {})
        m["input_tokens"] += int(tokens.get("input", 0) or 0)
        m["output_tokens"] += int(tokens.get("output", 0) or 0)
        m["cache_tokens"] += (int(tokens.get("cache_read", 0) or 0) +
                              int(tokens.get("cache_create", 0) or 0))

    result = []
    for model, m in sorted(model_data.items(),
                           key=lambda x: x[1]["total_cost"], reverse=True):
        rc = m["request_count"]
        total_tokens = m["input_tokens"] + m["output_tokens"] + m["cache_tokens"]
        result.append({
            "model": model,
            "request_count": rc,
            "total_tokens": total_tokens,
            "total_cost_usd": round(m["total_cost"], 4),
            "cost_percentage": round(
                (m["total_cost"] / total_cost_all * 100), 1
            ) if total_cost_all > 0 else 0,
            "cost_per_request": round((m["total_cost"] / rc), 5) if rc > 0 else 0.0,
            "input_output_ratio": round(
                (m["input_tokens"] / m["output_tokens"]), 2
            ) if m["output_tokens"] > 0 else 0.0,
            "avg_latency": 0.0,  # Non-proxy tools don't have latency data
            "success_rate": 100.0,
        })
    return result


def provider_stats(entries: list[dict], tool_name: str, days: int = 1) -> list[dict]:
    """Build provider stats from entries (non-proxy tools use tool_name as provider_id).

    Returns: [{ provider_id, request_count, total_tokens, total_cost_usd,
                cost_percentage, cost_per_million_tokens, latency_p50/p95/p99,
                success_rate }]
    """
    total_cost = 0.0
    total_tokens = 0
    request_count = 0

    cutoff_date = _cutoff_date_str(days)

    for e in entries:
        if e.get("date", "") < cutoff_date:
            continue
        total_cost += float(e.get("cost_usd", 0) or 0)
        tokens = e.get("tokens", {})
        total_tokens += (int(tokens.get("input", 0) or 0) +
                         int(tokens.get("output", 0) or 0) +
                         int(tokens.get("cache_read", 0) or 0) +
                         int(tokens.get("cache_create", 0) or 0))
        request_count += int(e.get("request_count", 1) or 1)

    cpm = round((total_cost / (total_tokens / 1000000.0)), 3) if total_tokens > 0 else 0.0

    return [{
        "provider_id": tool_name,
        "request_count": request_count,
        "total_tokens": total_tokens,
        "total_cost_usd": round(total_cost, 4),
        "cost_percentage": 100.0,  # Single "provider" for non-proxy tool
        "cost_per_million_tokens": cpm,
        "latency_p50": 0.0,
        "latency_p95": 0.0,
        "latency_p99": 0.0,
        "success_rate": 100.0,
    }]


def _cutoff_date_str(days: int) -> str:
    """Return YYYY-MM-DD for 'days' ago at local midnight."""
    from datetime import datetime
    now = datetime.now()
    midnight = datetime(now.year, now.month, now.day)
    from datetime import timedelta
    start = midnight - timedelta(days=days - 1)
    return start.strftime("%Y-%m-%d")
