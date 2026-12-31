"""
Escribe en stdout, como JSON, el nombre y los parámetros de cada tool del MCP de DSpace.

Corre con el `PYTHONPATH` de la imagen (`/app:/app/src`), sin conectarse a DSpace: lo usan
`tests/unit/test_dspace_mcp_contract.py` y la verificación de la imagen (quickstart de la spec 020).
"""

import asyncio
import json
import sys

from fastmcp import FastMCP
from packages.clients.dspace import DSpaceClient
from tools import register_all

mcp = FastMCP(name="contract")
register_all(mcp, DSpaceClient("http://dspace.test/server", "admin@test", "secreto"))
tools = asyncio.run(mcp.list_tools())
json.dump({tool.name: tool.parameters for tool in tools}, sys.stdout, indent=2, ensure_ascii=False, sort_keys=True)
