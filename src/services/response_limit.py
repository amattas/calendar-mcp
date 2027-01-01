"""The last check of a tool result's size, on the bytes that are about to be sent.

The services stop collecting at ``ICAL_MAX_RESULT_CHARS``, an estimate of what an event
takes. This measures the finished result of every tool as the MCP SDK writes it into a
server-sent event, where the client for Python has a limit of 1 MiB, and shortens the
lists of a result that is over the limit all the same.
"""

import json
import logging
from typing import Any

from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools import ToolResult
from mcp.types import CallToolRequestParams

logger = logging.getLogger(__name__)

# 1 MiB is 1,048,576. What is not measured is small: the event's field names, the
# JSON-RPC envelope and the metadata that the SDK adds.
MAX_RESPONSE_BYTES = 1_000_000
_COUNTS = (
    ("events_count", "events"),
    ("count", "events"),
    ("conflict_count", "conflicts"),
)
_WARNING = (
    "the result is too large for one response: its lists are not complete. Totals, such "
    "as total_conflicts, include what was left out"
)


def wire_size(result: ToolResult) -> int:
    """The bytes of a result in an event. The SDK escapes all but ASCII there when it
    answers a current client, and that is the longest form it has."""
    content = [
        block.model_dump(mode="json", by_alias=True, exclude_none=True)
        for block in result.content
    ]
    return len(json.dumps([content, result.structured_content, result.meta]))


def _shorten(value: dict[str, Any], share: float) -> dict[str, Any]:
    """A copy with this share of each list of objects, and at least one less in each."""
    short: dict[str, Any] = {}
    for key, item in value.items():
        if isinstance(item, dict):
            item = _shorten(item, share)
        elif isinstance(item, list) and item and isinstance(item[0], dict):
            item = item[: min(int(len(item) * share), len(item) - 1)]
        short[key] = item
    for count, items in _COUNTS:
        if count in short and items in short:
            short[count] = len(short[items])
    return short


def _mark(value: dict[str, Any]) -> dict[str, Any]:
    """``value`` with the fields of an incomplete result."""
    warnings = [*value.get("warnings", []), _WARNING]
    return {**value, "truncated": True, "warnings": warnings}


def fit(result: ToolResult, max_bytes: int) -> ToolResult:
    """``result``, or what fits of it into ``max_bytes``."""
    size = wire_size(result)
    if size <= max_bytes:
        return result
    logger.warning("A tool result of %d bytes was shortened", size)
    whole = result.structured_content or {}
    # FastMCP sends a bare list like this. If it is incomplete already, its last item
    # is not an event but the notice that says so.
    bare = whole["result"] if isinstance(whole.get("result"), list) else None
    notice = bare.pop() if bare and "truncated" in bare[-1] else {}
    share = 1.0
    while share > 0.001:
        share *= min(0.9, max_bytes / size)
        short = _shorten(whole, share)
        content: Any
        if bare is None:
            short = content = _mark(short)
        else:
            short["result"] = content = [*short["result"], _mark(notice)]
        fitted = ToolResult(content, short, result.meta, result.is_error)
        size = wire_size(fitted)
        if size <= max_bytes:
            return fitted
    # Not the lists, then: nothing of it can be sent.
    nothing = {"error": "The result is too large for one response", "truncated": True}
    return ToolResult(nothing, nothing, is_error=True)


class ResponseLimit(Middleware):
    """Applies ``fit`` to the result of every tool."""

    def __init__(self, max_bytes: int = MAX_RESPONSE_BYTES) -> None:
        self.max_bytes = max_bytes

    async def on_call_tool(
        self,
        context: MiddlewareContext[CallToolRequestParams],
        call_next: CallNext[CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        return fit(await call_next(context), self.max_bytes)
