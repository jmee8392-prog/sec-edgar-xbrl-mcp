# SEC EDGAR Normalized XBRL Financials & Filings (`sec-edgar-xbrl-mcp`)

Zero-cookie, pure-HTTP **SEC EDGAR Normalized Company Snapshot** service pulling deterministic 10-K annual revenue, restated YoY growth, Free Cash Flow (`OCF - CapEx`), and recent filings directly from official `data.sec.gov` JSON endpoints.

Runs from one transport-agnostic Python core (`src/sec_edgar_snapshot.py`) across three modes:

1. **Apify Server Actor (Standby Mode + MCP Streamable HTTP + Pay-Per-Event)** exposing `/mcp` and `POST /v1/snapshots`.
2. **Apify Standard Batch Run** (`APIFY_META_ORIGIN != "STANDBY"`) reading `Actor.get_input()` and pushing items to the default dataset.
3. **Direct Sovereign `x402` v2 HTTP Mode** returning `402 Payment Required` with the v2 `PAYMENT-REQUIRED` header (CAIP-2 `eip155:8453` Base USDC) when `X402_PAY_TO` is configured for unauthenticated direct callers.

## Pay-Per-Event Pricing

| Event | Condition | Price (USD) | Base USDC (6 decimals) |
| --- | --- | --- | --- |
| `company-snapshot` | `status == "OK"` and `billable == True` (deduplicated per unique CIK) | `$0.005` | `5000` atomic units |
| Unknown / Invalid / Upstream Error | `status != "OK"` or `billable == False` | `$0.00` (unbilled) | `0` |
| Readiness / Discovery | `GET /`, `GET /health`, MCP `initialize` / `tools/list` / `ping` | `$0.00` (free) | `0` |

## Setup & Local Development

Requires Python 3.11+ and a compliant SEC `User-Agent` containing a contact email address (`SEC_USER_AGENT`).

```bash
uv venv .venv
source .venv/bin/activate
uv pip install -e ".[dev]"

export SEC_USER_AGENT="SteadyEdgar/1.0 (ops@example.com)"
pytest -q
```

### Environment Variables

- `SEC_USER_AGENT` (or `SEC_EDGAR_USER_AGENT`): Required SEC contact `User-Agent` (e.g., `MyApp/1.0 (ops@example.com)`).
- `APIFY_META_ORIGIN`: Set to `"STANDBY"` to launch the Uvicorn HTTP/MCP server on `ACTOR_WEB_SERVER_PORT` (default `8080`).
- `X402_PAY_TO`: EVM recipient address enabling `x402` v2 Base USDC gating for direct callers (inactive when `X-Actor-Request-ID` or `APIFY_IS_AT_HOME` is present).
- `FACILITATOR_URL` (or `X402_FACILITATOR_URL`): Facilitator base URL for `/verify` and `/settle` (default `https://x402.org/facilitator`).

## MCP Client Configuration

Point any Streamable HTTP MCP client at `/mcp`:

```json
{
  "mcpServers": {
    "sec-edgar-xbrl": {
      "type": "streamable-http",
      "url": "https://steadyedgar--sec-edgar-xbrl-snapshot-mcp.apify.actor/mcp",
      "headers": {
        "Authorization": "Bearer <APIFY_TOKEN>"
      }
    }
  }
}
```

Tool exposed: `get_sec_company_snapshots(identifiers: list[str], maxFilingsPerCompany: int = 5)`.

## `curl` Examples

### Readiness Probe

```bash
curl -s http://127.0.0.1:8080/health
```

### REST Snapshot Request (`POST /v1/snapshots`)

```bash
curl -s -X POST http://127.0.0.1:8080/v1/snapshots \
  -H "Content-Type: application/json" \
  -H "X-Actor-Request-ID: req-123" \
  -d '{"identifiers": ["AAPL", "MSFT"], "maxFilingsPerCompany": 5}'
```

### MCP Discovery & Tool Call (`POST /mcp`)

```bash
curl -s -X POST http://127.0.0.1:8080/mcp \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'

curl -s -X POST http://127.0.0.1:8080/mcp \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -H "X-Actor-Request-ID: req-456" \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"get_sec_company_snapshots","arguments":{"identifiers":["AAPL"],"maxFilingsPerCompany":3}}}'
```

### Sovereign `x402` v2 Payment Challenge

When `X402_PAY_TO` is set and no Apify request context is present, unpaid calls return HTTP `402` with a base64-encoded `PAYMENT-REQUIRED` header (`x402Version: 2`, `network: "eip155:8453"`, `asset: "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"`). Resend the request with a valid `PAYMENT-SIGNATURE` header to verify and settle via the configured facilitator.
