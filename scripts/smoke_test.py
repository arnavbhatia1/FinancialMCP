"""Start an installed ``financial-mcp`` over stdio and check it answers.

Run against a freshly installed build, so dependency breakage is caught before
it is published. Needs no network: it lists tools and makes one local call.

    python scripts/smoke_test.py /path/to/venv/bin/financial-mcp
"""

import asyncio
import json
import os
import sys
import tempfile

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def check(command: str) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        params = StdioServerParameters(
            command=command,
            env={**os.environ, "FINANCIAL_MCP_DB_PATH": os.path.join(tmp, "smoke.db")},
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = (await session.list_tools()).tools
                result = await session.call_tool("list_portfolios", {})
                assert json.loads(result.content[0].text) == {"count": 0, "portfolios": []}
    assert len(tools) >= 43, f"only {len(tools)} tools registered"
    print(f"ok: {len(tools)} tools")


if __name__ == "__main__":
    asyncio.run(asyncio.wait_for(check(sys.argv[1]), timeout=60))
