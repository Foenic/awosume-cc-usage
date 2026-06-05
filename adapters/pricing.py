"""
Model pricing lookup.

Priority:
1. cc-switch model_pricing table (if DB available)
2. Embedded fallback constants
3. Return 0.0 if no pricing found
"""

# Embedded pricing for common non-proxy models (USD per 1M tokens)
# Matches ccusage PricingMap for models most likely seen in opencode/amp/goose logs.
FALLBACK_PRICING = {
    # Anthropic
    "claude-sonnet-4-20250514":         (3.0,  15.0),
    "claude-haiku-4-5-20251001":        (1.0,  5.0),
    "claude-opus-4-20250514":          (15.0, 75.0),
    "claude-3-5-sonnet-20241022":       (3.0,  15.0),
    "claude-3-5-haiku-20241022":        (0.8,  4.0),
    "claude-3-opus-20240229":          (15.0, 75.0),
    # OpenAI
    "gpt-4o":                           (2.5,  10.0),
    "gpt-4o-mini":                      (0.15, 0.6),
    "gpt-4-turbo":                     (10.0, 30.0),
    "gpt-4":                           (30.0, 60.0),
    "gpt-3.5-turbo":                    (0.5,  1.5),
    # Google
    "gemini-2.5-pro-preview":           (1.25, 10.0),
    "gemini-2.5-flash-preview":         (0.15, 0.6),
    "gemini-2.0-flash":                 (0.1,  0.4),
    "gemini-1.5-pro":                   (1.25, 5.0),
    "gemini-1.5-flash":                 (0.075, 0.3),
    # DeepSeek
    "deepseek-chat":                    (0.27, 1.1),
    "deepseek-reasoner":                (0.55, 2.2),
    # OpenRouter fallbacks (common models accessed via OpenRouter)
    "qwen-max":                         (2.5,  10.0),
    "qwen-plus":                        (0.8,  2.5),
    # OpenCode-specific
    "openai/gpt-4o":                    (2.5,  10.0),
    "openai/gpt-4o-mini":               (0.15, 0.6),
    "anthropic/claude-sonnet-4-20250514": (3.0, 15.0),
    "anthropic/claude-haiku-4-5-20251001": (1.0, 5.0),
}

# Map opencode model names (may differ from canonical names)
OPENCODE_MODEL_ALIASES = {
    "gemini-3-pro-high": "gemini-2.5-pro-preview",
    "gemini-2.5-pro":    "gemini-2.5-pro-preview",
}


_db_pricing_cache = None


def get_pricing(model: str) -> tuple[float, float]:
    """Return (input_price_per_1M, output_price_per_1M) for a model.

    Returns (0.0, 0.0) if no pricing found.
    """
    # Try cc-switch model_pricing table first
    try:
        _load_db_pricing()
        if _db_pricing_cache and model in _db_pricing_cache:
            return _db_pricing_cache[model]
    except Exception:
        pass

    # Normalize opencode aliases
    canonical = OPENCODE_MODEL_ALIASES.get(model, model)

    # Try fallback (exact match)
    if canonical in FALLBACK_PRICING:
        return FALLBACK_PRICING[canonical]

    # Try prefix match (e.g., "claude-sonnet-4-..." matches "claude-sonnet-4-20250514")
    for key, prices in FALLBACK_PRICING.items():
        if _model_prefix_match(canonical, key):
            return prices

    return (0.0, 0.0)


def calculate_cost(model: str, input_tokens: int, output_tokens: int,
                   cache_read: int = 0, cache_create: int = 0) -> float:
    """Calculate USD cost from tokens using pricing data."""
    input_price, output_price = get_pricing(model)

    # Cache tokens: read @ 10% of input price, create @ 25% (industry standard)
    cache_read_price = input_price * 0.1
    cache_create_price = input_price * 0.25

    cost = (
        (input_tokens / 1_000_000) * input_price +
        (output_tokens / 1_000_000) * output_price +
        (cache_read / 1_000_000) * cache_read_price +
        (cache_create / 1_000_000) * cache_create_price
    )
    return round(cost, 8)


def _load_db_pricing():
    """Attempt to load pricing from cc-switch model_pricing table."""
    global _db_pricing_cache
    if _db_pricing_cache is not None:
        return

    _db_pricing_cache = {}
    try:
        import os
        import sqlite3
        db_path = os.environ.get("CC_SWITCH_DB_PATH",
                                 os.path.expanduser("~/.cc-switch/cc-switch.db"))
        if not os.path.exists(db_path):
            return
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        rows = conn.execute(
            "SELECT model_id, input_price, output_price FROM model_pricing"
        ).fetchall()
        conn.close()
        for model_id, inp, out in rows:
            _db_pricing_cache[model_id] = (float(inp or 0), float(out or 0))
    except Exception:
        pass


def _model_prefix_match(model: str, key: str) -> bool:
    """Check if model starts with key prefix (e.g. 'claude-sonnet-4-20250514-v1' matches 'claude-sonnet-4-20250514')."""
    if model == key:
        return True
    # Match base model name: strip variant suffixes like "-v1", "-latest"
    if model.startswith(key) and len(model) > len(key):
        suffix = model[len(key):]
        return suffix[0] in ('-', '_')
    return False
