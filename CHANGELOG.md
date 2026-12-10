# Changelog

All notable changes to this project are documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).
During `0.x`, a **minor** release may break the public API (with a migration note);
a **patch** release never does. See
[ADR 0006](docs/adr/0006-versioning-and-support.md).

## [0.4.0] - 2026-12-09

### Changed

- Facilitator calls now authenticate with `Authorization: Bearer <api_key>`; the
  `X-Account-Id` header is gone. `PaymentConfig` requires `api_key`, and
  `X402.from_aneepay()` takes `api_key=` in addition to `account_id` (which is
  still checked against `/x402/merchant`). Migration: add `api_key=...` where you
  build the config or the facade.

## [0.3.0] - 2026-12-08

The `beta` milestone: a money-safe facade on top of the core, and the first release
whose classifier is Beta. `require_payment` and the wire format are unchanged, so a
0.1.x integration keeps working after the dependency floor moves.

### Added

- `x402_sdk.fastapi` — the framework layer (ADR 0001), shipped as the optional
  `[fastapi]` extra of the same distribution:
  - `PaymentRoute`, an `APIRoute` subclass that enforces payment for the endpoint it
    belongs to. Prices live on the route, so path parameters, router prefixes and
    mounted applications work without matching on `request.url.path`.
  - `X402.from_config()` (offline) and `X402.from_aneepay()` (account id only; the
    facilitator is called on startup), `install()` / `install_router()`,
    `@x402.paid(...)` with static or callable prices, and `per="request"` billing.
  - `lifespan`, `startup()` and `shutdown()`, plus a `ready` flag: an application that
    never starts the facade answers paid requests with `503` instead of a lazy
    bootstrap.
  - `on_event()` and `on_settled()` hooks. Handler failures are logged and swallowed,
    so a merchant hook cannot fail a payment.
  - `GET /.well-known/x402` and `x-payment-info` in the OpenAPI operation, both
    generated from the registered paid routes and carrying no secrets.
- Startup bootstrap from `GET /x402/merchant` and `GET /x402/supported`: account,
  network, recipient, token domain and `eip3009` capability are validated before any
  route can charge (ADR 0003).
- `X402FacilitatorClient.merchant()`, `FacilitatorEndpoints`, and
  `PaymentConfig.merchant_path` / `merchant_url` for that bootstrap.
- In-process replay protection for the facade (`x402_sdk.replay`): an authorization is
  reserved atomically by `(network, payer, nonce)` before verification and a second
  presentation is rejected with `402 payment_already_used`. `ReplayStore` is the seam
  for a shared store; `MemoryReplayStore` is the default.
- `ReplayError`, `SettlementError`, and the RFC 7807 problem documents used for
  facilitator outages (`503` with `Retry-After`) and internal failures.

### Changed

- Supported Python versions are now 3.11–3.14 (`requires-python = ">=3.11"`), per
  ADR 0006 §3. Python 3.10 reached end of life in October 2026.
- Every runtime dependency has an upper bound: `httpx>=0.27,<1`, `pydantic>=2.6,<3`,
  `starlette>=0.37,<2`. The `starlette` bound is `<2` rather than the `<1` written in
  ADR 0006 §4 because Starlette 1.x is the current line and FastAPI 0.165 requires
  `starlette>=1.6`; `<2` still stops a surprise major release.
- `x402_sdk.middleware` now shares its wire checks with the facade
  (`x402_sdk.enforcement`) instead of owning private copies. Behaviour is unchanged.
- The development extra installs `fastapi`, so CI exercises the facade on every
  supported Python version.

### Removed

- Python 3.10 support (classifiers, CI matrix, `requires-python`).

### Security

- Facilitator failure text (URL, HTTP body) no longer reaches a client of the facade:
  it is logged server-side and the caller receives a generic problem document.
- A facilitator outage or a replay-store outage is a `503`, never a `402`, so a
  client can tell "come back later" from "your payment is wrong".
- Payment payloads and signatures are never logged; request correlation uses a
  bounded `X-Request-ID` or a generated trace id.

## [0.1.1] - 2026-11-16

Engineering gates only: the library behaves exactly as `0.1.0` did, and the wire
contract test is unchanged.

### Added

- `CHANGELOG.md` following Keep a Changelog, with a maintained `Unreleased`
  section (ADR 0006 §9).
- Strict `pyright` type checking of `src/x402_sdk/**` in CI and in the release
  workflow (ADR 0006 §8).
- Coverage gate: `pytest-cov` with a 90% floor for the shipped modules. `uv run
  pytest` now always reports coverage, so local runs match CI.
- Dependency-bounds matrix in CI: the lowest supported versions of every
  dependency and the latest allowed versions are both tested.
- Clean wheel and sdist installation smoke tests in `publish.yml`, before the
  upload — the installed package is imported and its public surface exercised
  from the built artifacts, not from the checkout.
- `tests/test_deprecation.py`: enforces that the public API emits no
  `DeprecationWarning` and that deprecation warnings are errors in the suite
  (infrastructure for the ADR 0006 §5 policy).

### Changed

- Wire schemas declare camelCase names as `serialization_alias` /
  `validation_alias` instead of `alias`, so type checkers see the python field
  names in model constructors while the wire format stays camelCase. No wire
  output change; the contract test is untouched.
- `build_requirements` passes a `PaymentRequirementsExtra` instance instead of a
  plain dict; the serialized requirements are identical.
- Dev extra lower bounds raised to a combination that resolves:
  `pytest>=8.2` and `pytest-asyncio>=0.24` (pytest-asyncio `0.23.x` requires
  `pytest<8`, so the previous floor could not be installed together).
- Release workflow and quality workflow share the pinned uv version and run the
  same gates.
- `__version__` is `0.1.1`.

### Fixed

- `ruff format --check` drift in the ADR 0001 / ADR 0003 Python code samples.

## [0.1.0]

Initial public release: x402 wire v2 (`exact` scheme, EVM), `PaymentConfig`,
offer builders, header codecs, `require_payment` middleware, and the facilitator
client.

[Unreleased]: https://github.com/aneepay/aneepay-x402/compare/v0.1.1...HEAD
[0.1.1]: https://github.com/aneepay/aneepay-x402/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/aneepay/aneepay-x402/releases/tag/v0.1.0
