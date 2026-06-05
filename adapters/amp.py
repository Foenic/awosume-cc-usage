"""
AMP adapter — reads usage data from AMP's thread JSON files.

Data format: ~/.local/share/amp/threads/*.json (individual JSON files, NOT JSONL)

Each thread file has:
- id: thread identifier
- messages: array of message objects (role="assistant" has usage data)
- usageLedger.events (optional, preferred): array of cost/token events

Dual parsing (ccusage parser.rs:12-44):
1. Ledger path (preferred): usageLedger.events → parsed via _parse_ledger_events()
2. Messages path (fallback): messages array → parsed via _parse_messages()

References: ccusage rust/crates/ccusage/src/adapter/amp/{loader,parser,paths}.rs
"""

import json
import os
from datetime import datetime, timezone

from adapters.base import BaseAdapter
from adapters.pricing import calculate_cost

AMP_BASE = os.path.expanduser("~/.local/share/amp")
AMP_THREADS_DIR = os.path.join(AMP_BASE, "threads")

# Environment variable override (like ccusage AMP_DATA_DIR)
AMP_DATA_DIR_ENV = os.environ.get("AMP_DATA_DIR", "")


class AmpAdapter(BaseAdapter):
    tool_name = "amp"
    display_name = "Amp"

    def detect(self) -> bool:
        """Check if AMP threads directory exists and has JSON files."""
        for threads_dir in self._get_threads_dirs():
            if not os.path.isdir(threads_dir):
                continue
            for fname in os.listdir(threads_dir):
                if fname.endswith(".json"):
                    return True
        return False

    def load_entries(self, days: int = 1) -> list[dict]:
        entries = []

        for threads_dir in self._get_threads_dirs():
            if not os.path.isdir(threads_dir):
                continue
            for fname in sorted(os.listdir(threads_dir)):
                if not fname.endswith(".json"):
                    continue
                fpath = os.path.join(threads_dir, fname)
                try:
                    with open(fpath, "r") as f:
                        data = json.load(f)
                except (json.JSONDecodeError, IOError):
                    continue

                thread_entries = self._parse_thread(data)
                entries.extend(thread_entries)

        # Sort by date
        entries.sort(key=lambda e: e.get("date", ""))

        # Filter by days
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

    def _get_threads_dirs(self) -> list[str]:
        """Get AMP threads directories (supports env var override)."""
        dirs = []
        if AMP_DATA_DIR_ENV:
            for raw in AMP_DATA_DIR_ENV.split(","):
                raw = raw.strip()
                if raw:
                    dirs.append(os.path.join(raw, "threads"))
        else:
            dirs.append(AMP_THREADS_DIR)
            # Additional path mentioned in ccusage paths.rs
            alt = os.path.join(AMP_BASE, "threads")
            if alt != AMP_THREADS_DIR:
                dirs.append(alt)
        return dirs

    def _parse_thread(self, data: dict) -> list[dict]:
        """Parse a thread JSON file, trying ledger path first, then messages."""
        thread_id = data.get("id", "")
        if not thread_id:
            return []

        # Build cache token lookup from messages
        cache_tokens_lookup = self._build_cache_lookup(data.get("messages"))

        # Path 1: Ledger events (preferred)
        ledger = data.get("usageLedger") or {}
        events = (ledger.get("events") or [])
        if isinstance(events, list) and events:
            return self._parse_ledger_events(events, cache_tokens_lookup, thread_id)

        # Path 2: Messages (fallback)
        return self._parse_messages(data.get("messages"), thread_id)

    def _parse_ledger_events(self, events: list, cache_lookup: dict,
                             thread_id: str) -> list[dict]:
        """Parse usageLedger.events into entries.

        Each event (ccusage parser.rs:46-141):
        - id: event id
        - timestamp: ISO 8601 string
        - model: model name
        - tokens.input / tokens.output / tokens.total
        - toMessageId: links to message for cache token lookup
        """
        entries = []
        for event in events:
            if not isinstance(event, dict):
                continue

            timestamp_str = event.get("timestamp", "")
            model = event.get("model", "")
            tokens_obj = event.get("tokens") or {}

            if not timestamp_str or not model or not tokens_obj:
                continue

            date = self._parse_timestamp(timestamp_str)
            if not date:
                continue

            input_t = int(tokens_obj.get("input", 0) or 0)
            output_t = int(tokens_obj.get("output", 0) or 0)
            total_t = int(tokens_obj.get("total", 0) or 0)

            # Apply total token fallback: if parts missing, use total as output
            if input_t == 0 and output_t == 0 and total_t > 0:
                output_t = total_t

            if input_t == 0 and output_t == 0:
                continue

            # Cache tokens from message lookup
            to_msg_id = event.get("toMessageId")
            cache_create, cache_read = (0, 0)
            if isinstance(to_msg_id, (int, float)):
                cache_create, cache_read = cache_lookup.get(int(to_msg_id), (0, 0))

            cost_usd = calculate_cost(model, input_t, output_t, cache_read, cache_create)

            entries.append({
                "date": date,
                "model": model,
                "tokens": {
                    "input": input_t,
                    "output": output_t,
                    "cache_read": cache_read,
                    "cache_create": cache_create,
                },
                "cost_usd": round(cost_usd, 8),
                "request_count": 1,
                "tool_name": self.tool_name,
            })
        return entries

    def _parse_messages(self, messages, thread_id: str) -> list[dict]:
        """Parse messages array (fallback path when no ledger).

        Each assistant message (ccusage parser.rs:145-251):
        - role: "assistant"
        - usage.model: model name
        - usage.inputTokens / outputTokens / cacheCreationInputTokens / cacheReadInputTokens
        - usage.totalTokens (fallback)
        - usage.timestamp: ISO 8601
        - messageId: for dedup
        """
        entries = []
        if not isinstance(messages, list):
            return entries

        for msg in messages:
            if not isinstance(msg, dict):
                continue
            if msg.get("role") != "assistant":
                continue

            usage = msg.get("usage") or {}
            if not usage:
                continue

            timestamp_str = (
                usage.get("timestamp") or msg.get("timestamp") or ""
            )
            model = usage.get("model") or msg.get("model") or ""
            if not timestamp_str or not model:
                continue

            date = self._parse_timestamp(timestamp_str)
            if not date:
                continue

            input_t = int(usage.get("inputTokens", 0) or 0)
            output_t = int(usage.get("outputTokens", 0) or 0)
            cache_create = int(usage.get("cacheCreationInputTokens", 0) or 0)
            cache_read = int(usage.get("cacheReadInputTokens", 0) or 0)
            total_t = int(usage.get("totalTokens", 0) or 0)

            if input_t == 0 and output_t == 0 and total_t > 0:
                output_t = total_t

            if input_t == 0 and output_t == 0 and cache_create == 0 and cache_read == 0:
                continue

            cost_usd = calculate_cost(model, input_t, output_t, cache_read, cache_create)

            entries.append({
                "date": date,
                "model": model,
                "tokens": {
                    "input": input_t,
                    "output": output_t,
                    "cache_read": cache_read,
                    "cache_create": cache_create,
                },
                "cost_usd": round(cost_usd, 8),
                "request_count": 1,
                "tool_name": self.tool_name,
            })
        return entries

    def _build_cache_lookup(self, messages) -> dict[int, tuple[int, int]]:
        """Build messageId → (cacheCreationInputTokens, cacheReadInputTokens) map.

        ccusage parser.rs:254-276
        """
        lookup = {}
        if not isinstance(messages, list):
            return lookup

        for msg in messages:
            if not isinstance(msg, dict):
                continue
            if msg.get("role") != "assistant":
                continue
            msg_id = msg.get("messageId")
            if msg_id is None:
                continue
            usage = msg.get("usage") or {}
            cache_create = int(usage.get("cacheCreationInputTokens", 0) or 0)
            cache_read = int(usage.get("cacheReadInputTokens", 0) or 0)
            lookup[int(msg_id)] = (cache_create, cache_read)

        return lookup

    @staticmethod
    def _parse_timestamp(ts: str) -> str | None:
        """Parse ISO 8601 timestamp to YYYY-MM-DD date string."""
        if not ts:
            return None
        try:
            # Try ISO 8601: "2026-01-19T11:42:10.652Z"
            ts_clean = ts.replace("Z", "+00:00")
            dt = datetime.fromisoformat(ts_clean)
            return dt.strftime("%Y-%m-%d")
        except (ValueError, TypeError):
            pass
        try:
            # Try Unix millis
            ms = int(ts)
            dt = datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)
            return dt.strftime("%Y-%m-%d")
        except (ValueError, TypeError):
            return None

    @staticmethod
    def _cutoff_date_str(days: int) -> str:
        now = datetime.now()
        midnight = datetime(now.year, now.month, now.day)
        from datetime import timedelta
        start = midnight - timedelta(days=days - 1)
        return start.strftime("%Y-%m-%d")
