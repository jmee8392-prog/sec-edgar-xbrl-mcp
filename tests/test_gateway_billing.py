import base64
import json
from dataclasses import dataclass

import pytest
from starlette.testclient import TestClient

from src.server import create_app


@dataclass(frozen=True)
class FakeChargeResult:
    event_charge_limit_reached: bool
    charged_count: int
    chargeable_within_limit: dict[str, int | None]


def _fake_snapshots_fixture(identifiers, **kwargs):
    results = []
    seen = set()
    for raw in identifiers:
        norm = raw.strip().upper()
        if norm in {"AAPL", "CIK320193", "0000320193", "320193"}:
            if "0000320193" in seen:
                continue
            seen.add("0000320193")
            results.append(
                {
                    "query": raw,
                    "status": "OK",
                    "billable": True,
                    "cik": "0000320193",
                    "ticker": "AAPL",
                    "company_name": "Apple Inc.",
                    "recent_filings": [{"form": "10-K", "filingDate": "2024-11-01"}],
                    "annual_revenue_usd": 391_035_000_000,
                    "revenue_period_end": "2024-09-28",
                    "revenue_tag_used": "Revenues",
                    "revenue_yoy_pct": 2.02,
                    "annual_fcf_usd": 108_807_000_000,
                }
            )
        elif norm in {"MSFT", "0000789019", "CIK789019"}:
            if "0000789019" in seen:
                continue
            seen.add("0000789019")
            results.append(
                {
                    "query": raw,
                    "status": "OK",
                    "billable": True,
                    "cik": "0000789019",
                    "ticker": "MSFT",
                    "company_name": "MICROSOFT CORP",
                    "recent_filings": [{"form": "10-K", "filingDate": "2024-07-30"}],
                    "annual_revenue_usd": 245_122_000_000,
                    "revenue_period_end": "2024-06-30",
                    "revenue_tag_used": "Revenues",
                    "revenue_yoy_pct": 15.67,
                    "annual_fcf_usd": 74_071_000_000,
                }
            )
        else:
            results.append(
                {
                    "query": raw,
                    "status": "NOT_FOUND",
                    "billable": False,
                }
            )
    return results


def test_readiness_probe_and_health_have_zero_charges(monkeypatch):
    monkeypatch.delenv("X402_PAY_TO", raising=False)
    monkeypatch.delenv("APIFY_IS_AT_HOME", raising=False)
    charges = []

    async def fake_charge(**kwargs):
        charges.append(kwargs)
        return FakeChargeResult(False, kwargs.get("count", 1), {})

    monkeypatch.setattr("src.server.Actor.charge", fake_charge)

    app = create_app()
    with TestClient(app) as client:
        r1 = client.get("/", headers={"x-apify-container-server-readiness-probe": "1"})
        assert r1.status_code == 200
        assert r1.json()["status"] == "ready"

        r2 = client.get("/health")
        assert r2.status_code == 200
        assert r2.json()["status"] == "ready"

    assert charges == []


def test_multitenant_per_unit_billing_with_idempotency_and_unbilled_invalid(monkeypatch):
    monkeypatch.delenv("X402_PAY_TO", raising=False)
    monkeypatch.delenv("APIFY_IS_AT_HOME", raising=False)
    charges = []

    async def fake_charge(event_name: str, *, count: int = 1, idempotency_key: str | None = None, request_id: str | None = None):
        charges.append(
            {
                "event_name": event_name,
                "count": count,
                "idempotency_key": idempotency_key,
                "request_id": request_id,
            }
        )
        return FakeChargeResult(False, count, {"company-snapshot": 99})

    monkeypatch.setattr("src.server.Actor.charge", fake_charge)
    monkeypatch.setattr("src.server.fetch_company_snapshots", _fake_snapshots_fixture)

    app = create_app()
    with TestClient(app) as client:
        resp = client.post(
            "/v1/snapshots",
            headers={"X-Actor-Request-ID": "req-1"},
            json={"identifiers": ["AAPL", "CIK320193", "ZZZZ_INVALID"], "maxFilingsPerCompany": 3},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["billingSummary"]["billedCount"] == 1
        assert body["billingSummary"]["unbilledErrors"] == 1
        assert len(body["items"]) == 2
        assert body["items"][0]["cik"] == "0000320193"
        assert body["items"][1]["status"] == "NOT_FOUND"

    assert len(charges) == 1
    assert charges[0] == {
        "event_name": "company-snapshot",
        "count": 1,
        "idempotency_key": "req-1:0000320193",
        "request_id": "req-1",
    }


def test_charge_limit_reached_truncates_cleanly_without_500(monkeypatch):
    monkeypatch.delenv("X402_PAY_TO", raising=False)
    charges = []

    async def fake_charge(event_name: str, *, count: int = 1, idempotency_key: str | None = None, request_id: str | None = None):
        charges.append(idempotency_key)
        # First unit charges and hits limit
        return FakeChargeResult(True, 1, {"company-snapshot": 0})

    monkeypatch.setattr("src.server.Actor.charge", fake_charge)
    monkeypatch.setattr("src.server.fetch_company_snapshots", _fake_snapshots_fixture)

    app = create_app()
    with TestClient(app) as client:
        resp = client.post(
            "/v1/snapshots",
            headers={"X-Actor-Request-ID": "req-limit"},
            json={"identifiers": ["AAPL", "MSFT"]},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["billingSummary"]["billedCount"] == 1
        assert len(body["items"]) == 1
        assert body["items"][0]["ticker"] == "AAPL"

    assert charges == ["req-limit:0000320193"]


def test_mcp_streamable_http_lists_and_calls_tool_with_apify_billing(monkeypatch):
    monkeypatch.delenv("X402_PAY_TO", raising=False)
    charges = []

    async def fake_charge(event_name: str, *, count: int = 1, idempotency_key: str | None = None, request_id: str | None = None):
        charges.append((event_name, count, request_id, idempotency_key))
        return FakeChargeResult(False, count, {"company-snapshot": 50})

    monkeypatch.setattr("src.server.Actor.charge", fake_charge)
    monkeypatch.setattr("src.server.fetch_company_snapshots", _fake_snapshots_fixture)

    app = create_app()
    with TestClient(app) as client:
        list_resp = client.post(
            "/mcp",
            headers={"Accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert list_resp.status_code == 200
        tools = list_resp.json()["result"]["tools"]
        assert any(t["name"] == "get_sec_company_snapshots" for t in tools)
        assert charges == []

        call_resp = client.post(
            "/mcp",
            headers={
                "Accept": "application/json, text/event-stream",
                "X-Actor-Request-ID": "mcp-req-9",
            },
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "get_sec_company_snapshots",
                    "arguments": {"identifiers": ["AAPL", "BAD_TICKER"], "maxFilingsPerCompany": 2},
                },
            },
        )
        assert call_resp.status_code == 200
        result = call_resp.json()["result"]
        assert not result.get("isError", False)
        payload = json.loads(result["content"][0]["text"])
        assert payload["billingSummary"]["billedCount"] == 1
        assert payload["billingSummary"]["unbilledErrors"] == 1

    assert charges == [("company-snapshot", 1, "mcp-req-9", "mcp-req-9:0000320193")]


def test_x402_v2_gating_on_rest_and_mcp(monkeypatch):
    pay_to = "0x1111111111111111111111111111111111111111"
    monkeypatch.setenv("X402_PAY_TO", pay_to)
    monkeypatch.delenv("APIFY_IS_AT_HOME", raising=False)

    charges = []
    facilitator_calls = []

    async def fail_if_apify_charged(**kwargs):
        charges.append(kwargs)
        raise AssertionError("Actor.charge must not run for x402 direct callers")

    async def fake_facilitator_post(url: str, payload: dict):
        facilitator_calls.append((url, payload))
        if url.endswith("/verify"):
            return {"isValid": True}
        if url.endswith("/settle"):
            return {"success": True, "transaction": "0xsettled"}
        raise AssertionError(f"Unexpected facilitator url: {url}")

    monkeypatch.setattr("src.server.Actor.charge", fail_if_apify_charged)
    monkeypatch.setattr("src.x402_v2.post_json", fake_facilitator_post)
    monkeypatch.setattr("src.server.fetch_company_snapshots", _fake_snapshots_fixture)

    app = create_app()
    with TestClient(app) as client:
        # 1. MCP tools/list stays free under x402
        free_mcp = client.post(
            "/mcp",
            headers={"Accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert free_mcp.status_code == 200

        # 2. Unpaid REST call returns 402 with x402 v2 PAYMENT-REQUIRED header
        unpaid = client.post("/v1/snapshots", json={"identifiers": ["AAPL", "MSFT"]})
        assert unpaid.status_code == 402
        header_val = unpaid.headers.get("PAYMENT-REQUIRED")
        assert header_val
        decoded = json.loads(base64.b64decode(header_val).decode("utf-8"))
        assert decoded["x402Version"] == 2
        assert decoded["resource"] == "/v1/snapshots"
        assert len(decoded["accepts"]) == 1
        req_entry = decoded["accepts"][0]
        assert req_entry["scheme"] == "exact"
        assert req_entry["network"] == "eip155:8453"
        assert req_entry["amount"] == "10000"
        assert req_entry["asset"] == "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
        assert req_entry["payTo"] == pay_to
        assert req_entry["maxTimeoutSeconds"] == 60

        # 3. Unpaid MCP tools/call also returns 402
        unpaid_mcp = client.post(
            "/mcp",
            headers={"Accept": "application/json, text/event-stream"},
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "get_sec_company_snapshots",
                    "arguments": {"identifiers": ["AAPL", "MSFT"]},
                },
            },
        )
        assert unpaid_mcp.status_code == 402
        assert unpaid_mcp.headers.get("PAYMENT-REQUIRED")

        # 4. Paid REST call with PAYMENT-SIGNATURE passes facilitator verify+settle and returns 200
        sig_token = base64.b64encode(json.dumps({"x402Version": 2, "payload": {"sig": "0xabc"}}).encode("utf-8")).decode("ascii")
        paid = client.post(
            "/v1/snapshots",
            headers={"PAYMENT-SIGNATURE": sig_token},
            json={"identifiers": ["AAPL", "MSFT"]},
        )
        assert paid.status_code == 200
        assert len(paid.json()["items"]) == 2
        assert len(facilitator_calls) == 2
        assert facilitator_calls[0][0].endswith("/verify")
        assert facilitator_calls[1][0].endswith("/settle")

    assert charges == []


def test_mcp_input_bounds_malformed_json_and_x402_header_spoof_protection(monkeypatch):
    monkeypatch.setenv("X402_PAY_TO", "0x2222222222222222222222222222222222222222")
    monkeypatch.delenv("APIFY_IS_AT_HOME", raising=False)

    charges = []

    async def fail_charge(*args, **kwargs):
        charges.append(1)
        raise AssertionError("Apify charge must not fire")

    monkeypatch.setattr("src.server.Actor.charge", fail_charge)
    monkeypatch.setattr("src.server.fetch_company_snapshots", _fake_snapshots_fixture)

    app = create_app()
    with TestClient(app) as client:
        # 1. Malformed JSON to /mcp returns 400
        bad_json = client.post(
            "/mcp",
            headers={"Accept": "application/json, text/event-stream", "Content-Type": "application/json"},
            content=b"{broken-json",
        )
        assert bad_json.status_code == 400

        # 2. >50 identifiers on /mcp tools/call returns 400 with 0 charges
        too_many = client.post(
            "/mcp",
            headers={"Accept": "application/json, text/event-stream"},
            json={
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {"name": "get_sec_company_snapshots", "arguments": {"identifiers": [f"T{i}" for i in range(51)]}},
            },
        )
        assert too_many.status_code == 400

        # 3. Spoofing X-Actor-Request-ID outside Apify cannot bypass x402 402 challenge
        spoof_rest = client.post(
            "/v1/snapshots",
            headers={"X-Actor-Request-ID": "spoofed-actor-req"},
            json={"identifiers": ["AAPL"]},
        )
        assert spoof_rest.status_code == 402
        assert spoof_rest.headers.get("PAYMENT-REQUIRED")

        spoof_mcp = client.post(
            "/mcp",
            headers={
                "Accept": "application/json, text/event-stream",
                "X-Actor-Request-ID": "spoofed-actor-req",
            },
            json={
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {"name": "get_sec_company_snapshots", "arguments": {"identifiers": ["AAPL"]}},
            },
        )
        assert spoof_mcp.status_code == 402
        assert spoof_mcp.headers.get("PAYMENT-REQUIRED")

    assert charges == []
