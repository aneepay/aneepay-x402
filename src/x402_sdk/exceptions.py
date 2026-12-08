"""SDK exceptions.

The hierarchy is part of the public contract (ADR 0005): callers branch on the
base class, never on message text. :class:`ConfigError` and :class:`AmountError`
are raised synchronously at build time, the rest surface as an HTTP response.
"""

from __future__ import annotations

__all__ = [
    "AmountError",
    "ConfigError",
    "FacilitatorError",
    "PaymentError",
    "ReplayError",
    "SettlementError",
    "X402Error",
]


class X402Error(Exception):
    """Base class for all SDK errors."""


class ConfigError(X402Error):
    """Invalid or incomplete SDK configuration."""


class AmountError(X402Error):
    """A monetary price could not be converted to a token atomic amount."""


class PaymentError(X402Error):
    """A client payment (payload/header) is malformed or invalid."""


class ReplayError(PaymentError):
    """A payment authorization was already used or is being settled.

    A replay guard rejects a second request carrying the same
    ``(network, payer, nonce)`` authorization before the facilitator sees it.
    """


class FacilitatorError(X402Error):
    """Calling the AneePay facilitator failed."""


class SettlementError(X402Error):
    """The facilitator refused to settle an otherwise verified payment."""
