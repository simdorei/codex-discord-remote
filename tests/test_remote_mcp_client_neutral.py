from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from remote_mcp_server.simdorei_mcp.app import create_app
from remote_mcp_server.simdorei_mcp.broker import BindingBroker, DEVICE_ROUTE_TTL_SECONDS
from remote_mcp_server.simdorei_mcp.capability_inventory import EXPECTED_TOOL_NAMES
from remote_mcp_server.simdorei_mcp.oauth_scopes import READ_SCOPE, WRITE_SCOPE
from remote_mcp_server.simdorei_mcp.workspace_policy import WorkspaceAccess
from simdorei_mcp_common.connector_contract import PRODUCTION_CONNECTOR_RESOURCE
from simdorei_mcp_common.messages import (
    BridgeHello,
    DeviceId,
    DeviceSessionCommand,
    ProjectOperationCommand,
    ProjectOperationResult,
    ProjectSessionCommand,
    ProjectSessionResult,
    ProjectUpsert,
    ReadFileCommand,
    ReadFileOutput,
    ReadFileResult,
)
from simdorei_mcp_common.terminal_protocol import TerminalExecRequest
from simdorei_mcp_common.operation_outputs import ComputerScreenshotOutput, ComputerWindowEntry
from simdorei_mcp_common.operation_requests import ComputerScreenshotRequest
from tests.remote_mcp_oauth_support import (
    DEFAULT_OAUTH_SCOPES,
    authorize_grant,
    oauth_settings,
)
from tests.test_remote_mcp_terminal_tool_roundtrip import _terminal_output
from tests.test_remote_mcp_workspace_clients import roundtrip, rpc


def generic_grant(client, scopes=DEFAULT_OAUTH_SCOPES):
    return authorize_grant(
        client,
        scopes,
        redirect_uri="https://generic-client.example/oauth/callback",
        client_name="Generic MCP client",
    )


@contextmanager
def gateway(scopes=DEFAULT_OAUTH_SCOPES, *, devices=("device-a",)):
    settings = oauth_settings()
    credentials = [
        {"device_id": name, "token": str(index + 1) * 40}
        for index, name in enumerate(devices)
    ]
    settings = type(settings).model_validate(
        {
            **settings.model_dump(),
            "device_credentials": {"version": 1, "devices": credentials},
        }
    )
    with ExitStack() as stack:
        client = stack.enter_context(
            TestClient(create_app(settings), base_url="http://localhost")
        )
        sockets = {}
        for credential in credentials:
            socket = stack.enter_context(
                client.websocket_connect(
                    "/bridge",
                    headers={"Authorization": "Bearer " + credential["token"]},
                )
            )
            device = credential["device_id"]
            socket.send_text(
                BridgeHello(protocol_version=10, device_id=DeviceId(device)).model_dump_json()
            )
            socket.receive_text()
            sockets[device] = socket
        yield client, generic_grant(client, scopes), sockets


def select(client, grant, socket, *, device="device-a", directory="C:/Work"):
    result = roundtrip(
        socket,
        client,
        grant,
        "select_device",
        {
            "device_id": device,
            "working_directory": directory,
            "connector_resource": PRODUCTION_CONNECTOR_RESOURCE,
        },
        None,
        DeviceSessionCommand,
        lambda command: ProjectSessionResult(request_id=command.request_id),
    )
    selection = result["structuredContent"]["selection_id"]
    assert isinstance(selection, str) and len(selection) == 32
    return selection


@pytest.mark.parametrize("name", ["list_devices", "capability_inventory"])
def test_discovery_needs_oauth_but_no_vendor_conversation_metadata(name):
    with TestClient(create_app(oauth_settings()), base_url="http://localhost") as client:
        grant = generic_grant(client)
        result = rpc(client, grant, name)
        assert not result.get("isError"), result


def test_selection_argument_is_discoverable_without_changing_tool_inventory():
    with TestClient(create_app(oauth_settings()), base_url="http://localhost") as client:
        tools = rpc(client, generic_grant(client))["tools"]
    assert {tool["name"] for tool in tools} == set(EXPECTED_TOOL_NAMES)
    for tool in tools:
        schema = tool["inputSchema"]
        if tool["name"] in {"list_devices", "capability_inventory"}:
            assert "selection_id" not in schema.get("properties", {})
        else:
            assert "selection_id" in schema["properties"], tool["name"]
            assert "selection_id" not in schema.get("required", [])


def test_generic_client_selects_reads_and_runs_terminal_without_metadata():
    with gateway() as (client, grant, sockets):
        socket = sockets["device-a"]
        selection = select(client, grant, socket)
        arguments = {"selection_id": selection}
        info = rpc(client, grant, "device_info", arguments)
        assert info["structuredContent"]["working_directory"] == "C:/Work"
        assert info["structuredContent"]["selection_id"] == selection
        changed = roundtrip(
            socket, client, grant, "set_working_directory",
            {**arguments, "working_directory": "C:/Other"}, None,
            DeviceSessionCommand,
            lambda command: ProjectSessionResult(request_id=command.request_id),
        )
        assert changed["structuredContent"]["selection_id"] == selection

        def read_reply(command):
            assert command.path == "README.md"
            return ReadFileResult(
                request_id=command.request_id,
                output=ReadFileOutput(
                    path=command.path, content="portable MCP\n", sha256="a" * 64,
                    start_line=1, end_line=1, total_lines=1,
                    truncated=False, redacted=False,
                ),
            )

        result = roundtrip(
            socket, client, grant, "read_project_file",
            {**arguments, "path": "README.md"}, None, ReadFileCommand, read_reply,
        )
        assert result["structuredContent"]["content"] == "portable MCP\n"

        def terminal_reply(command):
            assert isinstance(command.operation, TerminalExecRequest)
            assert command.operation.command == "echo terminal-ok"
            return ProjectOperationResult(request_id=command.request_id, output=_terminal_output())

        result = roundtrip(
            socket, client, grant, "terminal_exec",
            {**arguments, "command": "echo terminal-ok"}, None,
            ProjectOperationCommand, terminal_reply,
        )
        assert result["structuredContent"]["stdout"] == "terminal-ok\n"
        assert rpc(client, grant, "device_info")["isError"]
        assert rpc(client, grant, "device_info", {"selection_id": uuid4().hex})["isError"]


def test_same_account_concurrent_selections_stay_on_their_own_pcs():
    with gateway(devices=("device-a", "device-b")) as (client, grant, sockets):
        first = select(client, grant, sockets["device-a"])
        second = select(client, grant, sockets["device-b"], device="device-b", directory="D:/Two")
        assert first != second
        with ThreadPoolExecutor(max_workers=2) as executor:
            pending = [
                executor.submit(rpc, client, grant, "device_info", {"selection_id": value})
                for value in (first, second)
            ]
            outputs = [future.result(timeout=5)["structuredContent"] for future in pending]
        assert [(item["device_id"], item["working_directory"]) for item in outputs] == [
            ("device-a", "C:/Work"), ("device-b", "D:/Two")
        ]
        # A second selection on the same device keeps the existing one-owner rule:
        # the displaced handle must fail, never silently use the new directory.
        replacement = select(client, grant, sockets["device-a"], directory="C:/Replacement")
        assert rpc(client, grant, "device_info", {"selection_id": first})["isError"]
        assert not rpc(client, grant, "device_info", {"selection_id": replacement})["isError"]
        assert not rpc(client, grant, "device_info", {"selection_id": second})["isError"]


def test_selection_cannot_be_used_by_another_oauth_client_and_survives_refresh():
    with gateway() as (client, grant, sockets):
        selection = select(client, grant, sockets["device-a"])
        arguments = {"selection_id": selection}
        other = generic_grant(client)
        assert rpc(client, other, "device_info", arguments)["isError"]
        refreshed = client.post(
            "/token",
            data={
                "grant_type": "refresh_token", "refresh_token": grant.refresh_token,
                "client_id": grant.client_id, "client_secret": grant.client_secret,
                "resource": PRODUCTION_CONNECTOR_RESOURCE,
            },
        )
        assert refreshed.status_code == 200, refreshed.text
        rotated = replace(grant, access_token=refreshed.json()["access_token"])
        assert not rpc(client, rotated, "device_info", arguments)["isError"]


def test_expired_generic_selection_does_not_fall_back_or_reactivate(monkeypatch):
    from remote_mcp_server.simdorei_mcp import app as app_module

    clock = [datetime.now(UTC)]
    monkeypatch.setattr(app_module, "BindingBroker", partial(BindingBroker, now=lambda: clock[0]))
    with gateway() as (client, grant, sockets):
        selection = select(client, grant, sockets["device-a"])
        clock[0] += timedelta(seconds=DEVICE_ROUTE_TTL_SECONDS + 1)
        result = rpc(client, grant, "device_info", {"selection_id": selection})
        assert result["isError"]
        assert rpc(client, grant, "device_info")["isError"]
        assert not rpc(client, grant, "list_devices")["isError"]


def test_generic_computer_tool_preserves_native_image_output():
    image_bytes = b"\x89PNG\r\n\x1a\nfixture-image"
    with gateway() as (client, grant, sockets):
        socket = sockets["device-a"]
        selection = select(client, grant, socket)

        def reply(command):
            assert isinstance(command.operation, ComputerScreenshotRequest)
            assert command.operation.window_id == 42
            return ProjectOperationResult(
                request_id=command.request_id,
                output=ComputerScreenshotOutput(
                    observation_id="generic-observation",
                    window=ComputerWindowEntry(
                        window_id=42, title="Fixture", process_name="fixture.exe",
                        left=0, top=0, width=800, height=600, active=True,
                    ),
                    media_type="image/png",
                    data_base64=base64.b64encode(image_bytes).decode("ascii"),
                ),
            )

        result = roundtrip(
            socket, client, grant, "screenshot_computer_window",
            {"selection_id": selection, "window_id": 42}, None,
            ProjectOperationCommand, reply,
        )
        assert result["structuredContent"]["observation_id"] == "generic-observation"
        image = next(item for item in result["content"] if item["type"] == "image")
        assert base64.b64decode(image["data"]) == image_bytes


def test_generic_discovery_still_requires_oauth():
    with TestClient(create_app(oauth_settings()), base_url="http://localhost") as client:
        response = client.post(
            "/mcp", headers={"Accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                  "params": {"name": "list_devices", "arguments": {}}},
        )
        assert response.status_code == 401


@pytest.mark.parametrize("name,args,scope", [
    ("write_project_file", {"path": "x.txt", "content": "x"}, WRITE_SCOPE),
    ("terminal_exec", {"command": "echo blocked"}, WRITE_SCOPE),
    ("screenshot_computer_window", {"window_id": 42}, "computer:observe"),
])
def test_generic_selection_does_not_replace_oauth_permissions(name, args, scope):
    with gateway(scopes=(READ_SCOPE,)) as (client, grant, sockets):
        selection = select(client, grant, sockets["device-a"])
        result = rpc(client, grant, name, {**args, "selection_id": selection})
        assert result["isError"]
        assert scope in result["content"][0]["text"]


@pytest.mark.parametrize("selection", ["", "secret" * 100, 3, {}, [], "z" * 32])
def test_invalid_selection_is_rejected_without_echoing_it(selection):
    with TestClient(create_app(oauth_settings()), base_url="http://localhost") as client:
        grant = generic_grant(client)
        result = rpc(client, grant, "device_info", {"selection_id": selection})
        assert result["isError"]
        assert "Invalid selection_id" in result["content"][0]["text"]
        assert "secret" not in result["content"][0]["text"]
        assert not rpc(client, grant, "list_devices")["isError"]


def test_generic_project_selection_and_legacy_conversations_remain_separate():
    with gateway() as (client, grant, sockets):
        socket = sockets["device-a"]
        socket.send_text(ProjectUpsert(
            project_scope="codex-neutral-project", binding_id="neutral-generation",
            thread_id="project-thread", project_name="project",
            expires_at=datetime.now(UTC) + timedelta(minutes=10),
        ).model_dump_json())
        socket.receive_text()
        result = roundtrip(
            socket, client, grant, "select_project",
            {"project_scope": "codex-neutral-project", "connector_resource": PRODUCTION_CONNECTOR_RESOURCE},
            None, ProjectSessionCommand,
            lambda command: ProjectSessionResult(request_id=command.request_id),
        )
        selection = result["structuredContent"]["selection_id"]
        assert selection
        # Missing/foreign vendor metadata is never interpreted as a shared route.
        assert rpc(client, grant, "project_info", meta={"openai/session": "legacy-chat"})["isError"]
        assert rpc(client, grant, "project_info")["isError"]
        assert rpc(client, grant, "project_info", {"selection_id": selection},
                   meta={"openai/session": "legacy-chat"})["isError"]


def test_portable_handle_cannot_bypass_an_enabled_workspace_profile(tmp_path):
    settings = oauth_settings(tmp_path / "oauth.sqlite3")
    with TestClient(create_app(settings), base_url="http://localhost") as client:
        legacy, restricted = generic_grant(client), generic_grant(client)
    access = WorkspaceAccess.model_validate({
        "enabled": True, "legacy_client_ids": [legacy.client_id],
        "clients": {restricted.client_id: {"demo": {
            "device_id": "device-a", "project_scope": "codex-neutral-project",
        }}},
    })
    with TestClient(create_app(settings.model_copy(update={"workspace_access": access})),
                    base_url="http://localhost") as client:
        assert not rpc(client, legacy, "list_devices")["isError"]
        assert rpc(client, restricted, "select_device", {
            "selection_id": uuid4().hex, "device_id": "device-a",
            "working_directory": "C:/Work", "connector_resource": PRODUCTION_CONNECTOR_RESOURCE,
        })["isError"]
        for tool in rpc(client, restricted)["tools"]:
            assert "selection_id" not in tool["inputSchema"].get("properties", {})
