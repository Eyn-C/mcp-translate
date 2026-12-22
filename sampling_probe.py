"""Probe: does this MCP client implement sampling?

Sampling (`sampling/createMessage`) is the one MCP feature that lets a server
call the client's own model, with a prompt the server composes. If a client
implements it, a translation server can drive the whole book itself: one call
per chunk, the chunk text and glossary slice as the only input, the translation
as the only output — no chat history, no assistant turns, no "continue".

This probe answers two questions in one call:

1. what the client declared in `initialize` (`capabilities.sampling`), and
2. whether a real `createMessage` round-trip comes back with text.

Use it as its own MCP server, call `try_sampling` once from the chat, and read
the JSON it returns. Nothing is written to disk.
"""
from __future__ import annotations

import json

import mcp.types as types
from mcp.server.mcpserver import Context
from mcp.server.mcpserver import MCPServer as FastMCP

mcp = FastMCP("sampling-probe")


@mcp.tool()
async def try_sampling(ctx: Context, prompt: str = "只回两个字：可以") -> dict:
    """Ask the client's own model one tiny question through MCP sampling.

    Returns the client's declared capabilities plus either the model's answer or
    the exact error, so a failure tells you *where* it failed (capability not
    declared vs. handler missing vs. user declined).
    """
    try:
        caps = json.loads(json.dumps(ctx.client_capabilities, default=str))
    except Exception as exc:                                  # noqa: BLE001
        caps = f"unreadable: {type(exc).__name__}: {exc}"

    out: dict = {"client_capabilities": caps}
    try:
        msg = await ctx.session.create_message(
            messages=[types.SamplingMessage(role="user",
                                            content=types.TextContent(type="text",
                                                                      text=prompt))],
            max_tokens=64,
            system_prompt="你是回声器：只回一句短语，不要解释，不要调用工具。",
        )
        block = getattr(msg, "content", None)
        out.update({
            "sampling": "ok",
            "model": getattr(msg, "model", None),
            "text": getattr(block, "text", None) or str(block)[:200],
        })
    except Exception as exc:                                  # noqa: BLE001
        out.update({"sampling": "failed",
                    "error": f"{type(exc).__name__}: {exc}"[:400]})
    return out


if __name__ == "__main__":
    mcp.run()
