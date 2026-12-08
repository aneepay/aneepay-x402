"""Replay protection for payment authorizations.

An EIP-3009 authorization is a bearer instrument: anyone holding the signed
payload can present it to the resource server. The facilitator rejects a second
settlement of the same nonce, but by then the payer may already have received
the resource twice (the handler runs before settlement, ADR 0002). Reserving the
authorization locally *before* verification closes that window.

The key is ``payment_id``, derived from ``(network, payer, nonce)``. The
protocol admits several implementations (process memory, Redis, a database);
:class:`ReplayStore` is the seam, :class:`MemoryReplayStore` is the default for
a single process.

Fail closed: if a store cannot answer whether a key is free, callers must reject
the payment with ``503`` rather than guess. A store method that raises therefore
propagates instead of returning a default.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol

from x402_sdk.exceptions import ReplayError

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = ["MemoryReplayStore", "ReplayState", "ReplayStore", "derive_payment_id"]

_DEFAULT_TTL_SECONDS = 3600


class ReplayState(StrEnum):
    """Lifecycle of a reserved payment authorization."""

    IN_FLIGHT = "in_flight"
    SETTLED = "settled"
    FAILED = "failed"


class ReplayStore(Protocol):
    """Storage seam for payment-id reservations.

    ``reserve`` must be atomic: two concurrent requests carrying the same
    authorization may not both succeed. Implementations should keep a reserved
    key until its authorization window has expired, even when the attempt ended
    in ``FAILED`` — a nonce that reached settlement must never be retried.
    """

    async def reserve(self, payment_id: str, *, ttl_seconds: int = _DEFAULT_TTL_SECONDS) -> bool:
        """Atomically claim ``payment_id``; return ``False`` if already known."""
        ...

    async def mark_settled(self, payment_id: str) -> None:
        """Record that the authorization was settled on-chain."""
        ...

    async def mark_failed(self, payment_id: str) -> None:
        """Record that the attempt failed after reservation."""
        ...

    async def release(self, payment_id: str) -> None:
        """Drop a reservation that never reached settlement, allowing a retry."""
        ...

    async def state(self, payment_id: str) -> ReplayState | None:
        """Return the recorded state, or ``None`` for an unknown key."""
        ...


class MemoryReplayStore:
    """In-process :class:`ReplayStore` backed by a dict and a lock.

    Suitable for a single-process deployment and for tests. With several
    workers each process has its own memory, so a shared authorization can be
    reserved more than once; multi-worker deployments need a shared store.
    """

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        """Create an empty store.

        Args:
            clock: Monotonic clock used for expiry, injectable in tests.
        """
        self._clock = clock
        self._entries: dict[str, tuple[ReplayState, float]] = {}
        self._lock = asyncio.Lock()

    async def reserve(self, payment_id: str, *, ttl_seconds: int = _DEFAULT_TTL_SECONDS) -> bool:
        """Claim ``payment_id`` unless it is known and not yet expired."""
        async with self._lock:
            self._evict_expired()
            if payment_id in self._entries:
                return False
            self._entries[payment_id] = (ReplayState.IN_FLIGHT, self._clock() + ttl_seconds)
            return True

    async def mark_settled(self, payment_id: str) -> None:
        """Record a settled authorization."""
        await self._set_state(payment_id, ReplayState.SETTLED)

    async def mark_failed(self, payment_id: str) -> None:
        """Record a failed attempt, keeping the key reserved."""
        await self._set_state(payment_id, ReplayState.FAILED)

    async def release(self, payment_id: str) -> None:
        """Forget a reservation so the same authorization may be retried."""
        async with self._lock:
            self._entries.pop(payment_id, None)

    async def state(self, payment_id: str) -> ReplayState | None:
        """Return the recorded state of ``payment_id``."""
        async with self._lock:
            self._evict_expired()
            entry = self._entries.get(payment_id)
            return entry[0] if entry is not None else None

    async def _set_state(self, payment_id: str, state: ReplayState) -> None:
        async with self._lock:
            fallback = (state, self._clock() + _DEFAULT_TTL_SECONDS)
            expires_at = self._entries.get(payment_id, fallback)[1]
            self._entries[payment_id] = (state, expires_at)

    def _evict_expired(self) -> None:
        now = self._clock()
        for key in [key for key, (_, expires_at) in self._entries.items() if expires_at <= now]:
            del self._entries[key]


def derive_payment_id(*, network: str, payer: str, nonce: str) -> str:
    """Build the stable replay key for an authorization.

    Args:
        network: CAIP-2 network id.
        payer: Address that signed the authorization (``authorization.from``).
        nonce: EIP-3009 authorization nonce.

    Returns:
        A short hex digest, safe for logs and problem documents.
    """
    digest = hashlib.sha256(f"{network}:{payer.lower()}:{nonce.lower()}".encode())
    return digest.hexdigest()[:32]


def ensure_reserved(reserved: bool, payment_id: str) -> None:
    """Raise :class:`ReplayError` when a reservation was refused.

    Args:
        reserved: Result of :meth:`ReplayStore.reserve`.
        payment_id: Key that was refused.

    Raises:
        ReplayError: If the authorization is already in flight or settled.
    """
    if not reserved:
        msg = f"payment authorization {payment_id} was already presented"
        raise ReplayError(msg)
