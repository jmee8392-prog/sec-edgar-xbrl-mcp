"""SEC EDGAR snapshot HTTP/MCP server with Apify billing and x402 v2 gating."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import os
from typing import Any, AsyncIterator, Callable

from apify import Actor
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

from src import x402_v2
from src.sec_edgar_snapshot import fetch_company_snapshots

try:
    from mcp.server.lowlevel import Server
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    from mcp.server.transport_security import TransportSecuritySettings
    import mcp.types as types
except Exception:  # pragma: no cover - allows importing server without mcp extras
    Server = None  # type: ignore[assignment]
    StreamableHTTPSessionManager = None  # type: ignore[assignment]
    TransportSecuritySettings = None  # type: ignore[assignment]
    types = None  # type: ignore[assignment]


_DEFAULT_USER_AGENT = "SECEdgarSnapshot/1.0 (ops@example.com)"
_TOOL_NAME = "get_sec_company_snapshots"

_mcp_call_context: contextvars.ContextVar[dict[str, Any]] = contextvars.ContextVar(
    "mcp_call_context", default={}
)


async def execute_snapshots(
    identifiers: list[str],
    max_filings_per_company: int = 5,
    *,
    request_id: str | None = None,
    bill_with_apify: bool = True,
    user_agent: str | None = None,
) -> dict[str, Any]:
    try:
        max_filings = max(1, min(25, int(max_filings_per_company)))
    except (TypeError, ValueError):
        max_filings = 5

    resolved_ua = (
        user_agent
        or os.getenv("SEC_USER_AGENT")
        or os.getenv("SEC_EDGAR_USER_AGENT")
        or _DEFAULT_USER_AGENT
    )
    results = await asyncio.to_thread(
        fetch_company_snapshots,
        identifiers,
        user_agent=resolved_ua,
        max_filings=max_filings,
    )

    items: list[dict[str, Any]] = []
    billed_count = 0
    unbilled_errors = 0

    for item in results:
        if item.get("status") == "OK" and item.get("billable") is True:
            if bill_with_apify:
                charge_res = await Actor.charge(
                    event_name="company-snapshot",
                    count=1,
                    request_id=request_id,
                    idempotency_key=f"{request_id or 'batch'}:{item['cik']}",
                )
                if charge_res.charged_count > 0:
                    items.append(item)
                    billed_count += 1
                if (
                    charge_res.event_charge_limit_reached
                    or charge_res.charged_count == 0
                ):
                    break
            else:
                items.append(item)
                billed_count += 1
        else:
            items.append(item)
            unbilled_errors += 1

    return {
        "items": items,
        "billingSummary": {
            "requested": len(identifiers),
            "billedCount": billed_count,
            "unbilledErrors": unbilled_errors,
        },
    }


def _x402_pay_to() -> str | None:
    return os.getenv("X402_PAY_TO") or None


def _x402_active() -> bool:
    return bool(_x402_pay_to()) and not bool(os.getenv("APIFY_IS_AT_HOME"))


def _payment_required_response(
    payment_required: dict[str, Any],
    reason: str | None = None,
) -> JSONResponse:
    body: dict[str, Any] = {
        "error": "payment_required",
        "x402Version": payment_required.get("x402Version", 2),
        "resource": payment_required.get("resource"),
        "accepts": payment_required.get("accepts", []),
    }
    if reason:
        body["reason"] = reason
    return JSONResponse(
        body,
        status_code=402,
        headers={
            "PAYMENT-REQUIRED": x402_v2.encode_payment_required(payment_required)
        },
    )


async def _verify_payment(
    payment_signature: str, payment_required: dict[str, Any]
) -> tuple[bool, str]:
    facilitator_url = os.getenv("X402_FACILITATOR_URL") or None
    return await x402_v2.verify_and_settle(
        payment_signature, payment_required, facilitator_url=facilitator_url
    )


async def _health_endpoint(request) -> JSONResponse:
    return JSONResponse({"status": "ready"})


async def _snapshots_endpoint(request) -> JSONResponse:
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"error": "invalid_body"}, status_code=400)

    identifiers = payload.get("identifiers")
    if not isinstance(identifiers, list) or not (1 <= len(identifiers) <= 50):
        return JSONResponse(
            {"error": "identifiers must be a list of 1 to 50 tickers or CIKs"},
            status_code=400,
        )
    identifiers = [str(identifier) for identifier in identifiers]

    raw_max = payload.get("maxFilingsPerCompany", 5)
    try:
        max_filings = max(1, min(25, int(raw_max)))
    except (TypeError, ValueError):
        max_filings = 5

    req_id = request.headers.get("X-Actor-Request-ID")
    bill_with_apify = True

    if _x402_active():
        pay_to = _x402_pay_to()
        assert pay_to is not None
        payment_required = x402_v2.build_payment_required_payload(
            "/v1/snapshots",
            pay_to,
            x402_v2.count_unique_identifiers(identifiers),
        )
        signature = request.headers.get("PAYMENT-SIGNATURE")
        if not signature:
            return _payment_required_response(payment_required)
        ok, reason = await _verify_payment(signature, payment_required)
        if not ok:
            return _payment_required_response(payment_required, reason)
        bill_with_apify = False

    result = await execute_snapshots(
        identifiers,
        max_filings,
        request_id=req_id,
        bill_with_apify=bill_with_apify,
    )
    return JSONResponse(result)


def _extract_mcp_call_arguments(messages: list[Any]) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        if message.get("method") != "tools/call":
            continue
        params = message.get("params")
        if not isinstance(params, dict):
            params = {}
        arguments = params.get("arguments")
        if not isinstance(arguments, dict):
            arguments = {}
        calls.append(arguments)
    return calls


def _mcp_tool_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "identifiers": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Stock tickers or SEC CIK numbers to look up.",
            },
            "maxFilingsPerCompany": {
                "type": "integer",
                "default": 5,
                "minimum": 1,
                "maximum": 25,
                "description": "Maximum recent filings to attach per company.",
            },
        },
        "required": ["identifiers"],
    }


def create_app() -> Starlette:
    async def on_list_tools(ctx, params):
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name=_TOOL_NAME,
                    description=(
                        "Return normalized SEC EDGAR company snapshots with annual "
                        "revenue, restated YoY growth, free cash flow, and recent filings."
                    ),
                    input_schema=_mcp_tool_schema(),
                )
            ]
        )

    async def on_call_tool(ctx, params):
        if params.name != _TOOL_NAME:
            return types.CallToolResult(
                content=[
                    types.TextContent(
                        type="text", text=f"Unknown tool: {params.name}"
                    )
                ],
                is_error=True,
            )

        arguments = params.arguments or {}
        raw_identifiers = arguments.get("identifiers")
        if not isinstance(raw_identifiers, list) or not (1 <= len(raw_identifiers) <= 50):
            return types.CallToolResult(
                content=[
                    types.TextContent(
                        type="text",
                        text="identifiers must be a list of 1 to 50 tickers or CIKs",
                    )
                ],
                is_error=True,
            )
        identifiers = [str(identifier) for identifier in raw_identifiers]
        try:
            max_filings = max(1, min(25, int(arguments.get("maxFilingsPerCompany", 5))))
        except (TypeError, ValueError):
            max_filings = 5

        call_ctx = _mcp_call_context.get()
        request_id = call_ctx.get("request_id")
        bill_with_apify = bool(call_ctx.get("bill_with_apify", True))

        result = await execute_snapshots(
            identifiers,
            max_filings,
            request_id=request_id,
            bill_with_apify=bill_with_apify,
        )
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(result))],
            is_error=False,
        )

    mcp_server = Server(
        "sec-edgar-xbrl-snapshot-mcp",
        on_list_tools=on_list_tools,
        on_call_tool=on_call_tool,
    )
    session_manager = StreamableHTTPSessionManager(
        app=mcp_server,
        stateless=True,
        json_response=True,
        security_settings=TransportSecuritySettings(
            enable_dns_rebinding_protection=False
        ),
    )

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        async with session_manager.run():
            yield

    async def mcp_asgi_app(scope, receive, send):
        if scope.get("type") != "http":
            await session_manager.handle_request(scope, receive, send)
            return

        body_parts: list[bytes] = []
        while True:
            event = await receive()
            if event.get("type") != "http.request":
                break
            body_parts.append(event.get("body", b""))
            if not event.get("more_body", False):
                break
        body = b"".join(body_parts)
        sent = False

        async def replay_receive():
            nonlocal sent
            if not sent:
                sent = True
                return {
                    "type": "http.request",
                    "body": body,
                    "more_body": False,
                }
            return {"type": "http.disconnect"}

        headers = Headers(scope=scope)
        req_id = headers.get("X-Actor-Request-ID")
        bill_with_apify = True

        parsed: Any = None
        if body:
            try:
                parsed = json.loads(body)
            except Exception:
                response = JSONResponse({"error": "invalid_json"}, status_code=400)
                await response(scope, replay_receive, send)
                return
        messages = parsed if isinstance(parsed, list) else [parsed]
        call_arguments = _extract_mcp_call_arguments(messages)
        is_tools_call = bool(call_arguments)

        if is_tools_call:
            for arguments in call_arguments:
                raw_identifiers = arguments.get("identifiers")
                if not isinstance(raw_identifiers, list) or not (1 <= len(raw_identifiers) <= 50):
                    response = JSONResponse(
                        {"error": "identifiers must be a list of 1 to 50 tickers or CIKs"},
                        status_code=400,
                    )
                    await response(scope, replay_receive, send)
                    return

        if is_tools_call and _x402_active():
            pay_to = _x402_pay_to()
            assert pay_to is not None
            identifiers: list[str] = []
            for arguments in call_arguments:
                raw_identifiers = arguments.get("identifiers") or []
                identifiers.extend(str(v) for v in raw_identifiers)
            payment_required = x402_v2.build_payment_required_payload(
                "/mcp",
                pay_to,
                x402_v2.count_unique_identifiers(identifiers),
            )
            signature = headers.get("PAYMENT-SIGNATURE")
            if not signature:
                response = _payment_required_response(payment_required)
                await response(scope, replay_receive, send)
                return
            ok, reason = await _verify_payment(signature, payment_required)
            if not ok:
                response = _payment_required_response(payment_required, reason)
                await response(scope, replay_receive, send)
                return
            bill_with_apify = False

        token = _mcp_call_context.set(
            {"request_id": req_id, "bill_with_apify": bill_with_apify}
        )
        try:
            await session_manager.handle_request(scope, replay_receive, send)
        finally:
            _mcp_call_context.reset(token)

    app = Starlette(
        lifespan=lifespan,
        routes=[
            Route("/", _health_endpoint, methods=["GET"]),
            Route("/health", _health_endpoint, methods=["GET"]),
            Route("/v1/snapshots", _snapshots_endpoint, methods=["POST"]),
            Mount("/mcp", app=mcp_asgi_app),
        ],
    )
    return app
