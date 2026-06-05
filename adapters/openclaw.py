"""
OpenClaw adapter — reads usage data from OpenClaw's JSONL session files.

Data source: ~/.openclaw/agents/*/sessions/*.jsonl (also ~/.clawdbot, ~/.moltbot, ~/.moldbot)

JSONL format:
- Each line is a JSON event
- model_change events: {"type":"model_change","provider":"...","modelId":"..."}
  → tracks current model context
- message events: {"type":"message","message":{"role":"assistant","usage":{...},"timestamp":...}}
  → usage.input, usage.output, usage.cacheRead, usage.cacheWrite, usage.cost.total

References: ccusage rust/crates/ccusage/src/adapter/openclaw/{loader,parser,paths}.rs
"""

import json
import os
from datetime import datetime, timezone

from adapters.base import BaseAdapter
from adapters.pricing import calculate_cost

OPENCLAW_BASE = os.path.expanduser("~/.openclaw")
# Alternative names for the same tool
OPENCLAW_ALIASES = [
    os.path.expanduser("~/.clawdbot"),
    os.path.expanduser("~/.moltbot"),
    os.path.expanduser("~/.moldbot"),
]


class OpenClawAdapter(BaseAdapter):
    tool_name = "openclaw"
    display_name = "OpenClaw"

    def detect(self) -> bool:
        """Check if any openclaw variant directory exists."""
        for root in self._get_roots():
            agents_dir = os.path.join(root, "agents")
            if not os.path.isdir(agents_dir):
                continue
            # Check for any session JSONL files
            for item in os.listdir(agents_dir):
                sessions_dir = os.path.join(agents_dir, item, "sessions")
                if os.path.isdir(sessions_dir):
                    for f in os.listdir(sessions_dir):
                        if self._is_session_file(f):
                            return True
        return False

    def load_entries(self, days: int = 1) -> list[dict]:
        entries = []
        seen_ids: set[str] = set()

        for root in self._get_roots():
            agents_dir = os.path.join(root, "agents")
            if not os.path.isdir(agents_dir):
                continue

            for agent_name in os.listdir(agents_dir):
                sessions_dir = os.path.join(agents_dir, agent_name, "sessions")
                if not os.path.isdir(sessions_dir):
                    continue

                for fname in sorted(os.listdir(sessions_dir)):
                    if not self._is_session_file(fname):
                        continue
                    fpath = os.path.join(sessions_dir, fname)

                    file_entries = self._parse_session_file(fpath, seen_ids)
                    entries.extend(file_entries)

        entries.sort(key=lambda e: e.get("date", ""))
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

    @staticmethod
    def _get_roots() -> list[str]:
        """Get all possible openclaw data directories."""
        roots = [OPENCLAW_BASE] + OPENCLAW_ALIASES
        return [r for r in roots if os.path.isdir(r)]

    @staticmethod
    def _is_session_file(name: str) -> bool:
        """Check if filename matches openclaw session file patterns.

        ccusage paths.rs:75-83:
        - *.jsonl
        - *.jsonl.deleted.*
        - *.jsonl.reset.*
        """
        if ".jsonl" not in name:
            return False
        return True  # Accept all .jsonl* variants

    def _parse_session_file(self, path: str, seen_ids: set[str]) -> list[dict]:
        """Parse a single JSONL session file.

        ccusage parser.rs:31-80
        """
        entries = []
        current_model = None
        current_provider = None

        try:
            with open(path, "r") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    # Fast skip for irrelevant lines
                    if '"model_change"' not in line and '"usage"' not in line and '"model-snapshot"' not in line:
                        continue

                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        continue

                    if not isinstance(record, dict):
                        continue

                    # Handle model_change events
                    if record.get("type") == "model_change" or record.get("type") == "model-snapshot":
                        source = record.get("data", record) if isinstance(record.get("data"), dict) else record
                        if source.get("modelId"):
                            current_model = source["modelId"]
                        elif source.get("model"):
                            current_model = source["model"]
                        if source.get("provider"):
                            current_provider = source["provider"]
                        continue

                    # Handle message events
                    if record.get("type") != "message":
                        continue

                    msg = record.get("message") or {}
                    if not isinstance(msg, dict):
                        continue
                    if msg.get("role") != "assistant":
                        continue

                    usage = msg.get("usage") or {}
                    if not isinstance(usage, dict) or not usage:
                        continue

                    # Tokens (ccusage compatible naming)
                    input_t = int(usage.get("input", 0) or 0)
                    output_t = int(usage.get("output", 0) or 0)
                    cache_read = int(usage.get("cacheRead", 0) or 0)
                    cache_write = int(usage.get("cacheWrite", 0) or 0)

                    if input_t == 0 and output_t == 0 and cache_read == 0 and cache_write == 0:
                        continue

                    # Model from current context
                    model = current_model or "unknown"

                    # Cost
                    cost_obj = usage.get("cost") or {}
                    if isinstance(cost_obj, dict):
                        cost_usd = float(cost_obj.get("total", 0) or 0)
                        if cost_usd == 0:
                            cost_usd = (
                                float(cost_obj.get("input", 0) or 0) +
                                float(cost_obj.get("output", 0) or 0) +
                                float(cost_obj.get("cacheRead", 0) or 0) +
                                float(cost_obj.get("cacheWrite", 0) or 0)
                            )
                    else:
                        cost_usd = 0.0

                    if cost_usd == 0:
                        cost_usd = calculate_cost(model, input_t, output_t, cache_read, cache_write)

                    # Timestamp
                    ts_raw = msg.get("timestamp")
                    if ts_raw is not None:
                        try:
                            ts = float(ts_raw) / 1000.0 if isinstance(ts_raw, (int, float)) else float(ts_raw)
                            date = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
                        except (ValueError, OSError):
                            try:
                                date = datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00")).strftime("%Y-%m-%d")
                            except (ValueError, TypeError):
                                date = datetime.now().strftime("%Y-%m-%d")
                    else:
                        date = datetime.now().strftime("%Y-%m-%d")

                    # Dedup by composite key
                    eid = f"{date}:{model}:{input_t}:{output_t}:{cache_read}:{cache_write}"
                    if eid in seen_ids:
                        continue
                    seen_ids.add(eid)

                    entries.append({
                        "date": date,
                        "model": model,
                        "tokens": {
                            "input": input_t,
                            "output": output_t,
                            "cache_read": cache_read,
                            "cache_create": cache_write,
                        },
                        "cost_usd": round(cost_usd, 8),
                        "request_count": 1,
                        "tool_name": self.tool_name,
                    })
        except (IOError, OSError):
            pass

        return entries

    @staticmethod
    def _cutoff_date_str(days: int) -> str:
        now = datetime.now()
        midnight = datetime(now.year, now.month, now.day)
        from datetime import timedelta
        start = midnight - timedelta(days=days - 1)
        return start.strftime("%Y-%m-%d")
