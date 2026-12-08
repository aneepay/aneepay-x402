"""Wire-level enforcement primitives shared by the middleware and the facade.

``x402_sdk.middleware`` (ASGI middleware) and ``x402_sdk.fastapi`` (route class)
enforce the same protocol: decode ``PAYMENT-SIGNATURE``, validate it against the
server offer, verify, run the resource, settle. Only the integration differs,
so the protocol steps live here and both layers call them. Duplicating the
comparison rules in the facade would let the two layers drift apart.

Nothing here performs I/O or logging: the callers own transport, retries, error
mapping and observability.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from starlette.responses import JSONResponse

from x402_sdk.exceptions import PaymentError
from x402_sdk.requirements import encode_payment_required_header
from x402_sdk.schemas import HEADER_PAYMENT_REQUIRED, to_wire

if TYPE_CHECKING:
    from x402_sdk.config import PaymentConfig
    from x402_sdk.schemas import PaymentPayload, PaymentRequired, PaymentRequirements

__all__ = [
    "HTTP_CLIENT_ERROR",
    "PAYMENT_REQUIRED_STATUS",
    "payment_required_response",
    "reason",
    "validate_payload",
]

PAYMENT_REQUIRED_STATUS = 402
HTTP_CLIENT_ERROR = 400


def validate_payload(payload: PaymentPayload, requirements: PaymentRequirements, config: PaymentConfig) -> None:
    """Check the client payload against the server requirements before ``/verify``.

    Args:
        payload: Decoded ``PAYMENT-SIGNATURE`` header.
        requirements: The accepted requirement the server enforces.
        config: Merchant configuration (source of the expected recipient).

    Raises:
        PaymentError: If any field does not match the configured offer.
    """
    accepted = payload.accepted
    checks = {
        "scheme": (accepted.scheme, requirements.scheme),
        "network": (accepted.network, requirements.network),
        "asset": (accepted.asset.lower(), requirements.asset.lower()),
        "payTo": (accepted.pay_to.lower(), requirements.pay_to.lower()),
        "amount": (accepted.amount, requirements.amount),
    }
    for name, (actual, expected) in checks.items():
        if actual != expected:
            raise PaymentError(f"accepted {name} does not match payment requirements")

    authorization = payload.payload.authorization
    if authorization.to.lower() != config.pay_to.lower():
        raise PaymentError("authorization recipient does not match the configured payTo")
    if authorization.value != requirements.amount:
        raise PaymentError("authorization value does not match the required amount")


def reason(value: str | None, default: str) -> str:
    """Return a non-empty reason, falling back to ``default``."""
    return value or default


def payment_required_response(payment_required: PaymentRequired, *, error: str | None = None) -> JSONResponse:
    """Build a ``402`` response carrying the ``PAYMENT-REQUIRED`` header."""
    body = payment_required.model_copy(update={"error": error}) if error is not None else payment_required
    return JSONResponse(
        status_code=PAYMENT_REQUIRED_STATUS,
        content=to_wire(body),
        headers={HEADER_PAYMENT_REQUIRED: encode_payment_required_header(body)},
    )
