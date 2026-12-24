"""The tool server on the wire: the Model Context Protocol, with the MCP Python SDK.

    python -m harrowquay_tools.toolserver_mcp --port 8080      # streamable HTTP at /mcp

Agents connect over streamable HTTP with their JWT-SVID (audience "tool-server") as a bearer
token. The server verifies it, never passes it on, and calls the capability gateway with its
own identity as the agents' delegate (Chapter 11). Each tools/call carries the case and run it
belongs to in _meta, under the keys in platform/tools/tool-server.yaml.

The logic is in harrowquay_tools.toolserver; this module only translates. It needs the `mcp`
package, version 2.3 or later.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from typing import Any

import mcp_types as types
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.lowlevel.server import Server
from mcp.shared.exceptions import MCPError

from .tokens import TokenError, verify
from .toolserver import ProtocolError, ToolServer


def bearer_from_http(ctx: Any) -> str | None:
    """The verified bearer token of the HTTP request being handled."""
    token = get_access_token()
    return token.token if token else None


def build_server(tools: ToolServer, bearer: Callable[[Any], str | None] = bearer_from_http) -> Server:
    async def list_tools(ctx, params):
        try:
            listed = tools.list_tools(bearer(ctx))
        except ProtocolError as e:
            raise MCPError(e.code, e.message) from e
        return types.ListToolsResult(tools=[
            types.Tool(name=t["name"], title=t["title"], description=t["description"],
                       input_schema=t["inputSchema"],
                       annotations=types.ToolAnnotations(
                           read_only_hint=t["annotations"]["readOnlyHint"],
                           destructive_hint=t["annotations"]["destructiveHint"],
                           idempotent_hint=t["annotations"]["idempotentHint"],
                           open_world_hint=t["annotations"]["openWorldHint"]))
            for t in listed])

    async def call_tool(ctx, params):
        try:
            result = tools.call_tool(bearer(ctx), params.name, params.arguments, dict(params.meta or {}))
        except ProtocolError as e:
            raise MCPError(e.code, e.message) from e
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=c["text"]) for c in result["content"]],
            structured_content=result["structuredContent"], is_error=result["isError"])

    return Server("harrowquay-tool-server", version="1.0.0",
                  instructions="Business capabilities as tools. Reads change nothing; prepares are reversible "
                               "and expire; you cannot commit. Refusals say why.",
                  on_list_tools=list_tools, on_call_tool=call_tool)


class JwtSvidVerifier:
    """Accepts a bearer token only if it is a JWT-SVID for the tool server's audience."""

    def __init__(self, tools: ToolServer):
        self.tools = tools

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            claims = verify(token, self.tools.keys.identity, self.tools.config["audience"], self.tools.gateway.now())
        except TokenError:
            return None
        # Expiry is checked above against the platform clock, which the lab can set to a past Monday;
        # leaving expires_at unset stops the SDK checking it again against the wall clock.
        return AccessToken(token=token, client_id=claims["sub"], subject=claims["sub"], scopes=[],
                           claims=claims)


def http_app(tools: ToolServer, public_url: str):
    """A Starlette app serving MCP over streamable HTTP at /mcp, for agents with a JWT-SVID."""
    server = build_server(tools)
    return server.streamable_http_app(
        auth=AuthSettings(issuer_url="https://oidc.harrowquay.platform", resource_server_url=public_url,
                          validate_token_resource=False),          # the verifier checks the audience itself
        token_verifier=JwtSvidVerifier(tools), host="0.0.0.0", json_response=True)


def main(argv: list[str] | None = None) -> int:
    import uvicorn

    from .toolserver import _lab

    parser = argparse.ArgumentParser(prog="harrowquay_tools.toolserver_mcp")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--public-url", default="http://tool-server.hq-capability.svc.cluster.local:8080/mcp")
    args = parser.parse_args(argv)
    _, _, tools = _lab()
    uvicorn.run(http_app(tools, args.public_url), host="0.0.0.0", port=args.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
