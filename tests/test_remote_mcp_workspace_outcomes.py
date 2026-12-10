from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime, timedelta

import anyio
import pytest
from pydantic import ValidationError

from remote_mcp_server.simdorei_mcp.broker import BindingBroker
from remote_mcp_server.simdorei_mcp.broker_errors import (
    ActiveBindingMissingError,
    BridgeOutcomeUnknownError,
    SessionProjectConflictError,
)
from remote_mcp_server.simdorei_mcp.workspace_leases import WorkLeases, WorkLeaseError
from remote_mcp_server.simdorei_mcp.workspace_tools import ToolError, checked
from starlette.websockets import WebSocket

from remote_mcp_server.simdorei_mcp.bridge_sender import WebSocketBridgeSender
from simdorei_mcp_common.messages import (
    DeviceId,
    ProjectSessionCommand,
    ProjectSessionResult,
    ProjectUpsert,
    RequestId,
    WriteFileCommand,
    WriteFileOutput,
    WriteFileResult,
    OperationErrorResult,
)


class Sender:
    """Minimal bridge sender with injected, controllable timing."""

    def __init__(self, *, block_send: bool = False, raise_on_send: bool = False) -> None:
        self._block_send = block_send
        self._raise_on_send = raise_on_send
        self.commands: list[WriteFileCommand] = []
        self.started = anyio.Event()
        self.release = anyio.Event()
        self.closed = anyio.Event()

    async def send(self, command):
        if isinstance(command, ProjectSessionCommand):
            await self._ack(command)
            return
        if isinstance(command, WriteFileCommand):
            self.commands.append(command)
            self.started.set()
            if self._block_send:
                await self.release.wait()
            if self._raise_on_send:
                raise RuntimeError("fake-secret-do-not-expose")
            return
        raise AssertionError(f"unexpected command variant: {type(command).__name__}")

    async def _ack(self, command: ProjectSessionCommand) -> None:
        await self._complete(
            ProjectSessionResult(request_id=command.request_id)
        )

    async def _complete(self, result) -> None:
        complete = getattr(self, "_complete_hook", None)
        if complete is not None:
            await complete(result)

    async def close(self) -> None:
        self.closed.set()


class Harness:
    def __init__(self, *, block_send: bool = False, raise_on_send: bool = False) -> None:
        self.utc: list[datetime] = [datetime.now(UTC)]
        self.mono: list[float] = [1000.0]
        self.broker = BindingBroker(now=lambda: self.utc[0])
        self.broker._workspaces = WorkLeases(
            ttl_seconds=10, clock=lambda: self.mono[0]
        )
        self.broker._routes._discard_workspace = self.broker._workspaces.discard
        self.device = DeviceId("device-a")
        self.principal = "principal"
        self.conversation = "conversation"
        self.scope = "workspace-test-project"
        self.sender = Sender(block_send=block_send, raise_on_send=raise_on_send)
        self.lease = None
        self.route = None
        self.command = None

    def _project(self) -> ProjectUpsert:
        return ProjectUpsert(
            project_scope=self.scope,
            binding_id="binding-0123456789abcdef",
            thread_id="thread-a",
            project_name="Workspace Test Project",
            expires_at=self.utc[0] + timedelta(seconds=600),
        )

    async def open(self) -> None:
        await self.broker.attach(self.device, self.sender)
        await self.broker.upsert(self.device, self.sender, self._project())
        self.sender._complete_hook = lambda result: self.broker.complete(
            self.device, self.sender, result
        )
        await self.broker.open_workspace(
            self.principal, self.conversation, self.device, self.scope
        )
        self.lease = self.broker._workspaces.current(
            self.principal, self.conversation, refresh=False
        )
        self.route, self.sender = await self.broker._route(
            self.lease.handle, self.principal
        )
        self.command = WriteFileCommand(
            request_id=RequestId("write-request"),
            thread_id=self.route.thread_id,
            computer_session_id=self.route.computer_session_id,
            path="result.txt",
            content="hello",
            deadline_at=datetime.now(UTC) + timedelta(seconds=60),
        )

    async def dispatch(self):
        return await self.broker._dispatch(self.route, self.sender, self.command)

    def result(self) -> WriteFileResult:
        digest = hashlib.sha256(b"hello").hexdigest()
        return WriteFileResult(
            request_id=RequestId("write-request"),
            output=WriteFileOutput(
                path="result.txt",
                sha256=digest,
                bytes_written=5,
                created=True,
            ),
        )

    async def ack(self) -> None:
        await self.broker.complete(self.device, self.sender, self.result())

    async def close(self) -> None:
        await self.broker.close_workspace(self.principal, self.conversation)


def test_p1_busy_workspace_blocks_close_and_reopen() -> None:
    async def scenario() -> None:
        with anyio.fail_after(3):
            harness = Harness(block_send=True)
            await harness.open()
            task = anyio.create_task_group()
            holder: list = []

            async def run_dispatch() -> None:
                holder.append(await harness.dispatch())

            async with task:
                task.start_soon(run_dispatch)
                await harness.sender.started.wait()
                await anyio.wait_all_tasks_blocked()
                before = harness.broker._workspaces.current(
                    harness.principal, harness.conversation, refresh=False
                )
                harness.mono[0] += 2
                with pytest.raises(SessionProjectConflictError) as first:
                    await harness.close()
                assert str(first.value) == "Project is busy."
                harness.mono[0] += 2
                with pytest.raises(SessionProjectConflictError) as second:
                    await harness.close()
                assert str(second.value) == "Project is busy."
                after = harness.broker._workspaces.current(
                    harness.principal, harness.conversation, refresh=False
                )
                assert after.expires_at == before.expires_at
                with pytest.raises(SessionProjectConflictError) as third:
                    await harness.broker.open_workspace(
                        harness.principal, "other", harness.device, harness.scope
                    )
                assert str(third.value) == "Project is busy."
                await harness.ack()
                harness.sender.release.set()
            result = holder[0]
            assert result == harness.result()
            assert len(harness.sender.commands) == 1
            assert harness.broker.pending_call_count == 0
            await harness.close()
            await harness.open()
            assert harness.lease.handle
            await harness.close()

    anyio.run(scenario)


def test_p2_closed_workspace_dispatch_requires_binding() -> None:
    async def scenario() -> None:
        with anyio.fail_after(3):
            harness = Harness()
            await harness.open()
            route = harness.route
            command = harness.command
            await harness.close()
            with pytest.raises(ActiveBindingMissingError):
                await harness.broker._dispatch(route, harness.sender, command)
            assert harness.sender.commands == []
            assert harness.broker.pending_call_count == 0
            with pytest.raises(WorkLeaseError):
                harness.broker._workspaces.current(
                    harness.principal, harness.conversation, refresh=False
                )

    anyio.run(scenario)


@pytest.mark.parametrize(
    "reason",
    ["project", "lease", "detach", "replace", "upsert"],
)
def test_p3_inflight_workspace_invalidation_reports_unknown(reason: str) -> None:
    async def scenario() -> None:
        with anyio.fail_after(3):
            harness = Harness()
            await harness.open()
            handle = harness.lease.handle
            task = asyncio.create_task(harness.dispatch())
            await harness.sender.started.wait()
            await anyio.wait_all_tasks_blocked()
            if reason == "project":
                harness.utc[0] += timedelta(seconds=601)
                async with harness.broker._lock:
                    harness.broker._prune_expired_locked(harness.utc[0])
            elif reason == "lease":
                harness.mono[0] += 11
                async with harness.broker._lock:
                    harness.broker._prune_expired_locked(harness.utc[0])
            elif reason == "detach":
                await harness.broker.detach(harness.device, harness.sender)
            elif reason == "replace":
                await harness.broker.attach(harness.device, Sender())
            else:
                await harness.broker.upsert(
                    harness.device,
                    harness.sender,
                    harness._project().model_copy(
                        update={"binding_id": "new-binding-0123456789abcdef"}
                    ),
                )
            with pytest.raises(BridgeOutcomeUnknownError):
                await task
            assert len(harness.sender.commands) == 1
            assert harness.broker.pending_call_count == 0
            assert handle not in harness.broker._sessions
            assert harness.broker._workspaces.live(handle) is False

    anyio.run(scenario)


@pytest.mark.parametrize("clock", ["project", "lease"])
def test_p4_expired_workspace_dispatch_requires_binding(clock: str) -> None:
    async def scenario() -> None:
        with anyio.fail_after(3):
            harness = Harness()
            await harness.open()
            handle = harness.lease.handle
            if clock == "project":
                harness.utc[0] += timedelta(seconds=601)
            else:
                harness.mono[0] += 11
            with pytest.raises(ActiveBindingMissingError):
                await harness.dispatch()
            assert harness.sender.commands == []
            assert harness.broker.pending_call_count == 0
            assert harness.broker._workspaces.live(handle) is False
            assert handle not in harness.broker._sessions

    anyio.run(scenario)


@pytest.mark.parametrize("mode", ["exception", "send_timeout", "response_timeout"])
def test_p4_dispatch_error_reporting(mode: str) -> None:
    async def scenario() -> None:
        with anyio.fail_after(3):
            h = Harness(
                block_send=(mode == "send_timeout"),
                raise_on_send=(mode == "exception"),
            )
            await h.open()
            if mode in ("send_timeout", "response_timeout"):
                h.command = h.command.model_copy(
                    update={"deadline_at": datetime.now(UTC) - timedelta(seconds=1)}
                )
            with pytest.raises(ToolError) as exc_info:
                await checked(h.dispatch())
            assert str(exc_info.value) == (
                "The PC may have completed this operation, but its outcome is "
                "unconfirmed. Check the result before retrying a change."
            )
            assert "fake-secret" not in str(exc_info.value)
            assert len(h.sender.commands) == 1
            assert h.broker.pending_call_count == 0
            if mode == "send_timeout":
                assert h.sender.closed.is_set()
                assert h.device not in h.broker._devices

    anyio.run(scenario)


@pytest.mark.parametrize("kind", ["success", "pc_failure"])
@pytest.mark.parametrize("invalidation", ["close", "expiry"])
def test_p5a_recorded_outcome_survives_cancellation_and_timeout(
    kind: str, invalidation: str
) -> None:
    async def scenario() -> None:
        with anyio.fail_after(3):
            h = Harness()
            await h.open()
            expected = (
                h.result()
                if kind == "success"
                else OperationErrorResult(
                    request_id=h.command.request_id,
                    error_code="denied",
                    message="PC refused operation",
                )
            )
            broker = h.broker
            device = h.device
            sender = h.sender

            async def send(command):
                sender.commands.append(command)
                await broker.complete(device, sender, expected)
                if invalidation == "close":
                    await h.close()
                else:
                    h.utc[0] += timedelta(seconds=601)
                    async with broker._lock:
                        broker._prune_expired_locked(h.utc[0])
                raise TimeoutError("fake-secret")

            h.sender.send = send
            result = await h.dispatch()
            assert result == expected
            assert len(h.sender.commands) == 1
            assert h.broker.pending_call_count == 0

    anyio.run(scenario)


def test_p5b_unknown_before_late_ack() -> None:
    async def scenario() -> None:
        with anyio.fail_after(3):
            h = Harness(block_send=True)
            await h.open()
            broker = h.broker
            task = asyncio.create_task(h.dispatch())
            await h.sender.started.wait()
            await anyio.wait_all_tasks_blocked()
            pending = broker._pending[h.command.request_id]
            async with broker._lock:
                broker._routes.remove(h.route)
            await h.ack()
            assert pending.result is None
            assert isinstance(pending.failure, BridgeOutcomeUnknownError)
            h.sender.release.set()
            with pytest.raises(BridgeOutcomeUnknownError):
                await task
            assert len(h.sender.commands) == 1
            assert h.broker.pending_call_count == 0

    anyio.run(scenario)


@pytest.mark.parametrize(
    "cancel_phase",
    ["sender_during_send", "sender_waiting_reply", "duplicate_waiter"],
)
def test_p6_duplicate_waiter_cancellation(cancel_phase: str) -> None:
    async def scenario() -> None:
        with anyio.fail_after(3):
            h = Harness(block_send=cancel_phase == "sender_during_send")
            await h.open()
            first = asyncio.create_task(h.dispatch())
            await h.sender.started.wait()
            second = asyncio.create_task(h.dispatch())
            await anyio.wait_all_tasks_blocked()
            pending = h.broker._pending[h.command.request_id]
            assert pending.waiter_count == 2
            assert len(h.sender.commands) == 1
            cancelled = second if cancel_phase == "duplicate_waiter" else first
            survivor = first if cancel_phase == "duplicate_waiter" else second
            cancelled.cancel()
            with pytest.raises(asyncio.CancelledError):
                await cancelled
            if cancel_phase != "sender_during_send":
                assert not survivor.done()
            if cancel_phase == "sender_during_send":
                with pytest.raises(BridgeOutcomeUnknownError):
                    await survivor
            else:
                assert pending.failure is None
                await h.ack()
                assert await survivor == h.result()
            assert len(h.sender.commands) == 1
            assert h.broker.pending_call_count == 0

    anyio.run(scenario)


def test_p7_workspace_open_handshake_disconnect() -> None:
    async def scenario() -> None:
        with anyio.fail_after(3):
            h = Harness()
            attempts: list = []

            async def disconnect(command) -> None:
                attempts.append(command)
                await h.broker.detach(h.device, h.sender)

            h.sender._ack = disconnect
            with pytest.raises(ToolError) as exc_info:
                await checked(h.open())
            assert str(exc_info.value) == (
                "The PC may have completed this operation, but its outcome is "
                "unconfirmed. Check the result before retrying a change."
            )
            assert len(attempts) == 1
            assert h.broker.session_route_count == 0
            assert h.broker.pending_call_count == 0
            with pytest.raises(WorkLeaseError):
                h.broker._workspaces.current(
                    h.principal, h.conversation, refresh=False
                )

    anyio.run(scenario)


@pytest.mark.parametrize("field", ["project_scope", "project_name"])
def test_gateway_unicode_wire_boundary(field: str) -> None:
    base = {
        "project_scope": "項" * 200,
        "project_name": "項" * 200,
        "binding_id": "binding-0123456789abcdef",
        "thread_id": "thread-a",
        "expires_at": datetime.now(UTC) + timedelta(minutes=1),
    }
    ProjectUpsert(**base)
    base[field] = "項" * 201
    with pytest.raises(ValidationError):
        ProjectUpsert(**base)


def test_p8_failed_send_with_surviving_duplicate() -> None:
    async def scenario() -> None:
        with anyio.fail_after(3):
            h = Harness()
            await h.open()

            async def failing_send(command):
                h.sender.commands.append(command)
                h.sender.started.set()
                await h.sender.release.wait()
                loop = asyncio.get_running_loop()
                loop.call_soon(asyncio.current_task().cancel)
                raise RuntimeError("synthetic transport failure")

            h.sender.send = failing_send
            first = asyncio.create_task(h.dispatch())
            await h.sender.started.wait()
            second = asyncio.create_task(h.dispatch())
            await anyio.wait_all_tasks_blocked()
            pending = h.broker._pending[h.command.request_id]
            assert pending.waiter_count == 2
            h.sender.release.set()
            with pytest.raises(asyncio.CancelledError):
                await first
            await anyio.wait_all_tasks_blocked()
            assert second.done()
            assert pending.event.is_set()
            assert isinstance(pending.failure, BridgeOutcomeUnknownError)
            await h.ack()
            with pytest.raises(BridgeOutcomeUnknownError):
                await second
            await h.close()
            assert h.broker.pending_call_count == 0
            assert len(h.sender.commands) == 1

    anyio.run(scenario)


def test_p8_known_result_then_cancel_cleanup() -> None:
    async def scenario() -> None:
        with anyio.fail_after(3):
            h = Harness()
            await h.open()

            async def successful_send(command):
                h.sender.commands.append(command)
                await h.ack()
                task = asyncio.current_task()
                loop = asyncio.get_running_loop()
                loop.call_soon(loop.call_soon, task.cancel)

            h.sender.send = successful_send
            caller = asyncio.create_task(h.dispatch())
            with pytest.raises(asyncio.CancelledError):
                await caller
            await anyio.wait_all_tasks_blocked()
            assert h.broker.pending_call_count == 0
            await h.close()
            assert h.broker.pending_call_count == 0
            assert h.broker.session_route_count == 0
            assert len(h.sender.commands) == 1

    anyio.run(scenario)


@pytest.mark.parametrize(
    "cancel_phase",
    ["none", "retirement_lock", "bounded_close"],
)
def test_p9_timed_out_transport_retires_during_caller_cancellation(
    cancel_phase: str,
) -> None:
    async def scenario() -> None:
        with anyio.fail_after(3):
            h = Harness()
            await h.open()
            h.broker._request_timeout_seconds = 0.03
            broker = h.broker
            device = h.device
            sender = h.sender
            close_attempts = 0
            scheduled = False

            def cancel_caller() -> None:
                caller.cancel()

            def schedule_once(phase: str) -> None:
                nonlocal scheduled
                if phase == cancel_phase and not scheduled:
                    scheduled = True
                    asyncio.get_running_loop().call_soon(cancel_caller)

            async def blocked_send(command):
                sender.commands.append(command)
                try:
                    await anyio.sleep_forever()
                finally:
                    schedule_once("retirement_lock")

            async def receive():
                return {"type": "websocket.connect"}

            async def send_asgi(message) -> None:
                if message["type"] == "websocket.close":
                    schedule_once("bounded_close")
                    await anyio.lowlevel.checkpoint()
                    sender.closed.set()

            socket = WebSocket({"type": "websocket"}, receive, send_asgi)
            await socket.accept()
            transport = WebSocketBridgeSender(socket)

            async def transport_close() -> None:
                nonlocal close_attempts
                close_attempts += 1
                await transport.close()

            sender.send = blocked_send
            sender.close = transport_close
            caller = asyncio.create_task(h.dispatch())
            if cancel_phase == "none":
                with pytest.raises(BridgeOutcomeUnknownError):
                    await caller
            else:
                with pytest.raises(asyncio.CancelledError):
                    await caller
            await anyio.wait_all_tasks_blocked()
            assert await broker.is_device_connected(device) is False
            assert close_attempts == 1
            assert sender.closed.is_set()
            assert broker.session_route_count == 0
            assert broker.pending_call_count == 0
            assert len(sender.commands) == 1
            assert caller.done()
            assert not any(
                task.done() is False and task is not asyncio.current_task()
                for task in asyncio.all_tasks()
            )

    anyio.run(scenario)
