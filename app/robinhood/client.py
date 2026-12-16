import asyncio
from typing import Any
from weakref import WeakValueDictionary

import httpx2
from pydantic import AnyUrl

from mcp import Client
from mcp.client.auth import AuthorizationCodeResult, OAuthClientProvider
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import OAuthClientMetadata

from app.config import settings
from app.identity import current_user, owner_id
from app.robinhood.auth import JsonOAuthStorage
from app.robinhood.normalize import mcp_result_to_data
from app.robinhood.web_storage import DatabaseOAuthStorage


SCANNER_TOOLS = {
    "get_scans", "get_scanner_filter_specs", "create_scan", "run_scan",
    "update_scan_filters", "update_scan_config",
}


_connection_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


def connection_lock() -> asyncio.Lock:
    return _connection_locks.setdefault(owner_id(), asyncio.Lock())


class RobinhoodAuthRequired(RuntimeError):
    pass


def _exception_message(exc: BaseException) -> str:
    if isinstance(exc, BaseExceptionGroup):
        parts = [_exception_message(child) for child in exc.exceptions]
        parts = [part for part in parts if part]
        return " | ".join(parts) if parts else str(exc)
    return str(exc)


def _is_transient_mcp_error(exc: BaseException) -> bool:
    message = _exception_message(exc).lower()
    return any(
        token in message
        for token in (
            "sse stream ended without a response",
            "connection reset",
            "connection closed",
            "server disconnected",
            "timed out",
            "timeout",
        )
    )


async def _reauth_redirect(auth_url: str) -> None:
    raise RobinhoodAuthRequired("Reconnect your Robinhood Agentic account.")


async def _reauth_callback() -> AuthorizationCodeResult:
    raise RobinhoodAuthRequired(
        "Robinhood authorization callback is unavailable in unattended sync mode."
    )


class RobinhoodTradingMCP:
    """TradeHub's only market/account/order integration."""

    def __init__(self, url: str | None = None):
        self.url = url or settings.robinhood_mcp_url
        self.storage = JsonOAuthStorage(settings.robinhood_oauth_store)

    def _storage(self):
        if current_user.get():
            return DatabaseOAuthStorage()
        return self.storage

    def auth_state_exists(self) -> bool:
        return self._storage().exists()

    def _provider(self, storage) -> OAuthClientProvider:
        redirect_uri = settings.robinhood_oauth_redirect_uri
        if current_user.get():
            from app.robinhood.web import web_redirect_uri
            redirect_uri = web_redirect_uri()
        return OAuthClientProvider(
            server_url=self.url,
            client_metadata=OAuthClientMetadata(
                client_name="TradeHub",
                redirect_uris=[AnyUrl(redirect_uri)],
                grant_types=["authorization_code", "refresh_token"],
                response_types=["code"],
            ),
            storage=storage,
            redirect_handler=_reauth_redirect,
            callback_handler=_reauth_callback,
        )

    async def call_raw(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        if current_user.get() and (
            not tool_name.startswith("get_") and tool_name != "search" and tool_name not in SCANNER_TOOLS
        ):
            raise RuntimeError("This workspace supports brokerage reads and market scans.")
        return await self._request(tool_name, arguments)

    async def call(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        return mcp_result_to_data(await self.call_raw(tool_name, arguments))

    async def list_tools(self) -> Any:
        return await self._request()

    async def _request(self, tool_name: str | None = None, arguments: dict[str, Any] | None = None):
        if not settings.robinhood_mcp_enabled:
            raise RuntimeError("Robinhood MCP is disabled.")
        if current_user.get() and self.url != "https://agent.robinhood.com/mcp/trading":
            raise RuntimeError("Robinhood requires the official Trading MCP endpoint.")

        async with connection_lock(), asyncio.timeout(35):
            storage = self._storage()
            if not storage.exists():
                raise RobinhoodAuthRequired("Connect your Robinhood Agentic account.")
            if isinstance(storage, DatabaseOAuthStorage) and arguments and "account_number" in arguments:
                if str(arguments["account_number"]) != storage.account_number():
                    raise RobinhoodAuthRequired("The selected Robinhood account changed. Retry your request.")
            oauth = self._provider(storage)
            async with httpx2.AsyncClient(auth=oauth, timeout=15) as http_client:
                transport = streamable_http_client(self.url, http_client=http_client)
                async with Client(transport) as client:
                    if tool_name:
                        result = await client.call_tool(tool_name, arguments or {})
                        if getattr(result, "is_error", False):
                            raise RuntimeError(f"Robinhood tool {tool_name} returned an error.")
                        return result
                    return await client.list_tools()

    async def tool_catalog(self) -> dict[str, dict[str, Any]]:
        last_error: BaseException | None = None
        result = None
        for attempt in range(2):
            try:
                result = await self.list_tools()
                break
            except BaseException as exc:
                last_error = exc
                if attempt == 0 and _is_transient_mcp_error(exc):
                    await asyncio.sleep(0.35)
                    continue
                raise

        if result is None:
            if last_error is not None:
                raise last_error
            raise RuntimeError("Robinhood tool catalog failed without an exception.")

        catalog: dict[str, dict[str, Any]] = {}
        for tool in result.tools:
            schema = getattr(tool, "inputSchema", None)
            if schema is None:
                schema = getattr(tool, "input_schema", None)
            catalog[tool.name] = {
                "name": tool.name,
                "description": getattr(tool, "description", None),
                "input_schema": schema or {},
            }
        return catalog

    async def accounts(self) -> Any:
        return await self.call("get_accounts", {})

    async def portfolio(self) -> Any:
        return await self.call("get_portfolio", {})

    async def realized_pnl(self, arguments: dict[str, Any]) -> Any:
        return await self.call("get_realized_pnl", arguments)

    async def equity_positions(self, arguments: dict[str, Any] | None = None) -> Any:
        return await self.call("get_equity_positions", arguments or {})

    async def equity_quotes(self, arguments: dict[str, Any]) -> Any:
        return await self.call("get_equity_quotes", arguments)

    async def option_chains(self, arguments: dict[str, Any]) -> Any:
        return await self.call("get_option_chains", arguments)

    async def option_instruments(self, arguments: dict[str, Any]) -> Any:
        return await self.call("get_option_instruments", arguments)

    async def option_quotes(self, arguments: dict[str, Any]) -> Any:
        return await self.call("get_option_quotes", arguments)

    async def option_positions(self, arguments: dict[str, Any] | None = None) -> Any:
        return await self.call("get_option_positions", arguments or {})

    async def option_orders(self, arguments: dict[str, Any] | None = None) -> Any:
        return await self.call("get_option_orders", arguments or {})

    async def review_option_order(self, arguments: dict[str, Any]) -> Any:
        return await self.call("review_option_order", arguments)

    async def place_option_order(self, arguments: dict[str, Any]) -> Any:
        return await self.call("place_option_order", arguments)

    async def cancel_option_order(self, arguments: dict[str, Any]) -> Any:
        return await self.call("cancel_option_order", arguments)
