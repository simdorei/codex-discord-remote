from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Annotated, Any

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ContentBlock, Tool
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    model_validator,
)

from remote_mcp_server.simdorei_mcp.oauth_scopes import READ_SCOPE, WRITE_SCOPE
from remote_mcp_server.simdorei_mcp.tool_selection import (
    selection_arguments,
    with_selection_argument,
)
from simdorei_mcp_common.messages import DeviceId

_ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_MAX_CLIENTS = 128
_MAX_ALIASES = 128
_MAX_COMMANDS = 32
_MAX_COMMAND_LEN = 300
_WRITE_TOOL = "workspace_write_file"
_RUN_TOOL = "workspace_run_command"


class WorkspaceTarget(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    device_id: DeviceId
    project_scope: Annotated[str, Field(min_length=12, max_length=200)]
    allow_write: bool = False
    commands: tuple[Annotated[str, StringConstraints(strip_whitespace=True)], ...] = ()

    @model_validator(mode="after")
    def _validate_commands(self) -> WorkspaceTarget:
        if len(self.commands) > _MAX_COMMANDS:
            raise ValueError("too many commands")
        for command in self.commands:
            if not command or len(command) > _MAX_COMMAND_LEN:
                raise ValueError("invalid command ID")
        return self


class WorkspaceAccess(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    legacy_client_ids: Annotated[frozenset[str], Field(min_length=1)]
    clients: dict[str, dict[str, WorkspaceTarget]] = Field(default_factory=dict)
    enabled: bool = False

    @model_validator(mode="after")
    def _validate_policy(self) -> WorkspaceAccess:
        if self.legacy_client_ids.intersection(self.clients):
            raise ValueError("a client must have exactly one access profile")
        ids = self.legacy_client_ids.union(self.clients)
        if len(ids) > _MAX_CLIENTS or any(
            not i.strip() or i != i.strip() or len(i) > 256 for i in ids
        ):
            raise ValueError("invalid client configuration")
        if len(self.clients) > _MAX_CLIENTS:
            raise ValueError("too many clients")
        for aliases in self.clients.values():
            if not aliases:
                raise ValueError("empty project set")
            if len(aliases) > _MAX_ALIASES:
                raise ValueError("too many aliases")
            seen: set[tuple[str, str]] = set()
            for alias, target in aliases.items():
                if not _ALIAS_RE.fullmatch(alias):
                    raise ValueError("invalid alias")
                key = (str(target.device_id), target.project_scope)
                if key in seen:
                    raise ValueError("duplicate configured target")
                seen.add(key)
        return self


class WorkspaceMCP(FastMCP):
    _access: WorkspaceAccess | None = None
    _workspace_tools: FastMCP | None = None

    def configure_workspaces(self, access: WorkspaceAccess, tools: FastMCP) -> None:
        self._access = access
        self._workspace_tools = tools

    def _surface(self, token: AccessToken | None) -> FastMCP | None:
        if self._access is None:
            return self
        if token is None or not token.subject or READ_SCOPE not in token.scopes:
            return None
        if token.client_id in self._access.legacy_client_ids:
            return self
        if self._access.enabled and token.client_id in self._access.clients:
            return self._workspace_tools
        return None

    def _permitted(self, name: str, token: AccessToken) -> bool:
        if name not in {_WRITE_TOOL, _RUN_TOOL}:
            return True
        if WRITE_SCOPE not in token.scopes or self._access is None:
            return False
        targets = self._access.clients[token.client_id].values()
        return any(
            t.allow_write if name == _WRITE_TOOL else bool(t.commands) for t in targets
        )

    async def list_tools(self) -> list[Tool]:
        token = get_access_token()
        surface = self._surface(token)
        if surface is self:
            return [with_selection_argument(tool) for tool in await super().list_tools()]
        if surface is None or token is None:
            return []
        return [
            tool
            for tool in await surface.list_tools()
            if self._permitted(tool.name, token)
        ]

    async def call_tool(
        self, name: str, arguments: dict[str, Any]
    ) -> Sequence[ContentBlock] | dict[str, Any]:
        token = get_access_token()
        surface = self._surface(token)
        if surface is self:
            with selection_arguments(arguments) as tool_arguments:
                return await super().call_tool(name, tool_arguments)
        if surface is None or token is None or not self._permitted(name, token):
            raise ToolError("Tool is unavailable for this OAuth client.")
        try:
            return await surface.call_tool(name, arguments)
        except ToolError as error:
            if isinstance(error.__cause__, ValidationError):
                raise ToolError("Invalid workspace tool arguments or result.") from None
            raise
