"""Replay-guard semantics: atomic reservation, states and expiry."""

from __future__ import annotations

import pytest

from x402_sdk.exceptions import PaymentError, ReplayError
from x402_sdk.replay import (
    MemoryReplayStore,
    ReplayState,
    derive_payment_id,
    ensure_reserved,
)

PAYMENT_ID = "a" * 32


class FakeClock:
    """Monotonic clock with a manual advance."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


async def test_reserve_is_atomic_and_idempotent() -> None:
    store = MemoryReplayStore()

    assert await store.reserve(PAYMENT_ID) is True
    assert await store.reserve(PAYMENT_ID) is False
    assert await store.state(PAYMENT_ID) is ReplayState.IN_FLIGHT


async def test_states_and_release() -> None:
    store = MemoryReplayStore()
    await store.reserve(PAYMENT_ID)

    await store.mark_settled(PAYMENT_ID)
    assert await store.state(PAYMENT_ID) is ReplayState.SETTLED
    assert await store.reserve(PAYMENT_ID) is False

    await store.release(PAYMENT_ID)
    assert await store.state(PAYMENT_ID) is None
    assert await store.reserve(PAYMENT_ID) is True


async def test_failed_attempt_keeps_the_key_reserved() -> None:
    store = MemoryReplayStore()
    await store.reserve(PAYMENT_ID)
    await store.mark_failed(PAYMENT_ID)

    assert await store.state(PAYMENT_ID) is ReplayState.FAILED
    assert await store.reserve(PAYMENT_ID) is False


async def test_reservation_expires() -> None:
    clock = FakeClock()
    store = MemoryReplayStore(clock=clock)
    await store.reserve(PAYMENT_ID, ttl_seconds=10)

    clock.now += 11

    assert await store.state(PAYMENT_ID) is None
    assert await store.reserve(PAYMENT_ID) is True


async def test_ensure_reserved_raises_a_payment_error() -> None:
    with pytest.raises(ReplayError) as excinfo:
        ensure_reserved(False, PAYMENT_ID)  # noqa: FBT003 - positional boolean is the API

    assert isinstance(excinfo.value, PaymentError)
    ensure_reserved(True, PAYMENT_ID)  # noqa: FBT003 - positional boolean is the API


def test_payment_id_is_stable_and_case_insensitive() -> None:
    first = derive_payment_id(network="eip155:8453", payer="0xAB", nonce="0x0C")
    second = derive_payment_id(network="eip155:8453", payer="0xab", nonce="0x0c")
    other = derive_payment_id(network="eip155:8453", payer="0xab", nonce="0x0d")

    assert first == second
    assert first != other
    assert len(first) == 32
