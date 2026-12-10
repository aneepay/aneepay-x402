# aneepay-x402

[![PyPI](https://img.shields.io/pypi/v/aneepay-x402.svg?style=flat-square)](https://pypi.org/project/aneepay-x402/)
[![Python](https://img.shields.io/pypi/pyversions/aneepay-x402.svg?style=flat-square)](https://pypi.org/project/aneepay-x402/)
[![License](https://img.shields.io/pypi/l/aneepay-x402.svg?style=flat-square)](LICENSE)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)

Merchant-side Python SDK for the [AneePay](https://aneepay.com) x402 gateway and
facilitator. It turns an ASGI resource server into a paid API: answer
`402 Payment Required` with a machine-readable offer, verify the client's EIP-3009
signature through the facilitator, run the handler, and settle on-chain. No private
keys and no custody — the client wallet signs, the facilitator broadcasts.

> **Beta (0.3.0).** x402 wire **v2 only**, scheme `exact`, EVM networks only
> (`eip155:<chainId>`), Python 3.11–3.14. The API and error messages may change
> before 1.0; the known gaps are listed in
> [Behavior and caveats](https://docs.aneepay.com/x402/behavior/).

## Documentation

The full documentation lives at **[docs.aneepay.com/x402](https://docs.aneepay.com/x402/)**.
Start where you are:

| If you want to…                            | Read                                                                              |
| ------------------------------------------ | --------------------------------------------------------------------------------- |
| Understand the protocol and the headers    | [Protocol and wire](https://docs.aneepay.com/x402/protocol-and-wire/)              |
| Get a paid route running                   | [SDK quickstart](https://docs.aneepay.com/x402/quickstart-sdk/)                    |
| Use the FastAPI facade in production       | [FastAPI integration](https://docs.aneepay.com/x402/fastapi/)                      |
| Look up a class, function or wire model    | [SDK reference](https://docs.aneepay.com/x402/sdk-reference/)                      |
| Know what the integration guarantees       | [Behavior and caveats](https://docs.aneepay.com/x402/behavior/)                    |
| Call the facilitator directly              | [Facilitator API](https://docs.aneepay.com/x402/facilitator-api/)                  |
| Understand the on-chain settlement model   | [Gateway contracts](https://docs.aneepay.com/x402/gateway-contracts/)              |
| Mock the facilitator in your tests         | [Testing](https://docs.aneepay.com/x402/testing/)                                  |
| Review the threat model                    | [Security](https://docs.aneepay.com/x402/security/)                                |
| Debug a failure                            | [Troubleshooting](https://docs.aneepay.com/x402/troubleshooting/)                  |
| Build or release the SDK itself            | [SDK development](https://docs.aneepay.com/x402/sdk-development/)                  |

Architecture decisions for this package are recorded in [`docs/adr`](docs/adr/README.md).

> This package is **not** the upstream [`x402`](https://pypi.org/project/x402/) Python
> client library. It speaks the same protocol but targets the AneePay facilitator
> (extra per-merchant API-key auth with scopes, `/x402/*` endpoints).

## Installation

```bash
pip install "aneepay-x402[fastapi]"
```

Without the extra (`pip install aneepay-x402`) you get the protocol core and the
Starlette-style middleware; importing `x402_sdk.fastapi` then raises an `ImportError`
that names the extra.

## Quickstart

```python
from fastapi import FastAPI
from x402_sdk.fastapi import X402

x402 = X402.from_aneepay(
    account_id="00000000-0000-4000-8000-000000000001",
    api_key="ak_0123abcd_your_secret_key",
)
app = FastAPI(lifespan=x402.lifespan)
x402.install(app)


@app.get("/premium")
@x402.paid("0.05")
async def premium() -> dict[str, str]:
    return {"data": "paid content"}
```

Three rules:

- `install()` runs **before** routes are registered.
- `@x402.paid(...)` sits **below** the route decorator.
- Prices are `str`, `int` or `Decimal` — **never** floats.

On startup the facade fetches the network, gateway clone address and token domain from
`GET /x402/merchant`; `X402.from_config(PaymentConfig(...))` is the offline equivalent
for tests and pre-provisioned deployments.

### Core middleware (non-FastAPI ASGI)

The protocol core is framework-agnostic. `require_payment` returns a Starlette-style
dispatch, so it plugs into any `BaseHTTPMiddleware` stack:

```python
from x402_sdk import build_payment_required, require_payment

offer = build_payment_required(payments, price="0.01")


@app.middleware("http")
async def x402_middleware(request, call_next):
    if request.url.path != "/premium":
        return await call_next(request)
    return await require_payment(payments, offer)(request, call_next)
```

Route filtering is your job: `require_payment` enforces the offer for every request it
sees. See the [SDK reference](https://docs.aneepay.com/x402/sdk-reference/#middleware)
for the full contract.

## Scope

| Supported                              | Not supported in 0.3                                   |
| -------------------------------------- | ------------------------------------------------------ |
| x402 wire v2, scheme `exact`           | Wire v1, other schemes                                 |
| EVM networks (`eip155:<chainId>`)      | Non-EVM chains                                         |
| Payments in any ERC-20 with EIP-3009   | Tokens without EIP-3009                                |
| Per-request pricing                    | Metered (`per="token"`) billing, refunds, compensation |
| EIP-3009 signature verification        | Card/bank rails, custody                               |

A multi-worker deployment needs a shared `ReplayStore`: the default
`MemoryReplayStore` is process-local. The handler runs before settlement, so paid
handlers must be idempotent.

## Development

```bash
uv sync --extra dev
uv run ruff check .
uv run ruff format --check .
uv run pyright
uv run pytest        # offline; 90% coverage gate, warnings are errors
```

CI runs the same gates on Python 3.11–3.14, with the `fastapi` extra and both the
lowest and highest allowed dependency versions. Releases are cut from `v*` tags via
PyPI trusted publishing. Details:
[SDK development](https://docs.aneepay.com/x402/sdk-development/).

## Security

The SDK never sees a private key and stores no funds. `token.name`/`version` are
signed EIP-712 domain fields, not labels; amounts must be computed with
`build_amount`, not concatenated from floats. Report vulnerabilities through GitHub
private vulnerability reporting as described in [`SECURITY.md`](SECURITY.md) — never
a public issue.

## License

MIT — see [`LICENSE`](LICENSE).
