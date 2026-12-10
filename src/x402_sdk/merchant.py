"""Facilitator bootstrap: merchant account and supported-capability models.

The framework layer (``x402_sdk.fastapi``) starts from an account id and an API
key. On
startup it fetches ``/x402/merchant`` to learn where to send money and
``/x402/supported`` to confirm that the facilitator serves the requested
network (ADR 0003). Both documents are owned by the facilitator, so the models
here are deliberately permissive about *unknown* keys — a new facilitator field
must not break an older SDK — while still rejecting documents that would make a
payment unsafe (wrong account, zero recipient, unsupported transfer method).

Parsing happens on startup only; a document that does not match these models is
a configuration error, not a per-request failure.
"""

from __future__ import annotations

from uuid import UUID  # noqa: TC003 (pydantic needs the runtime type)

from pydantic import BaseModel, ConfigDict, Field

from x402_sdk.config import PaymentConfig, TokenConfig
from x402_sdk.exceptions import ConfigError
from x402_sdk.schemas import (
    ASSET_TRANSFER_METHOD_EIP3009,
    SCHEME_EXACT,
    X402_VERSION,
    SupportedKind,
    SupportedResponse,
)

__all__ = [
    "MerchantAsset",
    "MerchantAssetExtra",
    "MerchantResponse",
    "build_config",
    "select_asset",
    "validate_supported",
]

_ADDRESS_PATTERN = r"^0x[a-fA-F0-9]{40}$"
_ZERO_ADDRESS = "0x" + "0" * 40


class MerchantAssetExtra(BaseModel):
    """EIP-712 domain fields of the settlement token.

    ``extra="allow"`` is intentional: the facilitator may advertise additional
    scheme parameters (``assetTransferMethod`` and friends) that the SDK
    forwards verbatim to clients, and rejecting them would break on a
    facilitator-side addition.
    """

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    name: str = Field(..., min_length=1)
    version: str = Field(default="2", min_length=1)
    asset_transfer_method: str = Field(default=ASSET_TRANSFER_METHOD_EIP3009, alias="assetTransferMethod")


class MerchantAsset(BaseModel):
    """One payable network advertised for the merchant account.

    Attributes:
        network: CAIP-2 network identifier (``eip155:<chainId>``).
        pay_to: Gateway clone address that receives the funds.
        asset: Settlement token contract address.
        decimals: Token decimals, used to convert a human price to atomic units.
        extra: EIP-712 domain and transfer-method parameters.
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    network: str = Field(..., pattern=r"^eip155:\d+$")
    pay_to: str = Field(..., alias="payTo", pattern=_ADDRESS_PATTERN)
    asset: str = Field(..., pattern=_ADDRESS_PATTERN)
    decimals: int = Field(default=6, ge=0, le=36)
    extra: MerchantAssetExtra


class MerchantResponse(BaseModel):
    """Response of ``GET /x402/merchant``.

    Attributes:
        account_id: Account the facilitator resolved from the API key.
        networks: Networks enabled for the account, at least one.
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    account_id: UUID = Field(..., alias="accountId")
    networks: list[MerchantAsset] = Field(..., min_length=1)


def select_asset(merchant: MerchantResponse, requested_network: str | None) -> MerchantAsset:
    """Pick the network to charge on.

    Args:
        merchant: Parsed merchant document.
        requested_network: Explicit network chosen by the application, if any.

    Returns:
        The matching asset entry.

    Raises:
        ConfigError: If the requested network is not enabled, or the account
            exposes several networks and none was chosen.
    """
    available = [asset.network for asset in merchant.networks]
    if requested_network is not None:
        for asset in merchant.networks:
            if asset.network == requested_network:
                return asset
        raise ConfigError(
            f"network {requested_network!r} is not enabled for this account; "
            f"available networks: {', '.join(available)}",
        )
    if len(merchant.networks) == 1:
        return merchant.networks[0]
    raise ConfigError(
        f"the account exposes several networks, choose one explicitly; available networks: {', '.join(available)}",
    )


def validate_supported(supported: SupportedResponse, network: str) -> SupportedKind:
    """Confirm that the facilitator serves ``exact`` payments on ``network``.

    Wildcard kinds (``eip155:*``) match any concrete chain id of that family,
    which is how the facilitator advertises chain-agnostic support.

    Args:
        supported: Parsed ``/x402/supported`` document.
        network: Concrete CAIP-2 network to match.

    Returns:
        The matching kind.

    Raises:
        ConfigError: If no kind matches the network or the version/scheme is
            not the one this SDK speaks.
    """
    matching = [
        kind
        for kind in supported.kinds
        if kind.x402_version == X402_VERSION and kind.scheme == SCHEME_EXACT and _network_matches(kind.network, network)
    ]
    if matching:
        return matching[0]
    advertised = ", ".join(f"{kind.scheme}@{kind.network}" for kind in supported.kinds) or "none"
    raise ConfigError(
        f"facilitator does not support scheme {SCHEME_EXACT!r} on network {network!r} (x402 v{X402_VERSION}); "
        f"advertised: {advertised}",
    )


def build_config(  # noqa: PLR0913 - a keyword-only builder mirrors the document fields
    *,
    merchant: MerchantResponse,
    supported: SupportedResponse,
    account_id: UUID,
    api_key: str,
    facilitator_url: str,
    requested_network: str | None,
    resource_url: str | None,
    description: str | None,
    mime_type: str,
    max_timeout_seconds: int,
    request_timeout_seconds: float,
) -> PaymentConfig:
    """Turn a merchant document into a ready-to-use config.

    Raises:
        ConfigError: If the account, the recipient, the transfer method or the
            supported capabilities are inconsistent with a safe payment.
    """
    if merchant.account_id != account_id:
        msg = f"facilitator resolved account {merchant.account_id} instead of the requested {account_id}"
        raise ConfigError(msg)

    asset = select_asset(merchant, requested_network)
    if asset.pay_to.lower() == _ZERO_ADDRESS:
        msg = f"network {asset.network!r} advertises the zero address as payTo"
        raise ConfigError(msg)
    if asset.extra.asset_transfer_method != ASSET_TRANSFER_METHOD_EIP3009:
        msg = (
            f"network {asset.network!r} uses transfer method {asset.extra.asset_transfer_method!r}; "
            f"this SDK implements {ASSET_TRANSFER_METHOD_EIP3009!r}"
        )
        raise ConfigError(msg)
    validate_supported(supported, asset.network)

    return PaymentConfig(
        facilitator_url=facilitator_url,
        account_id=account_id,
        api_key=api_key,
        network=asset.network,
        pay_to=asset.pay_to,
        token=TokenConfig(
            address=asset.asset,
            decimals=asset.decimals,
            name=asset.extra.name,
            version=asset.extra.version,
        ),
        resource_url=resource_url,
        description=description,
        mime_type=mime_type,
        max_timeout_seconds=max_timeout_seconds,
        request_timeout_seconds=request_timeout_seconds,
    )


def _network_matches(pattern: str, network: str) -> bool:
    """Return whether a CAIP-2 pattern (``eip155:*``) covers ``network``."""
    if pattern in {"*", network}:
        return True
    if pattern.endswith(":*"):
        return network.startswith(pattern[:-1])
    return False
