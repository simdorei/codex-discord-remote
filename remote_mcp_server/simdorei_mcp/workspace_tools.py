from __future__ import annotations

import hashlib
import re
from collections.abc import Awaitable
from dataclasses import dataclass
from uuid import uuid4

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from starlette.requests import Request

from remote_mcp_server.simdorei_mcp.broker import BindingBroker
from remote_mcp_server.simdorei_mcp.broker_errors import (
    ActiveBindingMissingError,
    BindingCodeError,
    BridgeOutcomeUnknownError,
    BridgeTimeoutError,
    BridgeUnavailableError,
    BrokerError,
    SessionProjectConflictError,
)
from remote_mcp_server.simdorei_mcp.oauth_scopes import READ_SCOPE, WRITE_SCOPE
from remote_mcp_server.simdorei_mcp.tool_context import (
    READ_ONLY_ANNOTATIONS,
    WRITE_ANNOTATIONS,
    ToolContext,
)
from remote_mcp_server.simdorei_mcp.workspace_leases import WorkLease, WorkLeaseError
from remote_mcp_server.simdorei_mcp.workspace_policy import (
    WorkspaceAccess,
    WorkspaceTarget,
)
from simdorei_mcp_common.messages import (
    ListFilesOutput,
    ReadFileCommand,
    ReadFileOutput,
    RequestId,
    WriteFileCommand,
    WriteFileOutput,
)
from simdorei_mcp_common.operation_outputs import CommandRunOutput, RepoStatusOutput
from simdorei_mcp_common.operation_requests import CommandRunRequest, RepoStatusRequest


@dataclass(frozen=True, slots=True)
class Caller:
    principal: str
    conversation: str
    targets: dict[str, WorkspaceTarget]


def authenticate(
    ctx: ToolContext, access: WorkspaceAccess, *, write: bool = False
) -> Caller:
    token = get_access_token()
    if (
        token is None
        or not token.subject
        or not access.enabled
        or READ_SCOPE not in token.scopes
    ):
        raise ToolError("Workspace access is unavailable.")
    targets = access.clients.get(token.client_id)
    if not targets or (write and WRITE_SCOPE not in token.scopes):
        raise ToolError("Workspace access is unavailable.")
    request = ctx.request_context.request
    values = (
        request.headers.getlist("x-mcp-conversation-key")
        if isinstance(request, Request)
        else []
    )
    if len(values) != 1 or not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", values[0]):
        raise ToolError(
            "The host must send a unique X-MCP-Conversation-Key for this conversation."
        )
    subject = token.subject.encode()
    principal = hashlib.sha256(
        len(subject).to_bytes(8, "big") + subject + token.client_id.encode()
    ).hexdigest()
    conversation = hashlib.sha256(values[0].encode("ascii")).hexdigest()
    return Caller(principal, conversation, targets)


async def checked[T](call: Awaitable[T]) -> T:
    try:
        return await call
    except SessionProjectConflictError:
        raise ToolError("Project is busy.") from None
    except BridgeOutcomeUnknownError:
        raise ToolError(
            "The PC may have completed this operation, but its outcome is "
            "unconfirmed. Check the result before retrying a change."
        ) from None
    except BridgeTimeoutError:
        raise ToolError(
            "PC bridge timed out. Check the result before retrying a change."
        ) from None
    except BridgeUnavailableError:
        raise ToolError("PC bridge is offline.") from None
    except (ActiveBindingMissingError, BindingCodeError):
        raise ToolError(
            "Project selection is unavailable. Open the workspace again."
        ) from None
    except WorkLeaseError as exc:
        raise ToolError(str(exc)) from None
    except BrokerError:
        raise ToolError("PC rejected the operation.") from None


async def bound(
    ctx: ToolContext,
    broker: BindingBroker,
    access: WorkspaceAccess,
    *,
    write: bool = False,
) -> tuple[Caller, WorkLease, WorkspaceTarget]:
    caller = authenticate(ctx, access, write=write)
    lease = await checked(
        broker.require_workspace(caller.principal, caller.conversation)
    )
    for target in caller.targets.values():
        if (
            target.device_id == lease.device_id
            and target.project_scope == lease.project_scope
        ):
            return caller, lease, target
    raise ToolError("Selected project is no longer authorized.")


def register_workspace_tools(
    mcp: FastMCP, broker: BindingBroker, access: WorkspaceAccess
) -> None:
    """Register the workspace tool surface on the given MCP server."""

    @mcp.tool()
    async def workspace_projects(ctx: ToolContext) -> list[str]:
        """List the workspace projects this caller may open."""
        caller = authenticate(ctx, access)
        return sorted(caller.targets)

    @mcp.tool()
    async def workspace_open(ctx: ToolContext, project: str) -> str:
        """Open an approved project for this conversation and return its alias."""
        caller = authenticate(ctx, access)
        target = caller.targets.get(project)
        if target is None:
            raise ToolError("Unknown workspace project.")
        await checked(
            broker.open_workspace(
                caller.principal,
                caller.conversation,
                target.device_id,
                target.project_scope,
            )
        )
        return project

    @mcp.tool()
    async def workspace_close(ctx: ToolContext) -> str:
        """Close the caller's active workspace session."""
        caller = authenticate(ctx, access)
        await checked(broker.close_workspace(caller.principal, caller.conversation))
        return "closed"

    @mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    async def workspace_list_files(
        ctx: ToolContext, pattern: str = "**/*", limit: int = 100
    ) -> ListFilesOutput:
        """List workspace files matching a glob pattern."""
        caller, lease, _ = await bound(ctx, broker, access)
        return await checked(
            broker.list_files(
                lease.handle, caller.principal, pattern=pattern, limit=limit
            )
        )

    @mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    async def workspace_read_file(
        ctx: ToolContext, path: str, start_line: int = 1, max_lines: int = 250
    ) -> ReadFileOutput:
        """Read a line range from a workspace file."""
        caller, lease, _ = await bound(ctx, broker, access)
        return await checked(
            broker.read_file(
                lease.handle,
                caller.principal,
                ReadFileCommand(
                    request_id=RequestId(uuid4().hex),
                    thread_id="pending-route",
                    path=path,
                    start_line=start_line,
                    max_lines=max_lines,
                ),
            )
        )

    @mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
    async def workspace_repo_status(ctx: ToolContext) -> RepoStatusOutput:
        """Report the working tree status of the bound workspace."""
        caller, lease, _ = await bound(ctx, broker, access)
        value = await checked(
            broker.project_operation(
                lease.handle, caller.principal, RepoStatusRequest()
            )
        )
        if not isinstance(value, RepoStatusOutput):
            raise ToolError("Unexpected bridge response.")
        return value

    @mcp.tool(annotations=WRITE_ANNOTATIONS)
    async def workspace_write_file(
        ctx: ToolContext, path: str, content: str, expected_sha256: str | None = None
    ) -> WriteFileOutput:
        """Write content to a workspace file, optionally guarded by a digest."""
        caller, lease, target = await bound(ctx, broker, access, write=True)
        if not target.allow_write:
            raise ToolError("Workspace target is read-only.")
        return await checked(
            broker.write_file(
                lease.handle,
                caller.principal,
                WriteFileCommand(
                    request_id=RequestId(uuid4().hex),
                    thread_id="pending-route",
                    path=path,
                    content=content,
                    expected_sha256=expected_sha256,
                ),
            )
        )

    @mcp.tool(annotations=WRITE_ANNOTATIONS)
    async def workspace_run_command(
        ctx: ToolContext, command_id: str
    ) -> CommandRunOutput:
        """Run a pre-registered workspace command by identifier."""
        caller, lease, target = await bound(ctx, broker, access, write=True)
        if command_id not in target.commands:
            raise ToolError("Unknown workspace command.")
        value = await checked(
            broker.project_operation(
                lease.handle, caller.principal, CommandRunRequest(command_id=command_id)
            )
        )
        if not isinstance(value, CommandRunOutput):
            raise ToolError("Unexpected bridge response.")
        return value
