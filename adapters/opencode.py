"""
OpenCode adapter — reads usage data from OpenCode's SQLite database and JSON files.

Data sources (in priority order):
1. ~/.local/share/opencode/opencode.db (primary SQLite)
2. ~/.local/share/opencode/opencode-*.db (channel DB fallback)
3. ~/.local/share/opencode/storage/message/*.json (supplementary JSON)

References: ccusage rust/crates/ccusage/src/adapter/opencode/{loader,parser,paths}.rs
"""

import json
import os
import sqlite3
from datetime import datetime, timezone

from adapters.base import BaseAdapter
from adapters.pricing import calculate_cost

OPENCODE_BASE = os.path.expanduser("~/.local/share/opencode")


class OpenCodeAdapter(BaseAdapter):
    tool_name = "opencode"
    display_name = "OpenCode"

    def detect(self) -> bool:
        """Check for opencode.db or channel DB existence."""
        if not os.path.isdir(OPENCODE_BASE):
            return False
        for db_path in self._find_dbs():
            if os.path.isfile(db_path):
                return True
        # Check for JSON message files
        msg_dir = os.path.join(OPENCODE_BASE, "storage", "message")
        if os.path.isdir(msg_dir):
            for f in os.listdir(msg_dir):
                if f.endswith(".json"):
                    return True
        return False

    def load_entries(self, days: int = 1) -> list[dict]:
        entries = []
        seen_ids: set[str] = set()

        # Phase 1: Load from SQLite databases (priority)
        for db_path in self._find_dbs():
            if not os.path.isfile(db_path):
                continue
            try:
                conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
                conn.row_factory = sqlite3.Row
                # Actual schema: SELECT id, session_id, data FROM message
                rows = conn.execute(
                    "SELECT id, session_id, data FROM message"
                ).fetchall()
                conn.close()
            except Exception:
                continue

            for row in rows:
                msg_id = row["id"]
                if msg_id in seen_ids:
                    continue
                seen_ids.add(msg_id)

                try:
                    data = json.loads(row["data"])
                except (json.JSONDecodeError, TypeError):
                    continue

                entry = self._parse_message(data, msg_id)
                if entry:
                    entries.append(entry)

        # Phase 2: Load from JSON message files (supplementary, skip dupes)
        msg_dir = os.path.join(OPENCODE_BASE, "storage", "message")
        if os.path.isdir(msg_dir):
            for fname in sorted(os.listdir(msg_dir)):
                if not fname.endswith(".json"):
                    continue
                fpath = os.path.join(msg_dir, fname)
                try:
                    with open(fpath, "r") as f:
                        data = json.load(f)
                except (json.JSONDecodeError, IOError):
                    continue
                msg_id = data.get("id", "")
                if not msg_id or msg_id in seen_ids:
                    continue
                seen_ids.add(msg_id)
                entry = self._parse_message(data, msg_id)
                if entry:
                    entries.append(entry)

        # Filter by date
        cutoff = self._cutoff_date_str(days)
        return [e for e in entries if e.get("date", "") >= cutoff]

    def load_logs(self, days: int = 1) -> list[dict] | None:
        """Return entries as log-style records."""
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

    def _find_dbs(self) -> list[str]:
        """Find opencode.db and any channel DBs (*.db pattern excluding -shm/-wal)."""
        dbs = []
        if not os.path.isdir(OPENCODE_BASE):
            return dbs

        # Primary: opencode.db
        primary = os.path.join(OPENCODE_BASE, "opencode.db")
        if os.path.isfile(primary):
            dbs.append(primary)

        # Channel DBs: opencode-*.db (e.g., opencode-beta.db)
        import glob
        for path in sorted(glob.glob(os.path.join(OPENCODE_BASE, "opencode-*.db"))):
            # Skip WAL/SHM files
            if path.endswith(("-wal", "-shm")):
                continue
            if os.path.isfile(path) and path not in dbs:
                dbs.append(path)

        return dbs

    def _parse_message(self, data: dict, msg_id: str) -> dict | None:
        """Parse a single message JSON into a unified entry dict.

        Fields (ccusage parser.rs:20-45):
        - tokens.input / tokens.output
        - tokens.cache.read / tokens.cache.write
        - cost (USD float)
        - modelID
        - providerID
        - time.created (Unix millis)
        """
        tokens_obj = data.get("tokens")
        if not tokens_obj:
            return None

        input_t = int(tokens_obj.get("input", 0) or 0)
        output_t = int(tokens_obj.get("output", 0) or 0)
        cache_read = int((tokens_obj.get("cache") or {}).get("read", 0) or 0)
        cache_create = int((tokens_obj.get("cache") or {}).get("write", 0) or 0)

        if input_t == 0 and output_t == 0 and cache_read == 0 and cache_create == 0:
            return None

        model = data.get("modelID", "unknown") or "unknown"
        model = self._normalize_model(model)

        # Cost: prefer entry cost, else compute from pricing
        cost_usd = data.get("cost")
        if cost_usd is None:
            cost_usd = calculate_cost(model, input_t, output_t, cache_read, cache_create)
        else:
            cost_usd = float(cost_usd)

        # Timestamp: time.created (Unix millis)
        time_obj = data.get("time") or {}
        created_ms = time_obj.get("created")
        if created_ms:
            timestamp = int(created_ms) / 1000.0
            date = datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime("%Y-%m-%d")
        else:
            date = datetime.now().strftime("%Y-%m-%d")

        return {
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
        }

    def _normalize_model(self, model: str) -> str:
        """Normalize model names to canonical form (ccusage parser.rs:152-183)."""
        # OpenCode-specific aliases
        aliases = {
            "gemini-3-pro-high": "gemini-2.5-pro-preview",
            "gemini-2.5-pro": "gemini-2.5-pro-preview",
        }
        if model in aliases:
            return aliases[model]

        # Strip provider prefix if present: "anthropic/claude-sonnet-4-..."
        if "/" in model:
            model = model.split("/", 1)[1]

        return model

    @staticmethod
    def _cutoff_date_str(days: int) -> str:
        now = datetime.now()
        midnight = datetime(now.year, now.month, now.day)
        from datetime import timedelta
        start = midnight - timedelta(days=days - 1)
        return start.strftime("%Y-%m-%d")
