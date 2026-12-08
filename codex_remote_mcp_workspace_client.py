"""Per-thread MCP options for the Windows or Mac local Qwen Codex worker."""

from __future__ import annotations

import ipaddress
import json
import os
import secrets
import sqlite3
import stat
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

_HEADER = "X-MCP-Conversation-Key"
_ENV = "SIMDOREI_WORKSPACE_CONVERSATION_KEY"


def _validate_endpoint(endpoint: str) -> None:
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 or c == "\\" for c in endpoint):
        raise ValueError("Invalid MCP endpoint.")
    parts = urlsplit(endpoint)
    host = parts.hostname
    if (
        not host
        or parts.port == 0
        or parts.username is not None
        or parts.password is not None
    ):
        raise ValueError("Invalid MCP endpoint.")
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = host == "localhost"
    if parts.scheme != "https" and not (parts.scheme == "http" and loopback):
        raise ValueError("The MCP endpoint requires HTTPS, except on loopback.")
    if parts.fragment or parts.query or not parts.path.endswith("/mcp"):
        raise ValueError("Expected an MCP endpoint ending in /mcp.")


def workspace_options(
    *,
    general_project: bool = False,
    endpoint: str = "",
    thread_id: str = "",
    state_dir: Path,
) -> tuple[list[str], dict[str, str]]:
    """Return child-process options. Only trusted host state may opt a thread in."""
    if not general_project:
        # Codex validates the transport even for a disabled, previously absent entry.
        return [
            "-c",
            'mcp_servers.vps_workspace.url="http://127.0.0.1/mcp"',
            "-c",
            "mcp_servers.vps_workspace.enabled=false",
        ], {}
    _validate_endpoint(endpoint)
    if not thread_id.strip() or len(thread_id) > 256 or not state_dir.is_absolute():
        raise ValueError(
            "A trusted thread ID and absolute worker state directory are required."
        )
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    database = state_dir / "workspace-threads.sqlite"
    if os.name == "posix":
        directory = state_dir.lstat()
        if (
            not stat.S_ISDIR(directory.st_mode)
            or directory.st_uid != os.geteuid()
            or directory.st_mode & 0o077
        ):
            raise ValueError(
                "The workspace state directory must belong to this user and be private."
            )
        descriptor = os.open(database, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(descriptor)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or info.st_mode & 0o077
            ):
                raise ValueError("Workspace state file is not private.")
        finally:
            os.close(descriptor)
    with closing(sqlite3.connect(database, timeout=15)) as db, db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS thread_keys (endpoint TEXT, thread_id TEXT, "
            "conversation_key TEXT NOT NULL, PRIMARY KEY (endpoint, thread_id))"
        )
        db.execute(
            "INSERT OR IGNORE INTO thread_keys VALUES (?, ?, ?)",
            (endpoint, thread_id, secrets.token_urlsafe(32)),
        )
        (key,) = db.execute(
            "SELECT conversation_key FROM thread_keys WHERE endpoint=? AND thread_id=?",
            (endpoint, thread_id),
        ).fetchone()
    options = [
        "-c",
        f"mcp_servers.vps_workspace.url={json.dumps(endpoint)}",
        "-c",
        "mcp_servers.vps_workspace.enabled=true",
        "-c",
        "mcp_servers.vps_workspace.required=true",
        "-c",
        f'mcp_servers.vps_workspace.env_http_headers.{_HEADER}="{_ENV}"',
    ]
    # Non-interactive workers preapprove only navigation and read operations.
    # Tools that change files or run a manifest command retain explicit prompts.
    options += ["-c", 'mcp_servers.vps_workspace.default_tools_approval_mode="prompt"']
    for tool in ("projects", "open", "close", "list_files", "read_file", "repo_status"):
        options += [
            "-c",
            f'mcp_servers.vps_workspace.tools.workspace_{tool}.approval_mode="approve"',
        ]
    return options, {_ENV: key}
