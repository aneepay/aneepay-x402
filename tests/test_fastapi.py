"""Behaviour of the FastAPI facade, one scenario per ADR 0001 §8."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from fastapi import APIRouter, FastAPI, HTTPException

from tests.conftest import (
    ACCOUNT_ID,
    AMOUNT,
    API_KEY,
    FACILITATOR_URL,
    NETWORK,
    PAY_TO,
    PAYER,
    TOKEN_ADDRESS,
    build_payload,
    encode_signature_header,
)
from x402_sdk import PaymentConfig, PaymentRequirements, X402Error
from x402_sdk.exceptions import ConfigError, FacilitatorError
from x402_sdk.fastapi import X402, PaymentEvent, SettledEvent
from x402_sdk.merchant import MerchantResponse
from x402_sdk.schemas import SettleResponse, SupportedKind, SupportedResponse, VerifyResponse

BASE_URL = "http://testserver"


class FakeFacilitator:
    """Duck-typed facilitator recording the verify/settle order."""

    def __init__(  # noqa: PLR0913 - mirrors the facilitator knobs used by the tests
        self,
        *,
        is_valid: bool = True,
        success: bool = True,
        invalid_reason: str | None = None,
        error_reason: str | None = None,
        verify_error: Exception | None = None,
        settle_error: Exception | None = None,
    ) -> None:
        self.is_valid = is_valid
        self.success = success
        self.invalid_reason = invalid_reason
        self.error_reason = error_reason
        self.verify_error = verify_error
        self.settle_error = settle_error
        self.calls: list[str] = []
        self.settle_calls = 0

    async def verify(self, _request: Any) -> VerifyResponse:
        self.calls.append("verify")
        if self.verify_error is not None:
            raise self.verify_error
        return VerifyResponse(is_valid=self.is_valid, invalid_reason=self.invalid_reason, payer=PAYER)

    async def settle(self, _request: Any) -> SettleResponse:
        self.calls.append("settle")
        self.settle_calls += 1
        if self.settle_error is not None:
            raise self.settle_error
        return SettleResponse(success=self.success, transaction="0xdead", network=NETWORK, amount=AMOUNT)

    async def aclose(self) -> None:
        self.calls.append("aclose")


def build_app(
    config: PaymentConfig,
    facilitator: FakeFacilitator,
    *,
    price: Any = "1",
    dynamic_price: Any = None,
) -> tuple[FastAPI, X402]:
    """Create an application with one paid, one dynamic and one free route."""
    x402 = X402.from_config(config)
    x402._client = facilitator
    app = FastAPI()
    x402.install(app)

    @app.get("/premium")
    @x402.paid(price)
    async def premium() -> dict[str, str]:
        return {"data": "paid content"}

    @app.get("/items/{item_id}")
    @x402.paid("0.5")
    async def item(item_id: int) -> dict[str, int]:
        return {"item": item_id}

    if dynamic_price is not None:

        @app.get("/dynamic")
        @x402.paid(dynamic_price)
        async def dynamic() -> dict[str, str]:
            return {"data": "dynamic"}

    @app.get("/free")
    async def free() -> dict[str, bool]:
        return {"free": True}

    return app, x402


async def get(app: Any, path: str, headers: dict[str, str] | None = None) -> httpx.Response:
    """Perform a GET against an ASGI app without a live server."""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as client:
        return await client.get(path, headers=headers or {})


async def paid_header(app: Any, path: str = "/premium", **payload_kwargs: Any) -> str:
    """Request the offer, then build a signature header matching it."""
    response = await get(app, path)
    requirements = PaymentRequirements.model_validate(response.json()["accepts"][0])
    return encode_signature_header(build_payload(requirements, **payload_kwargs))


async def test_free_route_is_not_charged(config: PaymentConfig) -> None:
    facilitator = FakeFacilitator()
    app, _ = build_app(config, facilitator)

    response = await get(app, "/free")

    assert response.status_code == 200
    assert facilitator.calls == []


async def test_missing_payment_and_matching_signature(config: PaymentConfig) -> None:
    facilitator = FakeFacilitator()
    app, _ = build_app(config, facilitator)

    unpaid = await get(app, "/premium")

    assert unpaid.status_code == 402
    assert unpaid.headers["PAYMENT-REQUIRED"]
    assert unpaid.json()["accepts"][0]["amount"] == AMOUNT
    assert facilitator.calls == []

    paid = await get(app, "/premium", {"PAYMENT-SIGNATURE": await paid_header(app)})

    assert paid.status_code == 200
    assert paid.json() == {"data": "paid content"}
    assert paid.headers["PAYMENT-RESPONSE"]
    assert facilitator.calls == ["verify", "settle"]


async def test_malformed_signature_is_rejected_locally(config: PaymentConfig) -> None:
    facilitator = FakeFacilitator()
    app, _ = build_app(config, facilitator)

    response = await get(app, "/premium", {"PAYMENT-SIGNATURE": "not-base64"})

    assert response.status_code == 402
    assert response.json()["error"] == "payment_invalid"
    assert facilitator.calls == []


async def test_foreign_recipient_is_rejected_before_verify(config: PaymentConfig) -> None:
    facilitator = FakeFacilitator()
    app, _ = build_app(config, facilitator)
    signature = await paid_header(app, to="0x" + "99" * 20)

    response = await get(app, "/premium", {"PAYMENT-SIGNATURE": signature})

    assert response.status_code == 402
    assert facilitator.calls == []


async def test_invalid_verification_hides_upstream_reason(config: PaymentConfig) -> None:
    facilitator = FakeFacilitator(is_valid=False, invalid_reason="invalid_exact_evm_payload_signature")
    app, _ = build_app(config, facilitator)

    response = await get(app, "/premium", {"PAYMENT-SIGNATURE": await paid_header(app)})

    assert response.status_code == 402
    assert response.json()["error"] == "payment_invalid"
    assert facilitator.calls == ["verify"]


async def test_facilitator_outage_returns_sanitized_503(config: PaymentConfig) -> None:
    upstream_detail = "http://facilitator.internal:8080/private"
    facilitator = FakeFacilitator(verify_error=FacilitatorError(f"request to {upstream_detail} failed"))
    app, _ = build_app(config, facilitator)

    response = await get(app, "/premium", {"PAYMENT-SIGNATURE": await paid_header(app)})

    assert response.status_code == 503
    assert response.headers["retry-after"]
    assert response.headers["content-type"].startswith("application/problem+json")
    body = response.json()
    assert body["code"] == "facilitator_unavailable"
    assert body["instance"] == "/premium"
    assert upstream_detail not in response.text
    assert "facilitator.internal" not in response.text


async def test_handler_error_is_not_settled(config: PaymentConfig) -> None:
    facilitator = FakeFacilitator()
    app, _ = build_app(config, facilitator)

    @app.get("/broken")
    @x402_owner_route(app).paid("1")
    async def broken() -> dict[str, str]:
        raise HTTPException(status_code=404, detail="missing")

    response = await get(app, "/broken", {"PAYMENT-SIGNATURE": await paid_header(app, "/broken")})

    assert response.status_code == 404
    assert "PAYMENT-RESPONSE" not in response.headers
    assert facilitator.settle_calls == 0


async def test_settle_failure_discards_the_resource(config: PaymentConfig) -> None:
    facilitator = FakeFacilitator(success=False, error_reason="unexpected_settle_error")
    app, _ = build_app(config, facilitator)

    response = await get(app, "/premium", {"PAYMENT-SIGNATURE": await paid_header(app)})

    assert response.status_code == 402
    assert response.json()["error"] == "settlement_failed"
    assert "paid content" not in response.text
    assert facilitator.calls == ["verify", "settle"]


async def test_replayed_signature_is_rejected(config: PaymentConfig) -> None:
    facilitator = FakeFacilitator()
    app, _ = build_app(config, facilitator)
    signature = await paid_header(app)

    first = await get(app, "/premium", {"PAYMENT-SIGNATURE": signature})
    second = await get(app, "/premium", {"PAYMENT-SIGNATURE": signature})

    assert first.status_code == 200
    assert second.status_code == 402
    assert second.json()["error"] == "payment_already_used"
    assert facilitator.settle_calls == 1


async def test_dynamic_price_and_path_parameters(config: PaymentConfig) -> None:
    facilitator = FakeFacilitator()
    app, _ = build_app(config, facilitator, dynamic_price=lambda _request: "2")

    dynamic_offer = await get(app, "/dynamic")
    item_offer = await get(app, "/items/42")

    assert dynamic_offer.json()["accepts"][0]["amount"] == "2000000"
    assert item_offer.json()["accepts"][0]["amount"] == "500000"
    assert item_offer.json()["resource"]["url"] == f"{BASE_URL}/items/42"


async def test_float_price_from_callable_is_a_configuration_error(config: PaymentConfig) -> None:
    facilitator = FakeFacilitator()
    app, _ = build_app(config, facilitator, dynamic_price=lambda _request: 2.0)

    response = await get(app, "/dynamic")

    assert response.status_code == 500
    assert response.json()["code"] == "configuration_error"
    assert facilitator.calls == []


async def test_router_prefix_and_mounted_application(config: PaymentConfig) -> None:
    facilitator = FakeFacilitator()
    outer, x402 = build_app(config, facilitator)

    router = APIRouter()
    x402.install_router(router)

    @router.get("/widget")
    @x402.paid("1")
    async def widget() -> dict[str, str]:
        return {"widget": "paid"}

    outer.include_router(router, prefix="/api")

    inner = FastAPI()
    x402.install(inner)

    @inner.get("/report")
    @x402.paid("1")
    async def report() -> dict[str, str]:
        return {"report": "paid"}

    outer.mount("/inner", inner)

    widget_header = await paid_header(outer, "/api/widget", nonce="0x" + "44" * 32)
    report_header = await paid_header(outer, "/inner/report", nonce="0x" + "55" * 32)

    widget_response = await get(outer, "/api/widget", {"PAYMENT-SIGNATURE": widget_header})
    report_response = await get(outer, "/inner/report", {"PAYMENT-SIGNATURE": report_header})

    assert widget_response.status_code == 200
    assert widget_response.json() == {"widget": "paid"}
    assert report_response.status_code == 200
    assert report_response.json() == {"report": "paid"}

    operation = outer.openapi()["paths"]["/api/widget"]["get"]
    assert operation["x-payment-info"]["amount"] == AMOUNT
    well_known = await get(outer, "/.well-known/x402")
    assert "/api/widget" in {resource["path"] for resource in well_known.json()["resources"]}


async def test_openapi_documents_the_402_and_payment_info(config: PaymentConfig) -> None:
    app, _ = build_app(config, FakeFacilitator())

    schema = app.openapi()
    operation = schema["paths"]["/premium"]["get"]

    assert "402" in operation["responses"]
    assert "schema" in operation["responses"]["402"]["content"]["application/json"]
    info = operation["x-payment-info"]
    assert info["price"] == "1"
    assert info["amount"] == AMOUNT
    assert info["network"] == NETWORK
    assert info["asset"] == TOKEN_ADDRESS
    assert info["payTo"] == PAY_TO
    serialized = json.dumps(schema)
    assert FACILITATOR_URL not in serialized
    assert ACCOUNT_ID not in serialized


async def test_well_known_lists_paid_routes(config: PaymentConfig) -> None:
    app, _ = build_app(config, FakeFacilitator())

    response = await get(app, "/.well-known/x402")

    assert response.status_code == 200
    document = response.json()
    assert document["x402Version"] == 2
    paths = {resource["path"]: resource for resource in document["resources"]}
    assert set(paths) == {"/premium", "/items/{item_id}"}
    assert paths["/premium"]["resource"] == f"{BASE_URL}/premium"
    assert paths["/premium"]["payTo"] == PAY_TO
    assert "/free" not in paths


async def test_hooks_receive_events_and_failures_are_isolated(config: PaymentConfig) -> None:
    facilitator = FakeFacilitator()
    app, x402 = build_app(config, facilitator)
    events: list[PaymentEvent] = []
    async_events: list[PaymentEvent] = []
    settled: list[SettledEvent] = []

    x402.on_event(events.append)

    @x402.on_event
    def broken(_event: PaymentEvent) -> None:
        raise RuntimeError("merchant hook bug")

    async def async_event(event: PaymentEvent) -> None:
        async_events.append(event)

    x402.on_event(async_event)
    x402.on_settled(settled.append)

    unpaid = await get(app, "/premium")
    assert unpaid.status_code == 402
    assert [event.name for event in events] == ["payment_required"]
    assert len(async_events) == 1
    assert settled == []

    signature = await paid_header(app)
    events.clear()
    paid = await get(app, "/premium", {"PAYMENT-SIGNATURE": signature})

    assert paid.status_code == 200
    assert [event.name for event in events] == ["verify_succeeded", "settled"]
    assert async_events[0].name == "payment_required"
    assert [event.name for event in async_events[-2:]] == ["verify_succeeded", "settled"]
    assert settled[0].transaction == "0xdead"
    assert settled[0].payment_id
    assert settled[0].route == "/premium"


async def test_install_rejects_a_late_install(config: PaymentConfig) -> None:
    app = FastAPI()
    x402 = X402.from_config(config)

    @app.get("/free")
    async def free() -> dict[str, bool]:
        return {"free": True}

    with pytest.raises(ConfigError):
        x402.install(app)


async def test_two_facades_cannot_share_an_application(config: PaymentConfig) -> None:
    app = FastAPI()
    X402.from_config(config).install(app)

    with pytest.raises(ConfigError):
        X402.from_config(config).install(app)


async def test_install_router_rejects_registered_routes(config: PaymentConfig) -> None:
    router = APIRouter()

    @router.get("/free")
    async def free() -> dict[str, bool]:
        return {"free": True}

    with pytest.raises(ConfigError):
        X402.from_config(config).install_router(router)


def test_paid_validates_its_arguments(config: PaymentConfig) -> None:
    x402 = X402.from_config(config)

    with pytest.raises(ConfigError):
        x402.paid("1", per="token")
    with pytest.raises(ConfigError):
        x402.paid(0.05)  # type: ignore[arg-type]
    with pytest.raises(ConfigError):
        x402.paid("free")  # type: ignore[arg-type]


async def test_unstarted_facade_answers_503() -> None:
    x402 = X402.from_aneepay(ACCOUNT_ID, api_key=API_KEY, facilitator_url=FACILITATOR_URL)
    app = FastAPI()
    x402.install(app)

    @app.get("/premium")
    @x402.paid("1")
    async def premium() -> dict[str, str]:
        return {"data": "paid"}

    response = await get(app, "/premium", {"X-Request-ID": "trace-12345678"})

    assert x402.ready is False
    assert response.status_code == 503
    assert response.json()["trace_id"] == "trace-12345678"
    with pytest.raises(ConfigError):
        _ = x402.config


def merchant_document(network: str = NETWORK, *, account: str = ACCOUNT_ID) -> dict[str, Any]:
    """Return a plausible ``/x402/merchant`` payload."""
    return {
        "accountId": account,
        "networks": [
            {
                "network": network,
                "payTo": PAY_TO,
                "asset": TOKEN_ADDRESS,
                "decimals": 6,
                "extra": {"name": "USD Coin", "version": "2", "assetTransferMethod": "eip3009"},
            },
        ],
    }


def supported_document(network: str = "eip155:*") -> SupportedResponse:
    """Return a facilitator capability document."""
    return SupportedResponse(kinds=[SupportedKind(scheme="exact", network=network)])


async def test_startup_bootstraps_from_the_merchant_document(monkeypatch: pytest.MonkeyPatch) -> None:
    async def supported(_self: Any) -> SupportedResponse:
        return supported_document()

    async def merchant(_self: Any) -> Any:
        return MerchantResponse.model_validate(merchant_document())

    monkeypatch.setattr("x402_sdk.fastapi.X402FacilitatorClient.supported", supported)
    monkeypatch.setattr("x402_sdk.fastapi.X402FacilitatorClient.merchant", merchant)

    x402 = X402.from_aneepay(ACCOUNT_ID, api_key=API_KEY, facilitator_url=FACILITATOR_URL)
    app = FastAPI()
    x402.install(app)

    @app.get("/premium")
    @x402.paid("1")
    async def premium() -> dict[str, str]:
        return {"data": "paid"}

    await x402.startup()
    try:
        assert x402.ready is True
        assert x402.config.network == NETWORK
        assert x402.config.pay_to == PAY_TO
        assert x402.config.token.name == "USD Coin"
        well_known = await get(app, "/.well-known/x402")
        assert well_known.json()["resources"][0]["network"] == NETWORK
    finally:
        await x402.shutdown()

    assert x402.ready is False


async def test_startup_rejects_an_unknown_account(monkeypatch: pytest.MonkeyPatch) -> None:
    async def supported(_self: Any) -> SupportedResponse:
        return supported_document()

    async def merchant(_self: Any) -> Any:
        return MerchantResponse.model_validate(merchant_document(account="00000000-0000-4000-8000-000000000002"))

    monkeypatch.setattr("x402_sdk.fastapi.X402FacilitatorClient.supported", supported)
    monkeypatch.setattr("x402_sdk.fastapi.X402FacilitatorClient.merchant", merchant)
    monkeypatch.setattr("x402_sdk.fastapi.X402FacilitatorClient.aclose", _noop)

    x402 = X402.from_aneepay(ACCOUNT_ID, api_key=API_KEY, facilitator_url=FACILITATOR_URL)

    with pytest.raises(ConfigError):
        await x402.startup()


async def test_startup_requires_an_explicit_network_when_several_exist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def supported(_self: Any) -> SupportedResponse:
        return supported_document()

    async def merchant(_self: Any) -> Any:
        document = merchant_document()
        second = dict(document["networks"][0], network="eip155:8453")
        document["networks"] = [*document["networks"], second]
        return MerchantResponse.model_validate(document)

    monkeypatch.setattr("x402_sdk.fastapi.X402FacilitatorClient.supported", supported)
    monkeypatch.setattr("x402_sdk.fastapi.X402FacilitatorClient.merchant", merchant)
    monkeypatch.setattr("x402_sdk.fastapi.X402FacilitatorClient.aclose", _noop)

    with pytest.raises(ConfigError):
        await X402.from_aneepay(ACCOUNT_ID, api_key=API_KEY, facilitator_url=FACILITATOR_URL).startup()

    x402 = X402.from_aneepay(ACCOUNT_ID, api_key=API_KEY, facilitator_url=FACILITATOR_URL, network="eip155:8453")
    await x402.startup()
    await x402.shutdown()
    assert x402.config.network == "eip155:8453"


async def test_startup_wraps_facilitator_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    async def supported(_self: Any) -> SupportedResponse:
        raise FacilitatorError("boom")

    async def aclose(_self: Any) -> None:
        return None

    monkeypatch.setattr("x402_sdk.fastapi.X402FacilitatorClient.supported", supported)
    monkeypatch.setattr("x402_sdk.fastapi.X402FacilitatorClient.aclose", aclose)

    x402 = X402.from_aneepay(ACCOUNT_ID, api_key=API_KEY, facilitator_url=FACILITATOR_URL)

    with pytest.raises(X402Error) as excinfo:
        await x402.startup()

    assert isinstance(excinfo.value, ConfigError)


async def test_lifespan_starts_and_stops(config: PaymentConfig) -> None:
    x402 = X402.from_config(config)
    seen: list[str] = []

    async with x402.lifespan(FastAPI()):
        seen.append("started")
        assert x402.ready is True

    assert seen == ["started"]
    assert x402.ready is False


async def _noop(*_args: Any, **_kwargs: Any) -> None:
    """Async no-op used to patch client cleanup in bootstrap tests."""
    return


def x402_owner_route(app: FastAPI) -> X402:
    """Return the facade owning ``app``'s route class (test helper)."""
    owner = app.router.route_class.x402_owner
    assert isinstance(owner, X402)
    return owner
