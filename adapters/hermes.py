"""
Hermes adapter — reads usage data from Hermes agent's SQLite state database.

Data source: ~/.hermes/state.db (SQLite)

Table: sessions
Key columns:
- id, model, billing_provider
- started_at (REAL — Unix epoch with fractional seconds)
- input_tokens, output_tokens, cache_read_tokens, cache_write_tokens
- reasoning_tokens, estimated_cost_usd, actual_cost_usd

References: ccusage rust/crates/ccusage/src/adapter/hermes/{loader,parser,paths}.rs
"""

import os
import sqlite3
from datetime import datetime, timezone

from adapters.base import BaseAdapter
from adapters.pricing import calculate_cost

HERMES_HOME = os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes"))
HERMES_DB = os.path.join(HERMES_HOME, "state.db")


class HermesAdapter(BaseAdapter):
    tool_name = "hermes"
    display_name = "Hermes"

    def detect(self) -> bool:
        """Check if hermes state.db exists."""
        return os.path.isfile(HERMES_DB)

    def load_entries(self, days: int = 1) -> list[dict]:
        entries = []
        if not os.path.isfile(HERMES_DB):
            return entries

        try:
            conn = sqlite3.connect(f"file:{HERMES_DB}?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            rows = conn.execute("""
                SELECT id, model, billing_provider, started_at,
                       input_tokens, output_tokens,
                       cache_read_tokens, cache_write_tokens,
                       reasoning_tokens,
                       estimated_cost_usd, actual_cost_usd
                FROM sessions
                WHERE model IS NOT NULL AND TRIM(model) != ''
            """).fetchall()
            conn.close()
        except Exception:
            return entries

        for row in rows:
            entry = self._parse_row(dict(row))
            if entry:
                entries.append(entry)

        # Filter by date
        cutoff = self._cutoff_date_str(days)
        return [e for e in entries if e.get("date", "") >= cutoff]

    def load_logs(self, days: int = 1) -> list[dict] | None:
        entries = self.load_entries(days)
        logs = []
        for e in entries:
            tokens = e.get("tokens", {})
            logs.append({
                "timestamp": e.get("date", ""),
                "model": e.get("model", "unknown"),
                "input_tokens": tokens.get("input", 0),
                "output_tokens": tokens.get("output", 0),
                "cache_read_tokens": tokens.get("cache_read", 0),
                "cache_creation_tokens": tokens.get("cache_create", 0),
                "total_cost_usd": e.get("cost_usd", 0),
                "tool_name": self.tool_name,
            })
        return logs

    # ── Private ──────────────────────────────────────────────────────────

    def _parse_row(self, row: dict) -> dict | None:
        """Parse a sessions table row into a unified entry."""
        model = (row.get("model") or "").strip()
        if not model:
            return None

        # Tokens (ccusage parser.rs:33-37)
        input_t = _read_u64(row.get("input_tokens"))
        output_t = _read_u64(row.get("output_tokens"))
        cache_read = _read_u64(row.get("cache_read_tokens"))
        cache_create = _read_u64(row.get("cache_write_tokens"))
        reasoning_t = _read_u64(row.get("reasoning_tokens"))

        # Skip zero-token entries (ccusage parser.rs:41-48)
        if input_t == 0 and output_t == 0 and cache_read == 0 and cache_create == 0 and reasoning_t == 0:
            # Check if there's a cost to salvage
            cost = _read_f64(row.get("actual_cost_usd")) or _read_f64(row.get("estimated_cost_usd"))
            if cost is None or cost == 0.0:
                return None

        # Cost: actual_cost preferred, fallback to estimated (ccusage parser.rs:38-40)
        cost_usd = _read_f64(row.get("actual_cost_usd"))
        if cost_usd is None:
            cost_usd = _read_f64(row.get("estimated_cost_usd"))
        if cost_usd is None:
            cost_usd = calculate_cost(model, input_t, output_t, cache_read, cache_create)

        # Timestamp: started_at is REAL Unix epoch with fractional seconds
        started_at = row.get("started_at")
        if started_at is not None:
            ts = float(started_at)
            date = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
        else:
            date = datetime.now().strftime("%Y-%m-%d")

        # Reasoning tokens are added to output for cost calculation (ccusage convention)
        effective_output = output_t + reasoning_t

        return {
            "date": date,
            "model": model,
            "tokens": {
                "input": input_t,
                "output": effective_output,  # reasoning tokens augment output
                "cache_read": cache_read,
                "cache_create": cache_create,
            },
            "cost_usd": round(cost_usd, 8),
            "request_count": 1,
            "tool_name": self.tool_name,
        }

    @staticmethod
    def _cutoff_date_str(days: int) -> str:
        now = datetime.now()
        midnight = datetime(now.year, now.month, now.day)
        from datetime import timedelta
        start = midnight - timedelta(days=days - 1)
        return start.strftime("%Y-%m-%d")


def _read_u64(val) -> int:
    """Read an unsigned integer from a nullable SQLite column."""
    if val is None:
        return 0
    try:
        v = int(val)
        return v if v > 0 else 0
    except (ValueError, TypeError):
        try:
            v = float(val)
            if v > 0 and v == v:  # exclude NaN
                return int(v)
        except (ValueError, TypeError):
            pass
    return 0


def _read_f64(val) -> float | None:
    """Read a float from a nullable SQLite column."""
    if val is None:
        return None
    try:
        v = float(val)
        if v == v:  # exclude NaN
            return v
    except (ValueError, TypeError):
        pass
    return None
