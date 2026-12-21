# SEC EDGAR Normalized XBRL Financials & Filings (`sec-edgar-xbrl-mcp`)

[![sec-edgar-xbrl MCP connector](https://glama.ai/mcp/connectors/io.github.jmee8392-prog/sec-edgar-xbrl/badges/score.svg)](https://glama.ai/mcp/connectors/io.github.jmee8392-prog/sec-edgar-xbrl)

Zero-cookie, pure-HTTP **SEC EDGAR Normalized Company Snapshot** service pulling deterministic 10-K annual revenue, restated YoY growth, Free Cash Flow (`OCF - CapEx`), and recent filings directly from official `data.sec.gov` JSON endpoints.

- **Glama Connector:** [io.github.jmee8392-prog/sec-edgar-xbrl](https://glama.ai/mcp/connectors/io.github.jmee8392-prog/sec-edgar-xbrl)
- **Apify Store:** [steadyedgar/sec-edgar-xbrl-snapshot-mcp](https://apify.com/steadyedgar/sec-edgar-xbrl-snapshot-mcp)
- **Official MCP Registry:** `io.github.jmee8392-prog/sec-edgar-xbrl`

## Quick Connect

### Claude Code
```bash
claude mcp add --transport http steadyedgar-sec-edgar \
  https://steadyedgar--sec-edgar-xbrl-snapshot-mcp.apify.actor/mcp \
  --header "Authorization: Bearer <APIFY_TOKEN>"
```

### Cursor / Claude Desktop (`mcp.json`)
```json
{
  "mcpServers": {
    "steadyedgar-sec-edgar": {
      "type": "streamable-http",
      "url": "https://steadyedgar--sec-edgar-xbrl-snapshot-mcp.apify.actor/mcp",
      "headers": {
        "Authorization": "Bearer <APIFY_TOKEN>"
      }
    }
  }
}
```

### OpenAI Codex (`~/.codex/config.toml`)
```toml
[mcp_servers.steadyedgar_sec_edgar]
url = "https://steadyedgar--sec-edgar-xbrl-snapshot-mcp.apify.actor/mcp"
bearer_token_env_var = "APIFY_TOKEN"
```

### Local Self-Host (`uv run`)
Requires Python 3.11+ and a compliant SEC `User-Agent` containing a contact email address:
```bash
git clone https://github.com/jmee8392-prog/sec-edgar-xbrl-mcp.git
cd sec-edgar-xbrl-mcp
APIFY_META_ORIGIN=STANDBY \
  SEC_USER_AGENT="MyApp/1.0 (ops@example.com)" \
  ACTOR_WEB_SERVER_PORT=8080 \
  uv run python -m src.main
```
Local MCP endpoint: `http://127.0.0.1:8080/mcp` (optional `X402_PAY_TO=0x...` enables sovereign `x402` v2 Base USDC gating).

## Execution Modes & Pricing

Runs from one transport-agnostic Python core (`src/sec_edgar_snapshot.py`) across three modes:

1. **Apify Server Actor (Standby Mode + MCP Streamable HTTP + Pay-Per-Event)** exposing `/mcp` and `POST /v1/snapshots`.
2. **Apify Standard Batch Run** (`APIFY_META_ORIGIN != "STANDBY"`) reading `Actor.get_input()` and pushing items to the default dataset.
3. **Direct Sovereign `x402` v2 HTTP Mode** returning `402 Payment Required` with the v2 `PAYMENT-REQUIRED` header (CAIP-2 `eip155:8453` Base USDC) when `X402_PAY_TO` is configured for unauthenticated direct callers.

| Event | Condition | Price (USD) | Base USDC (6 decimals) |
| --- | --- | --- | --- |
| `company-snapshot` | `status == "OK"` and `billable == True` (deduplicated per unique CIK) | `$0.005` | `5000` atomic units |
| Unknown / Invalid / Upstream Error | `status != "OK"` or `billable == False` | `$0.00` (unbilled) | `0` |
| Readiness / Discovery | `GET /`, `GET /health`, MCP `initialize` / `tools/list` / `ping` | `$0.00` (free) | `0` |

Tool exposed: `get_sec_company_snapshots(identifiers: list[str], maxFilingsPerCompany: int = 5)`.

## Local Tests

```bash
uv venv .venv && source .venv/bin/activate
uv pip install -e ".[dev]"
export SEC_USER_AGENT="SteadyEdgar/1.0 (ops@example.com)"
pytest -v
```
