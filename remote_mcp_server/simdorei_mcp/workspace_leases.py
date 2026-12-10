from __future__ import annotations

import math
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, replace


@dataclass(frozen=True, slots=True)
class WorkLease:
    handle: str
    principal: str
    conversation: str
    device_id: str
    project_scope: str
    expires_at: float


class WorkLeaseError(ValueError):
    """Generic, non-sensitive work-lease failure."""


class WorkLeases:
    """Bounded, synchronous work-lease registry for one event loop."""

    def __init__(
        self,
        *,
        ttl_seconds: float = 300.0,
        limit: int = 256,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not isinstance(ttl_seconds, (int, float)) or isinstance(ttl_seconds, bool):
            raise WorkLeaseError("Invalid lease configuration.")
        if not isinstance(limit, int) or isinstance(limit, bool):
            raise WorkLeaseError("Invalid lease configuration.")
        if not math.isfinite(ttl_seconds) or ttl_seconds <= 0:
            raise WorkLeaseError("Invalid lease configuration.")
        if limit <= 0:
            raise WorkLeaseError("Invalid lease configuration.")
        if not callable(clock):
            raise WorkLeaseError("Invalid lease configuration.")

        self._ttl_seconds = float(ttl_seconds)
        self._limit = limit
        self._clock = clock
        self._leases: dict[str, WorkLease] = {}

    def acquire(
        self,
        principal: str,
        conversation: str,
        device_id: str,
        project_scope: str,
    ) -> WorkLease:
        self._validate_identity(principal, conversation, device_id, project_scope)
        now = self._clock()
        self._prune(now)

        for lease in self._leases.values():
            same_owner = (lease.principal, lease.conversation) == (
                principal,
                conversation,
            )
            same_target = (lease.device_id, lease.project_scope) == (
                device_id,
                project_scope,
            )
            if same_owner and same_target:
                return self._refresh(lease, now)
            if same_owner or same_target:
                raise WorkLeaseError("Work lease conflict.")

        if len(self._leases) >= self._limit:
            raise WorkLeaseError("Work lease capacity exceeded.")

        handle = secrets.token_urlsafe(32)
        lease = WorkLease(
            handle=handle,
            principal=principal,
            conversation=conversation,
            device_id=device_id,
            project_scope=project_scope,
            expires_at=now + self._ttl_seconds,
        )
        self._leases[handle] = lease
        return lease

    def require(
        self,
        handle: str,
        principal: str,
        conversation: str,
    ) -> WorkLease:
        if not isinstance(handle, str) or not handle:
            raise WorkLeaseError("Work lease unavailable.")
        if not isinstance(principal, str) or not principal.strip():
            raise WorkLeaseError("Work lease unavailable.")
        if not isinstance(conversation, str) or not conversation.strip():
            raise WorkLeaseError("Work lease unavailable.")

        now = self._clock()
        self._prune(now)
        lease = self._leases.get(handle)
        if (
            lease is None
            or lease.principal != principal
            or lease.conversation != conversation
            or lease.expires_at <= now
        ):
            raise WorkLeaseError("Work lease unavailable.")
        return self._refresh(lease, now)

    def current(
        self, principal: str, conversation: str, *, refresh: bool = True
    ) -> WorkLease:
        if not isinstance(principal, str) or not principal.strip():
            raise WorkLeaseError("Work lease unavailable.")
        if not isinstance(conversation, str) or not conversation.strip():
            raise WorkLeaseError("Work lease unavailable.")

        now = self._clock()
        self._prune(now)
        for lease in self._leases.values():
            if lease.principal == principal and lease.conversation == conversation:
                if refresh:
                    return self._refresh(lease, now)
                return lease
        raise WorkLeaseError("Work lease unavailable.")

    def live(self, handle: str) -> bool:
        lease = self._leases.get(handle)
        return lease is not None and lease.expires_at > self._clock()

    def discard(self, handle: str) -> None:
        if isinstance(handle, str) and handle:
            self._leases.pop(handle, None)

    def _refresh(self, lease: WorkLease, now: float) -> WorkLease:
        refreshed = replace(lease, expires_at=now + self._ttl_seconds)
        self._leases[refreshed.handle] = refreshed
        return refreshed

    def _prune(self, now: float) -> None:
        expired = [
            handle for handle, lease in self._leases.items() if lease.expires_at <= now
        ]
        for handle in expired:
            del self._leases[handle]

    @staticmethod
    def _validate_identity(
        principal: str,
        conversation: str,
        device_id: str,
        project_scope: str,
    ) -> None:
        for value in (principal, conversation, device_id, project_scope):
            if not isinstance(value, str) or not value.strip():
                raise WorkLeaseError("Invalid work lease request.")
