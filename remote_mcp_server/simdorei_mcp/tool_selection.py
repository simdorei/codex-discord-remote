from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import Tool


_selection_id: ContextVar[str | None] = ContextVar("mcp_selection_id", default=None)
_ID_PATTERN = r"[a-f0-9]{32}"
_DISCOVERY_TOOLS = frozenset({"list_devices", "capability_inventory"})


def current_selection_id() -> str | None:
    return _selection_id.get()


@contextmanager
def selection_arguments(arguments: dict[str, Any]) -> Iterator[dict[str, Any]]:
    selection = arguments.get("selection_id")
    if selection is not None and (
        not isinstance(selection, str) or re.fullmatch(_ID_PATTERN, selection) is None
    ):
        raise ToolError("Invalid selection_id. Use the value returned by selection.")
    token = _selection_id.set(selection)
    try:
        yield {key: value for key, value in arguments.items() if key != "selection_id"}
    finally:
        _selection_id.reset(token)


def with_selection_argument(tool: Tool) -> Tool:
    if tool.name in _DISCOVERY_TOOLS:
        return tool
    schema = dict(tool.inputSchema)
    schema["properties"] = {
        **schema.get("properties", {}),
        "selection_id": {
            "anyOf": [
                {"type": "string", "pattern": "^" + _ID_PATTERN + "$"},
                {"type": "null"},
            ],
            "default": None,
            "description": (
                "For clients without conversation metadata, reuse the selection_id "
                "returned by select_device or select_project in this conversation. "
                "Omit when first selecting a PC/project. Never reuse another chat's ID."
            ),
        },
    }
    return tool.model_copy(update={"inputSchema": schema})
