"""The studio's hands as one in-process MCP server."""
from __future__ import annotations

from claude_agent_sdk import create_sdk_mcp_server

from .cut import cut
from .custom import custom_overlay
from .deliver import deliver, preview
from .graphics import render_graphics
from .look import look
from .probe import probe
from .sound import sound
from .watch import watch

TOOLS = [probe, watch, cut, sound, look, render_graphics, custom_overlay, preview, deliver]


def build_server():
    return create_sdk_mcp_server("studio", "0.1", tools=TOOLS)


def tool_names() -> list[str]:
    return [f"mcp__studio__{t.name}" for t in TOOLS]
