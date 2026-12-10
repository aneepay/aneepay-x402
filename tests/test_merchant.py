"""Bootstrap models: merchant document validation and network selection."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import httpx
import pytest

from tests.conftest import (
    ACCOUNT_ID,
    API_KEY,
    FACILITATOR_URL,
    NETWORK,
    PAY_TO,
    TOKEN_ADDRESS,
)
from x402_sdk import ConfigError, PaymentConfig, TokenConfig, X402FacilitatorClient
from x402_sdk.merchant import (
    MerchantResponse,
    build_config,
    select_asset,
    validate_supported,
)
from x402_sdk.schemas import SupportedKind, SupportedResponse


def merchant_payload(**overrides: Any) -> dict[str, Any]:
    """Return a merchant document with one payable network."""
    network: dict[str, Any] = {
        "network": NETWORK,
        "payTo": PAY_TO,
        "asset": TOKEN_ADDRESS,
        "decimals": 6,
        "extra": {"name": "USD Coin", "version": "2", "assetTransferMethod": "eip3009"},
    }
    network.update(overrides)
    return {"accountId": ACCOUNT_ID, "networks": [network]}


def merchant(**overrides: Any) -> MerchantResponse:
    """Parse a merchant document built by :func:`merchant_payload`."""
    return MerchantResponse.model_validate(merchant_payload(**overrides))


def supported(*networks: str, scheme: str = "exact") -> SupportedResponse:
    """Return a capability document with one kind per network."""
    return SupportedResponse(
        kinds=[SupportedKind(scheme=scheme, network=network) for network in networks]
        or [SupportedKind(scheme=scheme, network=NETWORK)]
    )


def build(
    merchant_document: MerchantResponse, capabilities: SupportedResponse, *, network: str | None = None
) -> PaymentConfig:
    """Run the bootstrap config builder with test defaults."""
    return build_config(
        merchant=merchant_document,
        supported=capabilities,
        account_id=UUID(ACCOUNT_ID),
        api_key=API_KEY,
        facilitator_url=FACILITATOR_URL,
        requested_network=network,
        resource_url=None,
        description=None,
        mime_type="application/json",
        max_timeout_seconds=60,
        request_timeout_seconds=10.0,
    )


def test_build_config_maps_the_merchant_document() -> None:
    config = build(merchant(), supported("eip155:*"))

    assert config.network == NETWORK
    assert config.pay_to == PAY_TO
    assert config.token == TokenConfig(address=TOKEN_ADDRESS, decimals=6, name="USD Coin", version="2")
    assert config.merchant_url == f"{FACILITATOR_URL}/x402/merchant"


def test_unknown_fields_are_tolerated() -> None:
    document = MerchantResponse.model_validate(
        {
            **merchant_payload(),
            "surprise": True,
            "networks": [{**merchant_payload()["networks"][0], "futureField": 1, "extra": {"name": "USD Coin"}}],
        },
    )

    assert document.networks[0].extra.name == "USD Coin"
    assert document.networks[0].extra.version == "2"


def test_account_mismatch_is_rejected() -> None:
    document = MerchantResponse.model_validate(
        {**merchant_payload(), "accountId": "00000000-0000-4000-8000-0000000000ff"},
    )

    with pytest.raises(ConfigError):
        build(document, supported())


def test_zero_recipient_is_rejected() -> None:
    with pytest.raises(ConfigError):
        build(merchant(payTo="0x" + "0" * 40), supported())


def test_unsupported_transfer_method_is_rejected() -> None:
    with pytest.raises(ConfigError):
        build(merchant(extra={"name": "USD Coin", "assetTransferMethod": "permit2"}), supported())


def test_missing_scheme_is_rejected() -> None:
    with pytest.raises(ConfigError):
        build(merchant(), supported(NETWORK, scheme="upto"))


def test_network_selection() -> None:
    document = MerchantResponse.model_validate(
        {
            "accountId": ACCOUNT_ID,
            "networks": [
                merchant_payload()["networks"][0],
                {**merchant_payload()["networks"][0], "network": "eip155:8453"},
            ],
        },
    )

    with pytest.raises(ConfigError):
        select_asset(document, None)

    assert select_asset(document, "eip155:8453").network == "eip155:8453"
    with pytest.raises(ConfigError):
        select_asset(document, "eip155:1")


def test_wildcard_and_exact_capabilities_match() -> None:
    assert validate_supported(supported("eip155:*"), NETWORK).network == "eip155:*"
    assert validate_supported(supported(NETWORK), NETWORK).network == NETWORK
    with pytest.raises(ConfigError):
        validate_supported(supported("eip155:8453"), NETWORK)


async def test_client_fetches_the_merchant_document() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/x402/merchant"
        return httpx.Response(200, json=merchant_payload())

    config = PaymentConfig(
        facilitator_url=FACILITATOR_URL,
        account_id=ACCOUNT_ID,
        api_key=API_KEY,
        network=NETWORK,
        pay_to=PAY_TO,
        token=TokenConfig(address=TOKEN_ADDRESS, decimals=6, name="USD Coin"),
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = X402FacilitatorClient(config, client=http)
        document = await client.merchant()
        await client.aclose()

    assert document.account_id == UUID(ACCOUNT_ID)
    assert document.networks[0].pay_to == PAY_TO
