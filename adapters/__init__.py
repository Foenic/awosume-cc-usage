"""
Adapter registry for terminal tool data sources.

Each adapter handles one terminal AI tool's local log files.
Use get_adapter(tool_name) to get the adapter for a specific tool.
Use get_available_tools() to list all tools with available data.
"""

from adapters.base import BaseAdapter

# Registry: all adapter classes
_ALL_ADAPTERS: dict[str, type[BaseAdapter]] = {}


def register(cls: type[BaseAdapter]):
    """Decorator/function to register an adapter class."""
    _ALL_ADAPTERS[cls.tool_name] = cls
    return cls


# Eager registration at import time (so get_adapter() works without calling get_available_tools first)
from adapters.opencode import OpenCodeAdapter
from adapters.amp import AmpAdapter
from adapters.hermes import HermesAdapter
from adapters.openclaw import OpenClawAdapter

register(OpenCodeAdapter)
register(AmpAdapter)
register(HermesAdapter)
register(OpenClawAdapter)


def get_adapter(tool_name: str) -> BaseAdapter | None:
    """Get an adapter instance by tool name, or None if not found/supported."""
    cls = _ALL_ADAPTERS.get(tool_name)
    if cls is None:
        return None
    adapter = cls()
    if adapter.detect():
        return adapter
    return None


def get_available_tools() -> list[dict]:
    """List all tools that have detectable local data.

    Returns: [{ tool_name, display_name, data_source, available }]
    """
    tools = []

    # Proxy tools (always listed, actual availability depends on cc-switch DB)
    proxy_tools = [
        ("claude", "Claude"),
        ("codex", "Codex"),
        ("gemini", "Gemini"),
    ]
    for name, display in proxy_tools:
        tools.append({
            "tool_name": name,
            "display_name": display,
            "data_source": "proxy",
            "available": True,  # Proxy data availability checked at query time
        })

    # Non-proxy tools (detect local data)
    for cls in _ALL_ADAPTERS.values():
        adapter = cls()
        tools.append({
            "tool_name": adapter.tool_name,
            "display_name": adapter.display_name,
            "data_source": "local",
            "available": adapter.detect(),
        })

    return tools
