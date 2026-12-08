"""Starlette/FastAPI HTTP middleware enforcing x402 payment.

:func:`require_payment` returns an HTTP middleware compatible with
``@app.middleware("http")`` (FastAPI and Starlette). On a paid request it:

1. returns ``402`` with a ``PAYMENT-REQUIRED`` header when the client sent no
   ``PAYMENT-SIGNATURE`` header (or sent an invalid/foreign one);
2. calls ``POST /x402/verify`` on the facilitator;
3. runs the wrapped resource only for a valid payment (``call_next``);
4. settles via ``POST /x402/settle`` after the resource succeeded and attaches
   the result as a base64 ``PAYMENT-RESPONSE`` header.

Only Starlette primitives are used, so the middleware works in FastAPI and
Starlette alike.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from x402_sdk.client import X402FacilitatorClient
from x402_sdk.enforcement import (
    HTTP_CLIENT_ERROR,
    payment_required_response,
    reason,
    validate_payload,
)
from x402_sdk.exceptions import ConfigError, FacilitatorError, PaymentError
from x402_sdk.requirements import (
    build_payment_request,
    decode_payment_signature_header,
    encode_payment_response_header,
)
from x402_sdk.schemas import HEADER_PAYMENT_RESPONSE, HEADER_PAYMENT_SIGNATURE

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from starlette.requests import Request
    from starlette.responses import Response

    from x402_sdk.config import PaymentConfig
    from x402_sdk.schemas import PaymentPayload, PaymentRequired, PaymentRequirements

__all__ = ["require_payment"]


@dataclass(frozen=True)
class _Enforcement:
    """Server-side state shared by the middleware closure."""

    config: PaymentConfig
    payment_required: PaymentRequired
    requirements: PaymentRequirements
    client: X402FacilitatorClient | None


def require_payment(
    config: PaymentConfig,
    payment_required: PaymentRequired,
    *,
    client: X402FacilitatorClient | None = None,
) -> Callable[[Request, Callable[[Request], Awaitable[Response]]], Awaitable[Response]]:
    """Build an HTTP middleware enforcing payment for one resource.

    Args:
        config: Merchant SDK configuration.
        payment_required: Wire ``402`` body (built with
            :func:`~x402_sdk.build_payment_required`). Its first accepted
            requirement is enforced and re-sent to the facilitator.
        client: Optional pre-built facilitator client (e.g. with a mock
            transport). When omitted a client is created per request and closed
            afterwards.

    Returns:
        An async ``(request, call_next)`` middleware suitable for
        ``app.middleware("http")``.

    Raises:
        ConfigError: If ``payment_required`` has no accepted requirements.
    """
    if not payment_required.accepts:
        raise ConfigError("payment_required must contain at least one accepted requirement")
    enforcement = _Enforcement(
        config=config,
        payment_required=payment_required,
        requirements=payment_required.accepts[0],
        client=client,
    )

    async def middleware(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        """Enforce x402 payment around the wrapped resource."""
        return await _enforce(request, call_next, enforcement)

    return middleware


async def _enforce(
    request: Request,
    call_next: Callable[[Request], Awaitable[Response]],
    enforcement: _Enforcement,
) -> Response:
    """Reject unpaid requests, otherwise hand off to the settlement flow."""
    signature = request.headers.get(HEADER_PAYMENT_SIGNATURE)
    if not signature:
        return payment_required_response(enforcement.payment_required)
    try:
        payload = decode_payment_signature_header(signature)
        validate_payload(payload, enforcement.requirements, enforcement.config)
    except PaymentError as exc:
        return payment_required_response(enforcement.payment_required, error=str(exc))
    return await _process_payment(request, call_next, enforcement, payload)


async def _process_payment(
    request: Request,
    call_next: Callable[[Request], Awaitable[Response]],
    enforcement: _Enforcement,
    payload: PaymentPayload,
) -> Response:
    """Verify the payment, run the resource, then settle and tag the response."""
    payment_request = build_payment_request(payload, enforcement.requirements)
    owns_client = enforcement.client is None
    active = enforcement.client if enforcement.client is not None else X402FacilitatorClient(enforcement.config)
    try:
        verification = await active.verify(payment_request)
        if not verification.is_valid:
            error = reason(verification.invalid_reason, "invalid_payment")
            return payment_required_response(enforcement.payment_required, error=error)

        response = await call_next(request)
        if response.status_code >= HTTP_CLIENT_ERROR:
            return response

        settlement = await active.settle(payment_request)
        if not settlement.success:
            error = reason(settlement.error_reason, "settlement_failed")
            return payment_required_response(enforcement.payment_required, error=error)

        response.headers[HEADER_PAYMENT_RESPONSE] = encode_payment_response_header(settlement)
    except FacilitatorError as exc:
        return payment_required_response(enforcement.payment_required, error=str(exc))
    else:
        return response
    finally:
        if owns_client:
            await active.aclose()
