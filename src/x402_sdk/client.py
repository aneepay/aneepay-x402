"""Async HTTP client for the AneePay x402 facilitator.

The client only talks to the facilitator (``/x402/supported``, ``/x402/verify``,
``/x402/settle``); it never touches the chain and holds no private keys. Wrap it
in ``async with`` or call :meth:`aclose` to release the underlying connection
pool when the client owns it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx

from x402_sdk.exceptions import FacilitatorError
from x402_sdk.merchant import MerchantResponse
from x402_sdk.schemas import (
    PaymentRequest,
    SettleResponse,
    SupportedResponse,
    VerifyResponse,
    to_wire,
)

if TYPE_CHECKING:
    from types import TracebackType
    from uuid import UUID

    from x402_sdk.config import PaymentConfig

__all__ = ["FacilitatorEndpoints", "X402FacilitatorClient"]

_AUTH_HEADER = "Authorization"
_HTTP_CLIENT_ERROR = 400


@dataclass(frozen=True, slots=True)
class FacilitatorEndpoints:
    """Connection details needed to reach a facilitator before a config exists.

    Bootstrap is chicken-and-egg: ``/x402/merchant`` must be called to learn the
    token and recipient, but :class:`X402FacilitatorClient` wants a
    :class:`~x402_sdk.PaymentConfig`. This small value object carries only the
    connection details, so the framework layer can reuse the same HTTP session
    for bootstrap and for payment traffic (ADR 0003).
    """

    facilitator_url: str
    account_id: UUID
    api_key: str
    request_timeout_seconds: float = 10.0
    supported_path: str = "/x402/supported"
    merchant_path: str = "/x402/merchant"
    verify_path: str = "/x402/verify"
    settle_path: str = "/x402/settle"

    @property
    def supported_url(self) -> str:
        """Absolute facilitator ``/x402/supported`` URL."""
        return self.facilitator_url.rstrip("/") + self.supported_path

    @property
    def merchant_url(self) -> str:
        """Absolute facilitator ``/x402/merchant`` URL."""
        return self.facilitator_url.rstrip("/") + self.merchant_path

    @property
    def verify_url(self) -> str:
        """Absolute facilitator ``/x402/verify`` URL."""
        return self.facilitator_url.rstrip("/") + self.verify_path

    @property
    def settle_url(self) -> str:
        """Absolute facilitator ``/x402/settle`` URL."""
        return self.facilitator_url.rstrip("/") + self.settle_path


class X402FacilitatorClient:
    """Thin async wrapper over the facilitator HTTP API.

    Attributes:
        config: Merchant configuration with facilitator URLs, the expected account id and the API key.
    """

    def __init__(
        self,
        config: PaymentConfig | FacilitatorEndpoints,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        """Create a client.

        Args:
            config: Merchant SDK configuration.
            client: Optional pre-built ``httpx.AsyncClient`` (e.g. with a mock
                transport). When omitted the client creates and owns one.
        """
        self.config = config
        self._client = client
        self._owns_client = client is None

    @property
    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.config.request_timeout_seconds)
            self._owns_client = True
        return self._client

    def rebind(self, config: PaymentConfig) -> None:
        """Point an existing session at a resolved config, keeping its pool.

        Used by the framework layer after bootstrap: the merchant document
        provides values the endpoints object could not know.

        Args:
            config: Resolved merchant configuration.
        """
        self.config = config

    async def aclose(self) -> None:
        """Close the underlying HTTP client if this instance owns it."""
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None

    async def __aenter__(self) -> X402FacilitatorClient:  # noqa: PYI034 (typing.Self is 3.11+)
        """Enter the async context manager."""
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Exit the async context manager, closing an owned client."""
        await self.aclose()

    async def supported(self) -> SupportedResponse:
        """Fetch the facilitator's supported schemes/networks.

        Returns:
            Parsed ``/x402/supported`` response.

        Raises:
            FacilitatorError: On transport errors or non-2xx responses.
        """
        response = await self._request("GET", self.config.supported_url)
        return SupportedResponse.model_validate(response.json())

    async def merchant(self) -> MerchantResponse:
        """Fetch the merchant account document used for bootstrap.

        Returns:
            Parsed ``/x402/merchant`` response: the account id and the payable
            network entries (recipient, token, EIP-712 domain).

        Raises:
            FacilitatorError: On transport errors or non-2xx responses.
        """
        response = await self._request("GET", self.config.merchant_url)
        return MerchantResponse.model_validate(response.json())

    async def verify(self, request: PaymentRequest) -> VerifyResponse:
        """Ask the facilitator to verify a payment without settling it.

        Args:
            request: Client payload plus the server's payment requirements.

        Returns:
            Parsed ``/x402/verify`` response.

        Raises:
            FacilitatorError: On transport errors or non-2xx responses.
        """
        response = await self._request("POST", self.config.verify_url, json=to_wire(request))
        return VerifyResponse.model_validate(response.json())

    async def settle(self, request: PaymentRequest) -> SettleResponse:
        """Ask the facilitator to settle a verified payment on-chain.

        Args:
            request: Client payload plus the server's payment requirements.

        Returns:
            Parsed ``/x402/settle`` response.

        Raises:
            FacilitatorError: On transport errors or non-2xx responses.
        """
        headers = {_AUTH_HEADER: f"Bearer {self.config.api_key}"}
        response = await self._request("POST", self.config.settle_url, json=to_wire(request), headers=headers)
        return SettleResponse.model_validate(response.json())

    async def _request(
        self,
        method: str,
        url: str,
        *,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        auth_headers = {_AUTH_HEADER: f"Bearer {self.config.api_key}"}
        if headers:
            auth_headers.update(headers)
        try:
            response = await self._http.request(method, url, json=json, headers=auth_headers)
        except httpx.HTTPError as exc:
            raise FacilitatorError(f"facilitator request to {url} failed: {exc}") from exc
        if response.status_code >= _HTTP_CLIENT_ERROR:
            raise FacilitatorError(f"facilitator at {url} returned HTTP {response.status_code}: {response.text}")
        return response
