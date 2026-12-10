"""FastAPI integration: priced routes, OpenAPI and the x402 well-known document.

This module is the primary entry point described by ADR 0001. A merchant adds
the price to a route and one call to :meth:`X402.install`::

    x402 = X402.from_aneepay(account_id=...)
    app = FastAPI(lifespan=x402.lifespan)
    x402.install(app)


    @app.get("/premium")
    @x402.paid("0.05")
    async def premium() -> dict[str, str]:
        return {"data": "paid content"}

Enforcement happens inside a subclass of :class:`fastapi.routing.APIRoute`, not
in ``BaseHTTPMiddleware``: a route knows its own endpoint, price and path
parameters, and returning a response from the route handler keeps
``StreamingResponse`` and background tasks intact.

The layer is optional: importing this module without the ``fastapi`` extra
raises an ``ImportError`` that names the install command (ADR 0006 §4). Importing
:mod:`x402_sdk` never imports FastAPI.
"""

from __future__ import annotations

import inspect
import logging
import re
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, ClassVar, cast
from uuid import UUID, uuid4

try:
    # The runtime import is the point of this module: it is the price of the
    # optional extra, and the guard below turns it into an actionable message.
    from fastapi import APIRouter, FastAPI  # noqa: TC002
    from fastapi.routing import APIRoute
except ModuleNotFoundError as exc:  # pragma: no cover - only in an environment without the extra
    msg = (
        "the x402_sdk.fastapi layer needs the optional 'fastapi' extra; "
        "install it with: pip install aneepay-x402[fastapi]"
    )
    raise ImportError(msg) from exc

from pydantic import ValidationError

# ``Request`` is a runtime need: FastAPI resolves endpoint annotations to decide
# which parameters are injected, so a type-checking-only import would turn the
# well-known handler's request into a required query parameter.
from starlette.requests import Request  # noqa: TC002
from starlette.responses import JSONResponse, Response

from x402_sdk.client import FacilitatorEndpoints, X402FacilitatorClient
from x402_sdk.enforcement import (
    HTTP_CLIENT_ERROR,
    payment_required_response,
    validate_payload,
)
from x402_sdk.exceptions import AmountError, ConfigError, FacilitatorError, PaymentError, ReplayError
from x402_sdk.merchant import build_config
from x402_sdk.replay import MemoryReplayStore, ReplayStore, derive_payment_id, ensure_reserved
from x402_sdk.requirements import (
    build_amount,
    build_payment_request,
    build_payment_required,
    build_resource_info,
    decode_payment_signature_header,
    encode_payment_response_header,
)
from x402_sdk.schemas import (
    HEADER_PAYMENT_RESPONSE,
    HEADER_PAYMENT_SIGNATURE,
    X402_VERSION,
    PaymentRequest,
    PaymentRequired,
    PaymentRequirements,
    SettleResponse,
    VerifyResponse,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine

    from x402_sdk.config import PaymentConfig

__all__ = [
    "DEFAULT_FACILITATOR_URL",
    "WELL_KNOWN_PATH",
    "X402",
    "PaymentEvent",
    "PaymentRoute",
    "SettledEvent",
]

DEFAULT_FACILITATOR_URL = "https://api.aneepay.com"
"""Facilitator base URL used when an account id is passed without one."""

WELL_KNOWN_PATH = "/.well-known/x402"
"""Discovery document path (ADR 0003)."""

RETRY_AFTER_SECONDS = 5
"""``Retry-After`` advertised for a temporary facilitator outage."""

_LOGGER = logging.getLogger("x402_sdk")
_SPEC_ATTR = "__x402_paid_spec__"
_TRACE_ID_HEADER = "X-Request-ID"
_TRACE_ID_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")
_PROBLEM_TYPE_PREFIX = "https://aneepay.com/problems/"
_RESERVATION_MARGIN_SECONDS = 60
_MS_PER_SECOND = 1000

# The facilitator's reason codes that are safe to expose: they belong to the
# x402 vocabulary and carry no account, URL or payload data (ADR 0005).
_SAFE_REASONS = frozenset(
    {
        "insufficient_funds",
        "invalid_exact_evm_payload_authorization_nonce",
        "invalid_exact_evm_payload_authorization_to",
        "invalid_exact_evm_payload_authorization_valid_after",
        "invalid_exact_evm_payload_authorization_valid_before",
        "invalid_exact_evm_payload_authorization_value",
        "invalid_exact_evm_payload_signature",
        "invalid_network",
        "invalid_scheme",
        "invalid_transaction_state",
        "unexpected_settle_error",
        "unsupported_network",
        "unsupported_scheme",
    },
)

if TYPE_CHECKING:
    PriceValue = str | int | Decimal
    PriceSource = PriceValue | Callable[[Request], PriceValue]
    RouteHandler = Callable[[Request], Awaitable[Response]]


@dataclass(frozen=True, slots=True)
class _PaidSpec:
    """Route-local payment specification attached by :meth:`X402.paid`."""

    price: Any
    max_timeout_seconds: int | None
    description: str | None
    mime_type: str | None


@dataclass(frozen=True, slots=True)
class PaymentEvent:
    """Lifecycle event delivered to :meth:`X402.on_event` handlers.

    Attributes:
        name: Event name (``payment_required``, ``verify_succeeded``, ...).
        trace_id: Request correlation id.
        payment_id: Replay key, present once the payload was decoded.
        route: Path template of the paid route.
        network: CAIP-2 network of the accepted requirement.
        amount: Atomic amount of the accepted requirement.
        asset: Token contract address.
        payer: Address recovered by the facilitator, when known.
        outcome: Short machine-readable outcome.
        transaction: Settlement transaction, when the payment settled.
        duration_ms: Time spent in the payment flow.
    """

    name: str
    trace_id: str
    payment_id: str | None = None
    route: str | None = None
    network: str | None = None
    amount: str | None = None
    asset: str | None = None
    payer: str | None = None
    outcome: str | None = None
    transaction: str | None = None
    duration_ms: float | None = None


@dataclass(frozen=True, slots=True)
class SettledEvent:
    """Payload of the :meth:`X402.on_settled` convenience hook.

    Attributes:
        payment_id: Replay key of the settled authorization.
        transaction: On-chain settlement transaction (may be empty).
        payer: Address recovered by the facilitator.
        route: Path template of the paid route.
        price: Price configured on the route, as configured.
        network: CAIP-2 network of the settlement.
        asset: Token contract address.
        settled_at: Timezone-aware settlement timestamp.
    """

    payment_id: str
    transaction: str
    payer: str | None
    route: str
    price: str
    network: str
    asset: str
    settled_at: datetime = field(default_factory=lambda: datetime.now(tz=UTC))


@dataclass(frozen=True, slots=True)
class _Bootstrap:
    """Inputs of :meth:`X402.from_aneepay`, resolved on startup."""

    account_id: UUID
    api_key: str
    facilitator_url: str
    network: str | None
    resource_url: str | None
    description: str | None
    mime_type: str
    max_timeout_seconds: int
    request_timeout_seconds: float


class PaymentRoute(APIRoute):
    """``APIRoute`` that enforces x402 for endpoints marked with ``@x402.paid``.

    :meth:`X402.install` puts this class (or a per-instance subclass that
    remembers its owner) on the application. Endpoints without a payment
    specification keep the stock FastAPI behaviour, including the documentation
    routes the application registers itself.
    """

    x402_owner: ClassVar[X402 | None] = None

    def __init__(self, path: str, endpoint: Callable[..., Any], **kwargs: Any) -> None:
        """Create a route and, when the endpoint is priced, bind it to the owner.

        Args:
            path: Route path template.
            endpoint: The endpoint function FastAPI will call.
            **kwargs: Forwarded to :class:`fastapi.routing.APIRoute`.

        Raises:
            ConfigError: If a priced endpoint is registered on a route class
                that has no :class:`X402` owner, or the price is unusable.
        """
        self.paid_spec: _PaidSpec | None = getattr(endpoint, _SPEC_ATTR, None)
        if self.paid_spec is not None:
            # FastAPI turns a ``model`` in ``responses`` into a schema at route
            # construction, so the 402 document must be passed in, not added
            # after ``__init__``.
            responses = dict(kwargs.get("responses") or {})
            responses.setdefault(402, {"model": PaymentRequired, "description": "Payment Required (x402)"})
            kwargs["responses"] = responses
        super().__init__(path, endpoint, **kwargs)
        if self.paid_spec is None:
            return
        owner = type(self).x402_owner
        if owner is None:
            msg = "a priced endpoint was registered on a route class without an X402 owner"
            raise ConfigError(msg)
        owner.bind_route(self)

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        """Wrap the stock handler with the x402 flow for priced endpoints."""
        original = super().get_route_handler()
        owner = type(self).x402_owner
        if self.paid_spec is None or owner is None:
            return original

        async def paid_handler(request: Request) -> Response:
            return await owner.handle_paid(self, request, original)

        return paid_handler


class X402:
    """Payment facade for FastAPI, bound to one configuration.

    Build it with :meth:`from_config` (offline, every value known) or
    :meth:`from_aneepay` (an account id and an API key; the facilitator is called on startup).
    """

    def __init__(
        self,
        config: PaymentConfig | None,
        *,
        bootstrap: _Bootstrap | None,
        replay_store: ReplayStore | None,
    ) -> None:
        """Create a facade; prefer the classmethods over calling this directly."""
        self._config = config
        self._bootstrap = bootstrap
        self._replay_store: ReplayStore = replay_store if replay_store is not None else MemoryReplayStore()
        self._client: X402FacilitatorClient | None = X402FacilitatorClient(config) if config is not None else None
        self._apps: list[FastAPI] = []
        self._routes: list[PaymentRoute] = []
        self._offers: dict[tuple[str, str], PaymentRequired] = {}
        self._not_ready_logged = False
        self._event_handlers: list[Callable[[PaymentEvent], Any]] = []
        self._settled_handlers: list[Callable[[SettledEvent], Any]] = []
        self._route_class = type("X402PaymentRoute", (PaymentRoute,), {"x402_owner": self})

    @classmethod
    def from_config(cls, config: PaymentConfig, *, replay_store: ReplayStore | None = None) -> X402:
        """Build a facade from a complete configuration, without network access.

        Args:
            config: Merchant configuration (facilitator URL, account, network,
                recipient and token).
            replay_store: Optional shared replay store; process memory by default.

        Returns:
            A ready facade.
        """
        return cls(config, bootstrap=None, replay_store=replay_store)

    @classmethod
    def from_aneepay(  # noqa: PLR0913 - a bootstrap API is naturally wide
        cls,
        account_id: UUID | str,
        *,
        api_key: str,
        facilitator_url: str = DEFAULT_FACILITATOR_URL,
        network: str | None = None,
        resource_url: str | None = None,
        description: str | None = None,
        mime_type: str = "application/json",
        max_timeout_seconds: int = 60,
        request_timeout_seconds: float = 10.0,
        replay_store: ReplayStore | None = None,
    ) -> X402:
        """Build a facade from an AneePay account id and API key.

        No I/O happens here: the merchant document is fetched by
        :meth:`startup`, normally through :attr:`lifespan`. An application that
        never starts the facade answers paid requests with ``503``.

        Args:
            account_id: Expected AneePay account (UUID or its string form).
            api_key: AneePay API key (``ak_...``) used for facilitator calls.
            facilitator_url: Facilitator base URL.
            network: Explicit CAIP-2 network; required when the account exposes
                more than one.
            resource_url: Default resource URL for offers.
            description: Default resource description.
            mime_type: Default response MIME type.
            max_timeout_seconds: Default payment window.
            request_timeout_seconds: Timeout of a single facilitator call.
            replay_store: Optional shared replay store; process memory by default.

        Returns:
            A facade that becomes ready after :meth:`startup`.
        """
        bootstrap = _Bootstrap(
            account_id=UUID(str(account_id)),
            api_key=api_key,
            facilitator_url=facilitator_url,
            network=network,
            resource_url=resource_url,
            description=description,
            mime_type=mime_type,
            max_timeout_seconds=max_timeout_seconds,
            request_timeout_seconds=request_timeout_seconds,
        )
        return cls(None, bootstrap=bootstrap, replay_store=replay_store)

    @property
    def ready(self) -> bool:
        """Whether the facade can serve paid routes."""
        return self._config is not None and self._client is not None

    @property
    def config(self) -> PaymentConfig:
        """Resolved configuration.

        Raises:
            ConfigError: If the facade has not been started yet.
        """
        if self._config is None:
            msg = "x402 is not started; await x402.startup() or pass lifespan=x402.lifespan to FastAPI"
            raise ConfigError(msg)
        return self._config

    def install(self, app: FastAPI) -> None:
        """Install the paid route class and the ``/.well-known/x402`` document.

        Must run **before** the application registers API routes: FastAPI
        resolves the route class at registration time, so a late install would
        silently leave routes unprotected.

        Args:
            app: Application to protect.

        Raises:
            ConfigError: If API routes already exist, or another :class:`X402`
                instance is installed on the same application.
        """
        router = app.router
        if self._is_installed_on(router.route_class):
            return
        if any(isinstance(route, APIRoute) for route in router.routes):
            msg = (
                "x402.install(app) must run before any API route is registered; "
                "move it next to the FastAPI() construction"
            )
            raise ConfigError(msg)
        router.route_class = self._route_class
        app.add_api_route(WELL_KNOWN_PATH, self.well_known, methods=["GET"], include_in_schema=False)
        self._apps.append(app)

    def install_router(self, router: APIRouter) -> None:
        """Install the paid route class on a router instead of an application.

        The ``/.well-known/x402`` document is application-level: call
        :meth:`install` on the app as well when the document is required.

        Args:
            router: Router whose subsequently registered routes are protected.

        Raises:
            ConfigError: If the router already has routes or belongs to another
                :class:`X402` instance.
        """
        if self._is_installed_on(router.route_class):
            return
        if router.routes:
            msg = "x402.install_router(router) must run before the router registers routes"
            raise ConfigError(msg)
        router.route_class = self._route_class

    def paid(
        self,
        price: PriceSource,
        *,
        per: str = "request",
        max_timeout_seconds: int | None = None,
        description: str | None = None,
        mime_type: str | None = None,
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Mark an endpoint as paid.

        Apply it **below** the route decorator so the price belongs to the
        endpoint FastAPI registers::

            @app.get("/report")
            @x402.paid("0.05")
            async def report() -> dict[str, str]: ...

        Args:
            price: Static price in human units (``str``, ``int`` or
                ``Decimal``) or a callable receiving the request.
            per: Billing unit. Only ``"request"`` is supported in 0.3.
            max_timeout_seconds: Per-route payment window.
            description: Per-route resource description.
            mime_type: Per-route response MIME type.

        Returns:
            The decorator.

        Raises:
            ConfigError: For a float price (rounding hazard), an unsupported
                ``per`` value or a non-numeric, non-callable price.
        """
        if per != "request":
            msg = f"per={per!r} is not supported; only 'request' billing exists in x402-sdk 0.3"
            raise ConfigError(msg)
        if isinstance(price, float):
            msg = "price must be str, int or Decimal, not float: pass a string such as '0.05'"
            raise ConfigError(msg)
        if not callable(price) and not isinstance(price, str | int | Decimal):  # pyright: ignore[reportUnnecessaryIsInstance]
            msg = f"price must be str, int, Decimal or a callable, not {type(price).__name__}"
            raise ConfigError(msg)
        if not callable(price):
            _validate_price(price)
        spec = _PaidSpec(
            price=price,
            max_timeout_seconds=max_timeout_seconds,
            description=description,
            mime_type=mime_type,
        )

        def decorator(endpoint: Callable[..., Any]) -> Callable[..., Any]:
            setattr(endpoint, _SPEC_ATTR, spec)
            return endpoint

        return decorator

    def on_event(self, handler: Callable[[PaymentEvent], Any]) -> Callable[[PaymentEvent], Any]:
        """Register a lifecycle hook; sync and async handlers are awaited.

        Handler exceptions are logged and swallowed: a merchant hook cannot
        fail a payment or change the response.

        Args:
            handler: Callable receiving :class:`PaymentEvent`.

        Returns:
            The same handler, so the method works as a decorator.
        """
        self._event_handlers.append(handler)
        return handler

    def on_settled(self, handler: Callable[[SettledEvent], Any]) -> Callable[[SettledEvent], Any]:
        """Register a hook called after a successful settlement.

        Args:
            handler: Callable receiving :class:`SettledEvent`.

        Returns:
            The same handler, so the method works as a decorator.
        """
        self._settled_handlers.append(handler)
        return handler

    async def startup(self) -> None:
        """Resolve the configuration and build the shared facilitator client.

        Bootstrap reads ``/x402/merchant`` and ``/x402/supported``, validates
        them and binds the resolved menu to every registered paid route. A
        facade built with :meth:`from_config` only re-creates its client.

        Raises:
            ConfigError: If the facilitator is unreachable, the account is
                unknown, or the advertised capabilities cannot be used.
        """
        if self.ready:
            return
        if self._config is not None:
            self._client = X402FacilitatorClient(self._config)
            self._rebind_routes()
            return
        bootstrap = self._bootstrap
        if bootstrap is None:  # pragma: no cover - defensive: neither config nor bootstrap
            msg = "x402 has neither a configuration nor bootstrap parameters"
            raise ConfigError(msg)
        client = X402FacilitatorClient(
            FacilitatorEndpoints(
                facilitator_url=bootstrap.facilitator_url,
                account_id=bootstrap.account_id,
                api_key=bootstrap.api_key,
                request_timeout_seconds=bootstrap.request_timeout_seconds,
            ),
        )
        try:
            supported = await client.supported()
            merchant = await client.merchant()
        except FacilitatorError as exc:
            await client.aclose()
            msg = f"x402 startup failed: the facilitator is unreachable or rejected the account ({exc})"
            raise ConfigError(msg) from exc
        try:
            config = build_config(
                merchant=merchant,
                supported=supported,
                account_id=bootstrap.account_id,
                api_key=bootstrap.api_key,
                facilitator_url=bootstrap.facilitator_url,
                requested_network=bootstrap.network,
                resource_url=bootstrap.resource_url,
                description=bootstrap.description,
                mime_type=bootstrap.mime_type,
                max_timeout_seconds=bootstrap.max_timeout_seconds,
                request_timeout_seconds=bootstrap.request_timeout_seconds,
            )
        except ConfigError:
            await client.aclose()
            raise
        client.rebind(config)
        self._config = config
        self._client = client
        self._rebind_routes()

    async def shutdown(self) -> None:
        """Close the shared facilitator client; paid routes then answer ``503``."""
        client, self._client = self._client, None
        if client is not None:
            await client.aclose()

    @asynccontextmanager
    async def lifespan(self, _app: FastAPI) -> AsyncGenerator[None]:
        """FastAPI lifespan that starts and stops the facade.

        Args:
            _app: The application (FastAPI passes it positionally; unused).

        Yields:
            Control back to the application.
        """
        await self.startup()
        try:
            yield
        finally:
            await self.shutdown()

    def well_known(self, request: Request) -> Response:
        """Describe every paid route at ``/.well-known/x402``.

        Args:
            request: Incoming request, used to build absolute resource URLs.

        Returns:
            The discovery document, or a ``503`` problem while unstarted.
        """
        if not self.ready:
            return self._problem(
                request,
                503,
                "facilitator_unavailable",
                "Payment service is not ready",
                _trace_id(request),
                retry_after=RETRY_AFTER_SECONDS,
            )
        seen: set[str] = set()
        resources: list[dict[str, Any]] = []
        for app in self._apps:
            for path, info in _paid_operations(app):
                if path in seen:
                    continue
                seen.add(path)
                resources.append({"path": path, "resource": _resource_url(request, path), **info})
        return JSONResponse({"x402Version": X402_VERSION, "resources": resources})

    async def handle_paid(self, route: PaymentRoute, request: Request, original: RouteHandler) -> Response:
        """Enforce payment around one request to a priced route.

        Args:
            route: The matched paid route (source of the price specification).
            request: Incoming request.
            original: FastAPI's own handler for the endpoint.

        Returns:
            The resource response with a ``PAYMENT-RESPONSE`` header, or an
            x402 ``402`` / RFC 7807 problem document.
        """
        trace_id = _trace_id(request)
        if not self.ready:
            if not self._not_ready_logged:
                self._not_ready_logged = True
                _LOGGER.error(
                    "x402_not_started",
                    extra={"trace_id": trace_id, "route": route.path_format},
                )
            return self._problem(
                request,
                503,
                "facilitator_unavailable",
                "Payment service is not ready",
                trace_id,
                retry_after=RETRY_AFTER_SECONDS,
            )
        try:
            offer = self._offer(route, request)
        except (AmountError, ConfigError) as exc:
            _LOGGER.exception("x402_offer_build_failed", extra={"trace_id": trace_id, "route": route.path_format})
            return self._problem(
                request,
                500,
                "configuration_error",
                "The payment configuration is invalid",
                trace_id,
                detail=str(exc),
            )
        signature = request.headers.get(HEADER_PAYMENT_SIGNATURE)
        if not signature:
            await self._emit(
                PaymentEvent(
                    name="payment_required",
                    trace_id=trace_id,
                    route=route.path_format,
                    network=self.config.network,
                    amount=offer.accepts[0].amount,
                    asset=self.config.token.address,
                ),
            )
            return payment_required_response(offer)
        return await self._charge(route, request, original, offer, signature=signature, trace_id=trace_id)

    async def _charge(  # noqa: PLR0913 - explicit named rejections and flow context
        self,
        route: PaymentRoute,
        request: Request,
        original: RouteHandler,
        offer: PaymentRequired,
        *,
        signature: str,
        trace_id: str,
    ) -> Response:
        """Decode, reserve, verify, run the resource, then settle."""
        started = time.perf_counter()
        requirements = offer.accepts[0]
        try:
            payload = decode_payment_signature_header(signature)
            validate_payload(payload, requirements, self.config)
        except PaymentError as exc:
            _LOGGER.warning(
                "x402_payment_invalid",
                extra={"trace_id": trace_id, "route": route.path_format, "reason": str(exc)},
            )
            await self._emit(
                PaymentEvent(
                    name="verify_failed",
                    trace_id=trace_id,
                    route=route.path_format,
                    outcome="payment_invalid",
                ),
            )
            return payment_required_response(offer, error="payment_invalid")

        authorization = payload.payload.authorization
        payment_id = derive_payment_id(
            network=requirements.network,
            payer=authorization.from_,
            nonce=authorization.nonce,
        )
        payment_request = build_payment_request(payload, requirements)
        rejection = await self._reserve(
            payment_id,
            requirements,
            request=request,
            trace_id=trace_id,
            route=route,
            offer=offer,
        )
        if rejection is not None:
            return rejection
        verification = await self._verify(
            payment_request,
            payment_id,
            trace_id,
            route=route,
            request=request,
            offer=offer,
        )
        if isinstance(verification, Response):
            await self._release(payment_id)
            return verification

        try:
            response = await original(request)
        except Exception:
            # The endpoint failed, so nothing is settled: free the authorization
            # and let FastAPI's exception handlers build the response.
            await self._release(payment_id)
            raise
        if response.status_code >= HTTP_CLIENT_ERROR:
            await self._release(payment_id)
            return response

        settlement = await self._settle(
            payment_request,
            payment_id,
            trace_id,
            route=route,
            request=request,
            offer=offer,
        )
        if isinstance(settlement, Response):
            await self._mark_failed(payment_id)
            return settlement

        await self._mark_settled(payment_id)
        response.headers[HEADER_PAYMENT_RESPONSE] = encode_payment_response_header(settlement)
        duration_ms = round((time.perf_counter() - started) * _MS_PER_SECOND, 3)
        _LOGGER.info(
            "x402_payment_settled",
            extra={
                "trace_id": trace_id,
                "payment_id": payment_id,
                "route": route.path_format,
                "network": requirements.network,
                "amount": requirements.amount,
                "asset": requirements.asset,
                "payer": verification.payer,
                "transaction": settlement.transaction,
                "duration_ms": duration_ms,
            },
        )
        await self._emit(
            PaymentEvent(
                name="settled",
                trace_id=trace_id,
                payment_id=payment_id,
                route=route.path_format,
                network=requirements.network,
                amount=requirements.amount,
                asset=requirements.asset,
                payer=verification.payer,
                outcome="settled",
                transaction=settlement.transaction,
                duration_ms=duration_ms,
            ),
        )
        await self._emit_settled(route, offer, settlement, verification.payer, payment_id)
        return response

    async def _reserve(  # noqa: PLR0913 - the flow passes its context explicitly
        self,
        payment_id: str,
        requirements: PaymentRequirements,
        *,
        request: Request,
        trace_id: str,
        route: PaymentRoute,
        offer: PaymentRequired,
    ) -> Response | None:
        """Reserve the authorization; return a rejection response or ``None``.

        Fails closed: when the store cannot answer, the payment is not served.
        """
        ttl_seconds = requirements.max_timeout_seconds + _RESERVATION_MARGIN_SECONDS
        try:
            ensure_reserved(
                await self._replay_store.reserve(payment_id, ttl_seconds=ttl_seconds),
                payment_id,
            )
        except ReplayError:
            _LOGGER.warning("x402_replay_rejected", extra={"trace_id": trace_id, "payment_id": payment_id})
            await self._emit(
                PaymentEvent(
                    name="replay_rejected",
                    trace_id=trace_id,
                    payment_id=payment_id,
                    route=route.path_format,
                    outcome="payment_already_used",
                ),
            )
            return payment_required_response(offer, error="payment_already_used")
        except Exception:
            _LOGGER.exception(
                "x402_replay_store_unavailable",
                extra={"trace_id": trace_id, "payment_id": payment_id},
            )
            return self._problem(
                request,
                503,
                "facilitator_unavailable",
                "Replay protection is unavailable",
                trace_id,
                retry_after=RETRY_AFTER_SECONDS,
            )
        return None

    async def _verify(  # noqa: PLR0913 - the flow passes its context explicitly
        self,
        payment_request: PaymentRequest,
        payment_id: str,
        trace_id: str,
        *,
        route: PaymentRoute,
        request: Request,
        offer: PaymentRequired,
    ) -> VerifyResponse | Response:
        """Call ``/verify``; return the verification or a rejection response."""
        try:
            verification = await self._facilitator().verify(payment_request)
        except (FacilitatorError, ValidationError):
            _LOGGER.exception(
                "x402_facilitator_error",
                extra={"trace_id": trace_id, "payment_id": payment_id, "stage": "verify"},
            )
            await self._emit(
                PaymentEvent(
                    name="facilitator_error",
                    trace_id=trace_id,
                    payment_id=payment_id,
                    route=route.path_format,
                    outcome="facilitator_unavailable",
                ),
            )
            return self._problem(
                request,
                503,
                "facilitator_unavailable",
                "The payment facilitator is unavailable",
                trace_id,
                retry_after=RETRY_AFTER_SECONDS,
            )
        if not verification.is_valid:
            # The upstream reason is logged, never echoed: it can carry chain
            # state and facilitator internals (ADR 0005).
            _LOGGER.warning(
                "x402_verify_rejected",
                extra={"trace_id": trace_id, "payment_id": payment_id, "reason": verification.invalid_reason},
            )
            await self._emit(
                PaymentEvent(
                    name="verify_failed",
                    trace_id=trace_id,
                    payment_id=payment_id,
                    route=route.path_format,
                    outcome=_safe_reason(verification.invalid_reason, "payment_invalid"),
                ),
            )
            return payment_required_response(offer, error="payment_invalid")
        await self._emit(
            PaymentEvent(
                name="verify_succeeded",
                trace_id=trace_id,
                payment_id=payment_id,
                route=route.path_format,
                network=payment_request.payment_requirements.network,
                amount=payment_request.payment_requirements.amount,
                asset=payment_request.payment_requirements.asset,
                payer=verification.payer,
                outcome="verified",
            ),
        )
        return verification

    async def _settle(  # noqa: PLR0913 - the flow passes its context explicitly
        self,
        payment_request: PaymentRequest,
        payment_id: str,
        trace_id: str,
        *,
        route: PaymentRoute,
        request: Request,
        offer: PaymentRequired,
    ) -> SettleResponse | Response:
        """Call ``/settle``; return the receipt or a rejection response."""
        try:
            settlement = await self._facilitator().settle(payment_request)
        except (FacilitatorError, ValidationError):
            _LOGGER.exception(
                "x402_facilitator_error",
                extra={"trace_id": trace_id, "payment_id": payment_id, "stage": "settle"},
            )
            await self._emit(
                PaymentEvent(
                    name="facilitator_error",
                    trace_id=trace_id,
                    payment_id=payment_id,
                    route=route.path_format,
                    outcome="facilitator_unavailable",
                ),
            )
            return self._problem(
                request,
                503,
                "facilitator_unavailable",
                "The payment facilitator is unavailable",
                trace_id,
                retry_after=RETRY_AFTER_SECONDS,
            )
        if not settlement.success:
            _LOGGER.error(
                "x402_settlement_failed",
                extra={"trace_id": trace_id, "payment_id": payment_id, "reason": settlement.error_reason},
            )
            await self._emit(
                PaymentEvent(
                    name="settlement_failed",
                    trace_id=trace_id,
                    payment_id=payment_id,
                    route=route.path_format,
                    outcome=_safe_reason(settlement.error_reason, "settlement_failed"),
                ),
            )
            return payment_required_response(offer, error="settlement_failed")
        return settlement

    def _offer(self, route: PaymentRoute, request: Request) -> PaymentRequired:
        """Build (or reuse) the ``402`` offer of one route."""
        spec = route.paid_spec
        if spec is None:  # pragma: no cover - only priced routes reach the flow
            msg = "handle_paid called for a route without a payment specification"
            raise ConfigError(msg)
        config = self.config
        price = _resolve_price(spec, request)
        resource_url = _resource_url(request)
        cache_key = (resource_url, str(price))
        cached = self._offers.get(cache_key)
        if cached is not None:
            return cached
        resource = build_resource_info(
            config,
            resource_url=resource_url,
            description=spec.description or route.summary or config.description,
            mime_type=spec.mime_type or config.mime_type,
        )
        offer = build_payment_required(
            config,
            price=price,
            resource=resource,
            max_timeout_seconds=spec.max_timeout_seconds,
        )
        self._offers[cache_key] = offer
        return offer

    def bind_route(self, route: PaymentRoute) -> None:
        """Register a priced route and publish its OpenAPI payment info.

        Called by :class:`PaymentRoute` when it is constructed; a priced
        endpoint registered on a route class this facade does not own is a
        configuration error elsewhere.
        """
        self._routes.append(route)
        self._publish_openapi(route)

    def _publish_openapi(self, route: PaymentRoute) -> None:
        """Attach ``x-payment-info`` to a route once the config is known."""
        config = self._config
        spec = route.paid_spec
        if config is None or spec is None:
            return
        if callable(spec.price):
            info: dict[str, Any] = {"price": "dynamic"}
        else:
            try:
                info = {"price": str(spec.price), "amount": build_amount(spec.price, config.token.decimals)}
            except AmountError as exc:
                msg = f"invalid price on route {route.path_format}: {exc}"
                raise ConfigError(msg) from exc
        info.update(
            {
                "network": config.network,
                "asset": config.token.address,
                "payTo": config.pay_to,
                "description": spec.description or route.summary,
                "mimeType": spec.mime_type or config.mime_type,
            },
        )
        route.openapi_extra = {**(route.openapi_extra or {}), "x-payment-info": info}

    def _rebind_routes(self) -> None:
        """Publish OpenAPI info after the configuration was resolved."""
        for route in self._routes:
            self._publish_openapi(route)

    def _is_installed_on(self, route_class: Any) -> bool:
        """Return whether ``route_class`` already belongs to this facade."""
        if not (isinstance(route_class, type) and issubclass(route_class, PaymentRoute)):
            return False
        if getattr(route_class, "x402_owner", None) is self:
            return True
        msg = "another X402 instance is already installed on this application or router"
        raise ConfigError(msg)

    def _facilitator(self) -> X402FacilitatorClient:
        """Return the shared client, creating it for a config-only facade."""
        if self._client is None:
            self._client = X402FacilitatorClient(self.config)
        return self._client

    async def _release(self, payment_id: str) -> None:
        """Free a reservation that did not reach settlement, allowing a retry."""
        await _store_call(self._replay_store.release, payment_id, "release", payment_id)

    async def _mark_failed(self, payment_id: str) -> None:
        """Keep a reservation whose settlement was rejected or failed."""
        await _store_call(self._replay_store.mark_failed, payment_id, "mark_failed", payment_id)

    async def _mark_settled(self, payment_id: str) -> None:
        """Record a settled authorization."""
        await _store_call(self._replay_store.mark_settled, payment_id, "mark_settled", payment_id)

    async def _emit_settled(
        self,
        route: PaymentRoute,
        offer: PaymentRequired,
        settlement: SettleResponse,
        payer: str | None,
        payment_id: str,
    ) -> None:
        """Deliver the ``settled`` convenience event to its hooks."""
        spec = route.paid_spec
        event = SettledEvent(
            payment_id=payment_id,
            transaction=settlement.transaction,
            payer=payer,
            route=route.path_format,
            price=str(spec.price) if spec is not None else offer.accepts[0].amount,
            network=offer.accepts[0].network,
            asset=offer.accepts[0].asset,
        )
        for handler in list(self._settled_handlers):
            await _run_hook(handler, event, "settled")

    async def _emit(self, event: PaymentEvent) -> None:
        """Deliver an event to every hook, isolating handler failures."""
        for handler in list(self._event_handlers):
            await _run_hook(handler, event, event.name)

    def _problem(  # noqa: PLR0913 - a problem document is built from named fields
        self,
        request: Request,
        status: int,
        code: str,
        title: str,
        trace_id: str,
        *,
        detail: str | None = None,
        retry_after: int | None = None,
    ) -> JSONResponse:
        """Build an RFC 7807 problem document (ADR 0005)."""
        body: dict[str, Any] = {
            "type": f"{_PROBLEM_TYPE_PREFIX}{code}",
            "title": title,
            "status": status,
            "detail": detail or title,
            "instance": request.url.path,
            "code": code,
            "trace_id": trace_id,
        }
        headers = None
        if retry_after is not None:
            body["retry_after"] = retry_after
            headers = {"Retry-After": str(retry_after)}
        return JSONResponse(body, status_code=status, headers=headers, media_type="application/problem+json")


def _paid_operations(app: FastAPI) -> list[tuple[str, dict[str, Any]]]:
    """Return ``(path, x-payment-info)`` for every paid operation of an app.

    The OpenAPI schema already resolves router prefixes, so discovery cannot
    drift from the operation documents tooling reads.
    """
    schema: dict[str, Any] = app.openapi()
    paths: dict[str, Any] = schema.get("paths", {})
    found: list[tuple[str, dict[str, Any]]] = []
    for path, operations in paths.items():
        if not isinstance(operations, dict):
            continue
        methods = cast("dict[str, Any]", operations)
        for operation in methods.values():
            if not isinstance(operation, dict):
                continue
            entries = cast("dict[str, Any]", operation)
            candidate = entries.get("x-payment-info")
            if not isinstance(candidate, dict):
                continue
            found.append((path, cast("dict[str, Any]", candidate)))
    return found


def _resolve_price(spec: _PaidSpec, request: Request) -> PriceValue:
    """Resolve a static or callable route price, rejecting floats."""
    if callable(spec.price):
        try:
            value = spec.price(request)
        except Exception as exc:
            msg = "the route price callable raised an error"
            raise ConfigError(msg) from exc
    else:
        value = spec.price
    if isinstance(value, float):
        msg = "the route price resolved to a float; return str, int or Decimal"
        raise ConfigError(msg)
    if not isinstance(value, str | int | Decimal):
        msg = f"the route price resolved to {type(value).__name__}; return str, int or Decimal"
        raise ConfigError(msg)
    return value


def _validate_price(price: str | int | Decimal) -> None:
    """Reject a price that cannot be parsed as a decimal number.

    Raises:
        ConfigError: If the price is not a finite decimal number.
    """
    try:
        value = Decimal(str(price))
    except InvalidOperation as exc:
        msg = f"price {price!r} is not a decimal number"
        raise ConfigError(msg) from exc
    if not value.is_finite():
        msg = f"price {price!r} is not a finite number"
        raise ConfigError(msg)


def _trace_id(request: Request) -> str:
    """Return the caller's ``X-Request-ID`` when it is safe, else a fresh id."""
    incoming = request.headers.get(_TRACE_ID_HEADER)
    if incoming is not None and _TRACE_ID_PATTERN.fullmatch(incoming):
        return incoming
    return uuid4().hex


def _safe_reason(value: str | None, default: str) -> str:
    """Map an upstream reason through the whitelist, else return ``default``."""
    if value is not None and value in _SAFE_REASONS:
        return value
    return default


def _resource_url(request: Request, path: str | None = None) -> str:
    """Build an absolute resource URL without the query string."""
    base = str(request.base_url).rstrip("/")
    return base + (path if path is not None else request.url.path)


async def _run_hook(handler: Callable[[Any], Any], event: Any, name: str) -> None:
    """Run one hook, awaiting it when needed and swallowing its failures."""
    try:
        result = handler(event)
        if inspect.isawaitable(result):
            await result
    except Exception:
        _LOGGER.exception("x402_event_handler_failed", extra={"event": name})


async def _store_call(method: Callable[[str], Awaitable[None]], payment_id: str, stage: str, key: str) -> None:
    """Call a replay-store mutation, logging a store failure as an error."""
    try:
        await method(payment_id)
    except Exception:
        _LOGGER.exception("x402_replay_store_failed", extra={"stage": stage, "payment_id": key})
