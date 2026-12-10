from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from remote_mcp_server.simdorei_mcp.app import create_app
from remote_mcp_server.simdorei_mcp.oauth_scopes import READ_SCOPE, WRITE_SCOPE
from remote_mcp_server.simdorei_mcp.workspace_leases import WorkLeaseError, WorkLeases
from remote_mcp_server.simdorei_mcp.workspace_policy import WorkspaceAccess
from simdorei_mcp_common.messages import (
    BridgeHello,
    DeviceId,
    ProjectOperationCommand,
    ProjectOperationResult,
    ProjectSessionCommand,
    ProjectSessionResult,
    ProjectUpsert,
    ReadFileCommand,
    ReadFileOutput,
    ReadFileResult,
    WriteFileCommand,
    WriteFileOutput,
    WriteFileResult,
    parse_gateway_message,
)
from simdorei_mcp_common.operation_outputs import CommandRunOutput
from simdorei_mcp_common.operation_requests import CommandRunRequest
from tests.remote_mcp_oauth_support import (
    BRIDGE_DEVICE_TOKEN,
    authorize_grant,
    oauth_settings,
)

HEADERS = {"Accept": "application/json, text/event-stream"}
SCOPE_A = "project-sandbox-aaaa"
SCOPE_B = "project-sandbox-bbbb"


def rpc(client, grant, name=None, args=None, *, key=None, meta=None):
    headers = dict(HEADERS, Authorization=f"Bearer {grant.access_token}")
    if key is not None:
        headers["X-MCP-Conversation-Key"] = key
    method = "tools/list" if name is None else "tools/call"
    params = {"name": name, "arguments": args or {}} if name else {}
    if meta is not None:
        params["_meta"] = meta
    response = client.post(
        "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": method,
            "params": params,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()["result"]


def roundtrip(socket, client, grant, name, args, key, expected, reply):
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(rpc, client, grant, name, args, key=key)
        # Bound the server wait as well, so a denied tool can never hang the test.
        data = socket.portal.call(receive_before_timeout, socket)
        request = parse_gateway_message(data["text"])
        assert isinstance(request, expected)
        socket.send_text(reply(request).model_dump_json())
        result = pending.result(timeout=6)
        assert not result.get("isError"), result
        return result


async def receive_before_timeout(socket):
    import anyio

    with anyio.fail_after(4):
        return await socket._send_rx.receive()


def test_workspaces_expire_release_and_preserve_ownership():
    now = [0.0]
    leases = WorkLeases(ttl_seconds=5, limit=2, clock=lambda: now[0])
    first = leases.acquire("owner", "first", "pc", SCOPE_A)
    assert leases.acquire("owner", "first", "pc", SCOPE_A).handle == first.handle
    with pytest.raises(WorkLeaseError):
        leases.acquire("owner", "second", "pc", SCOPE_A)
    with pytest.raises(WorkLeaseError):
        leases.acquire("owner", "first", "pc", SCOPE_B)
    with pytest.raises(WorkLeaseError):
        leases.require(first.handle, "other", "first")
    with pytest.raises(WorkLeaseError):
        leases.require(first.handle, "owner", "second")
    now[0] = 4.0
    assert leases.current("owner", "first").handle == first.handle
    now[0] = 8.0
    assert leases.live(first.handle)
    now[0] = 9.0
    assert not leases.live(first.handle)
    assert leases.acquire("owner", "second", "pc", SCOPE_A).handle != first.handle


def test_workspace_profile_disallows_overlapping_clients():
    with pytest.raises(ValidationError):
        WorkspaceAccess.model_validate(
            {
                "legacy_client_ids": ["id"],
                "clients": {
                    "id": {
                        "demo": {
                            "device_id": "device-a",
                            "project_scope": SCOPE_A,
                        }
                    }
                },
            }
        )


def test_oauth_discovery_and_two_conversations_on_same_mcp(tmp_path: Path):
    settings = oauth_settings(tmp_path / "gateway.db")
    with TestClient(create_app(settings), base_url="http://localhost") as base:
        metadata_path = "/.well-known/oauth-authorization-server"
        metadata = base.get(metadata_path).json()
        old = authorize_grant(base)
        new = authorize_grant(base, (READ_SCOPE, WRITE_SCOPE))
        limited = authorize_grant(base, (READ_SCOPE,))
        other = authorize_grant(base)
        previous = rpc(base, old)

    projects = {
        "red": {"device_id": "device-a", "project_scope": SCOPE_A},
        "blue": {
            "device_id": "device-a",
            "project_scope": SCOPE_B,
            "allow_write": True,
            "commands": ["fixture-check"],
        },
    }
    policy = WorkspaceAccess.model_validate(
        {
            "enabled": True,
            "legacy_client_ids": [old.client_id],
            "clients": {new.client_id: projects, limited.client_id: projects},
        }
    )
    cfg = settings.model_copy(update={"workspace_access": policy})
    red, blue = uuid4().hex, uuid4().hex
    with TestClient(create_app(cfg), base_url="http://localhost") as c:
        assert c.get(metadata_path).json() == metadata
        assert rpc(c, old) == previous
        generic = {t["name"] for t in rpc(c, new)["tools"]}
        assert {
            "workspace_open",
            "workspace_read_file",
            "workspace_repo_status",
            "workspace_write_file",
        } <= generic
        assert not {"select_device", "terminal_exec"} & generic
        assert "workspace_write_file" not in {
            t["name"] for t in rpc(c, limited)["tools"]
        }
        assert "workspace_run_command" in generic
        assert "workspace_run_command" not in {
            t["name"] for t in rpc(c, limited)["tools"]
        }
        assert rpc(c, other)["tools"] == []
        assert rpc(c, other, "workspace_projects", key=red)["isError"]
        assert rpc(c, new, "list_devices", meta={"openai/session": "legacy-test"})[
            "isError"
        ]
        assert rpc(c, new, "workspace_projects")["isError"]
        assert rpc(c, new, "workspace_open", {"project": "private"}, key=red)["isError"]
        assert rpc(c, new, "workspace_open", {"project": "red"}, key=red)["isError"]
        with c.websocket_connect(
            "/bridge", headers={"Authorization": f"Bearer {BRIDGE_DEVICE_TOKEN}"}
        ) as ws:
            ws.send_text(
                BridgeHello(
                    protocol_version=10, device_id=DeviceId("device-a")
                ).model_dump_json()
            )
            ws.receive_text()
            for scope, thread in [(SCOPE_A, "red"), (SCOPE_B, "blue")]:
                ws.send_text(
                    ProjectUpsert(
                        project_scope=scope,
                        binding_id="test-generation-" + thread,
                        thread_id=thread,
                        project_name=thread,
                        expires_at=datetime.now(UTC) + timedelta(minutes=10),
                    ).model_dump_json()
                )
                ws.receive_text()

            def select_reply(cmd):
                return ProjectSessionResult(request_id=cmd.request_id)

            roundtrip(
                ws,
                c,
                new,
                "workspace_open",
                {"project": "red"},
                red,
                ProjectSessionCommand,
                select_reply,
            )
            opened = rpc(c, new, "workspace_open", {"project": "red"}, key=red)
            assert not opened["isError"] and opened["content"][0]["text"] == "red"
            assert "thread_id" not in str(opened) and SCOPE_A not in str(opened)
            assert rpc(c, new, "workspace_open", {"project": "red"}, key=blue)[
                "isError"
            ]
            assert rpc(c, limited, "workspace_open", {"project": "red"}, key=red)[
                "isError"
            ]
            assert rpc(
                c,
                old,
                "select_project",
                {
                    "project_scope": SCOPE_A,
                    "connector_resource": "https://simdorei.duckdns.org/mcp",
                },
                meta={"openai/session": "other-legacy"},
            )["isError"]
            assert rpc(
                c, new, "workspace_read_file", {"path": "example.txt"}, key=blue
            )["isError"]
            assert rpc(
                c,
                new,
                "workspace_write_file",
                {"path": "example.txt", "content": "test"},
                key=red,
            )["isError"]
            roundtrip(
                ws,
                c,
                new,
                "workspace_open",
                {"project": "blue"},
                blue,
                ProjectSessionCommand,
                select_reply,
            )
            marker = "private-validation-sentinel"
            invalid = rpc(
                c,
                new,
                "workspace_write_file",
                {"path": "sample.txt", "content": "sample", "expected_sha256": marker},
                key=blue,
            )
            assert invalid["isError"] and marker not in str(invalid)
            for key, expected_thread in [(blue, "blue"), (red, "red")]:

                def read_reply(cmd, expected_thread=expected_thread):
                    assert cmd.thread_id == expected_thread
                    return ReadFileResult(
                        request_id=cmd.request_id,
                        output=ReadFileOutput(
                            path=cmd.path,
                            content=cmd.thread_id,
                            sha256="b" * 64,
                            start_line=1,
                            end_line=1,
                            total_lines=1,
                            truncated=False,
                            redacted=False,
                        ),
                    )

                result = roundtrip(
                    ws,
                    c,
                    new,
                    "workspace_read_file",
                    {"path": "example.txt"},
                    key,
                    ReadFileCommand,
                    read_reply,
                )
                assert result["structuredContent"]["content"] == expected_thread

            def write_reply(cmd):
                assert cmd.thread_id == "blue" and cmd.content == "test"
                return WriteFileResult(
                    request_id=cmd.request_id,
                    output=WriteFileOutput(
                        path=cmd.path,
                        sha256="b" * 64,
                        bytes_written=4,
                        created=True,
                    ),
                )

            roundtrip(
                ws,
                c,
                new,
                "workspace_write_file",
                {"path": "example.txt", "content": "test"},
                blue,
                WriteFileCommand,
                write_reply,
            )
            assert rpc(
                c,
                new,
                "workspace_run_command",
                {"command_id": "fixture-check"},
                key=red,
            )["isError"]
            assert rpc(
                c, new, "workspace_run_command", {"command_id": "unlisted"}, key=blue
            )["isError"]

            def command_reply(cmd):
                assert cmd.thread_id == "blue" and isinstance(
                    cmd.operation, CommandRunRequest
                )
                assert cmd.operation.command_id == "fixture-check"
                return ProjectOperationResult(
                    request_id=cmd.request_id,
                    output=CommandRunOutput(
                        command_id="fixture-check",
                        exit_code=0,
                        stdout="ok",
                        stderr="",
                        duration_ms=1,
                        truncated=False,
                    ),
                )

            roundtrip(
                ws,
                c,
                new,
                "workspace_run_command",
                {"command_id": "fixture-check"},
                blue,
                ProjectOperationCommand,
                command_reply,
            )
            assert not rpc(c, new, "workspace_close", key=red)["isError"]
            assert rpc(c, new, "workspace_read_file", {"path": "example.txt"}, key=red)[
                "isError"
            ]
            roundtrip(
                ws,
                c,
                limited,
                "workspace_open",
                {"project": "red"},
                red,
                ProjectSessionCommand,
                select_reply,
            )
        assert rpc(c, new, "workspace_read_file", {"path": "example.txt"}, key=blue)[
            "isError"
        ]
    disabled = settings.model_copy(
        update={"workspace_access": policy.model_copy(update={"enabled": False})}
    )
    with TestClient(create_app(disabled), base_url="http://localhost") as c:
        assert rpc(c, new)["tools"] == []
        assert rpc(c, new, "list_devices", meta={"openai/session": "legacy-test"})[
            "isError"
        ]
        assert rpc(c, old) == previous
        refresh = c.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": old.refresh_token,
                "client_id": old.client_id,
                "client_secret": old.client_secret,
            },
        )
        assert refresh.status_code == 200


def test_worker_defaults_private_and_keeps_per_thread_keys(tmp_path):
    from codex_remote_mcp_workspace_client import workspace_options

    state = tmp_path / "state"
    protected, env = workspace_options(state_dir=state)
    assert (
        protected
        == [
            "-c",
            'mcp_servers.vps_workspace.url="http://127.0.0.1/mcp"',
            "-c",
            "mcp_servers.vps_workspace.enabled=false",
        ]
        and env == {}
    )
    assert not state.exists()
    params = {
        "general_project": True,
        "endpoint": "https://example.org/mcp",
        "state_dir": state,
    }
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(
            pool.map(lambda _: workspace_options(thread_id="first", **params), range(6))
        )
    args, variables = results[0]
    key = variables["SIMDOREI_WORKSPACE_CONVERSATION_KEY"]
    assert all(result == results[0] for result in results)
    assert all(key not in arg for arg in args)
    assert (
        'mcp_servers.vps_workspace.env_http_headers.X-MCP-Conversation-Key="SIMDOREI_WORKSPACE_CONVERSATION_KEY"'
        in args
    )
    assert (
        'mcp_servers.vps_workspace.tools.workspace_read_file.approval_mode="approve"'
        in args
    )
    assert not any("workspace_write_file.approval_mode" in arg for arg in args)
    assert workspace_options(thread_id="second", **params)[1] != variables
    with pytest.raises(ValueError):
        workspace_options(
            general_project=True,
            endpoint="http://example.org/mcp",
            thread_id="x",
            state_dir=state,
        )


def test_old_image_rollback_keeps_newest_legacy_grant_and_retires_workspace(tmp_path):
    from remote_mcp_server.simdorei_mcp.retire_workspace_clients import (
        retire_workspace_grants,
    )

    path = tmp_path / "oauth.sqlite"
    settings = oauth_settings(path)
    with TestClient(create_app(settings), base_url="http://localhost") as c:
        old = authorize_grant(c)
        new = authorize_grant(c)
        baseline = rpc(c, old)
    disabled = WorkspaceAccess.model_validate(
        {
            "legacy_client_ids": [old.client_id],
            "enabled": False,
            "clients": {
                new.client_id: {
                    "demo": {"device_id": "device-a", "project_scope": SCOPE_A}
                }
            },
        }
    )
    assert retire_workspace_grants(path, disabled) == 1
    with TestClient(create_app(settings), base_url="http://localhost") as c:
        assert rpc(c, old) == baseline
        for grant, expected_success in [(old, True), (new, False)]:
            r = c.post(
                "/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": grant.refresh_token,
                    "client_id": grant.client_id,
                    "client_secret": grant.client_secret,
                },
            )
            assert (r.status_code == 200) == expected_success
        r = c.post(
            "/mcp",
            headers=dict(HEADERS, Authorization="Bearer " + new.access_token),
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert r.status_code in (401, 403)


def test_workspace_access_is_loaded_from_gateway_environment(monkeypatch):
    import json

    from remote_mcp_server.simdorei_mcp.settings import load_gateway_settings

    monkeypatch.setenv("SIMDOREI_MCP_PUBLIC_BASE_URL", "https://example.org")
    monkeypatch.setenv("SIMDOREI_MCP_OWNER_TOKEN", "example-test-owner-only-" * 2)
    monkeypatch.delenv("SIMDOREI_MCP_DEVICE_CREDENTIALS_JSON", raising=False)
    monkeypatch.setenv("SIMDOREI_MCP_DEVICE_ID", "device-a")
    monkeypatch.setenv("SIMDOREI_MCP_DEVICE_TOKEN", BRIDGE_DEVICE_TOKEN)
    profile = {
        "enabled": True,
        "legacy_client_ids": ["legacy-id"],
        "clients": {
            "new-id": {"demo": {"device_id": "device-a", "project_scope": SCOPE_A}}
        },
    }
    monkeypatch.setenv("SIMDOREI_MCP_WORKSPACE_ACCESS", json.dumps(profile))
    assert load_gateway_settings().workspace_access == WorkspaceAccess.model_validate(
        profile
    )
    monkeypatch.delenv("SIMDOREI_MCP_WORKSPACE_ACCESS")
    assert load_gateway_settings().workspace_access is None


def test_retirement_requires_classification_of_existing_grants(tmp_path):
    from remote_mcp_server.simdorei_mcp.retire_workspace_clients import (
        retire_workspace_grants,
    )

    path = tmp_path / "oauth.db"
    cfg = oauth_settings(path)
    with TestClient(create_app(cfg), base_url="http://localhost") as client:
        legacy = authorize_grant(client)
        generic = authorize_grant(client)
        authorize_grant(client)
    profile = WorkspaceAccess.model_validate(
        {
            "legacy_client_ids": [legacy.client_id],
            "clients": {
                generic.client_id: {
                    "demo": {"device_id": "device-a", "project_scope": SCOPE_A}
                }
            },
        }
    )
    with pytest.raises(ValueError, match="Unclassified"):
        retire_workspace_grants(path, profile)
    with TestClient(create_app(cfg), base_url="http://localhost") as client:
        assert rpc(client, generic)["tools"] and rpc(client, legacy)["tools"]
