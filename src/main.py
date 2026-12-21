"""Actor entry point for SEC EDGAR snapshot MCP server."""

from __future__ import annotations

import asyncio
import os

import uvicorn
from apify import Actor

from src.server import create_app, execute_snapshots


async def main() -> None:
    async with Actor:
        if os.getenv("APIFY_META_ORIGIN") == "STANDBY":
            port = int(os.getenv("ACTOR_WEB_SERVER_PORT", "8080"))
            config = uvicorn.Config(
                create_app(),
                host="0.0.0.0",
                port=port,
                log_level="info",
            )
            server = uvicorn.Server(config)
            await server.serve()
            return

        actor_input = await Actor.get_input() or {}
        identifiers = actor_input.get("identifiers") or ["AAPL"]
        max_filings = actor_input.get("maxFilingsPerCompany", 5)
        result = await execute_snapshots(identifiers, max_filings)
        items = result.get("items", []) if isinstance(result, dict) else result
        await Actor.push_data(items)


if __name__ == "__main__":
    asyncio.run(main())
