"""
Base adapter interface for terminal tool data sources.

Each adapter is responsible for:
1. detect()  — Check if the tool has local data available
2. load_entries(days) — Load raw usage entries from local log files
3. load_logs(days)   — (Optional) Load per-request log entries

The centralized aggregator (aggregator.py) handles all summarization.
"""

from typing import Optional


class BaseAdapter:
    """Abstract base for terminal tool adapters."""

    tool_name: str = ""       # e.g. "opencode", "amp"
    display_name: str = ""    # e.g. "OpenCode", "Amp"

    def detect(self) -> bool:
        """Return True if the tool's data directory exists and has usable data."""
        raise NotImplementedError

    def load_entries(self, days: int = 1) -> list[dict]:
        """Load raw usage entries for date filtering and aggregation.

        Returns a list of dicts, each with:
            { date, model, tokens: {input, output, cache_read, cache_create},
              cost_usd, request_count, tool_name }
        """
        raise NotImplementedError

    def load_logs(self, days: int = 1) -> Optional[list[dict]]:
        """Load per-request log entries (optional).

        Returns None if not supported; otherwise list of:
            { timestamp, model, tokens: {...}, cost_usd, tool_name }
        """
        return None
