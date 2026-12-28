"""
MCP Server connection pool.

Maintains warm ServerConnections per owner, tenant, URL, transport and auth fingerprint.
Connections are lazily created on first use and reused across tool calls.
If a connection goes stale, it is transparently replaced.
"""

import asyncio
import logging
import time
from typing import Dict, Optional, Tuple
from weakref import WeakValueDictionary

from services.runtime_scope import connection_key

from .mcp_client import ServerConnection

logger = logging.getLogger(__name__)

# How long (seconds) a connection can sit idle before we reconnect
_IDLE_TIMEOUT = 300  # 5 minutes


class _PoolEntry:
    """Internal bookkeeping for a pooled connection."""

    __slots__ = ("conn", "last_used")

    def __init__(self, conn: ServerConnection) -> None:
        self.conn = conn
        self.last_used: float = time.monotonic()

    def touch(self) -> None:
        self.last_used = time.monotonic()

    @property
    def idle_seconds(self) -> float:
        return time.monotonic() - self.last_used


class MCPConnectionPool:
    """Thread-safe pool of MCP ServerConnections keyed by (url, transport)."""

    def __init__(self, idle_timeout: float = _IDLE_TIMEOUT) -> None:
        self._pool: Dict[Tuple[str, str], _PoolEntry] = {}
        self._locks = WeakValueDictionary()
        self._max_connections = 128
        self._idle_timeout = idle_timeout
        self._global_lock = asyncio.Lock()

    async def _get_lock(self, key: Tuple[str, str]) -> asyncio.Lock:
        async with self._global_lock:
            for old_key, entry in list(self._pool.items()):
                lock = self._locks.get(old_key)
                if old_key != key and entry.idle_seconds >= self._idle_timeout and not (lock and lock.locked()):
                    self._pool.pop(old_key, None)
                    await self._close_entry(entry)
            lock = self._locks.get(key)
            if lock is None:
                lock = asyncio.Lock()
                self._locks[key] = lock
            return lock

    async def get_connection(
        self, server_url: str, transport_type: str = "sse", headers: Optional[dict] = None
    ) -> ServerConnection:
        """
        Return a warm, connected ServerConnection for the given URL/transport.
        Creates a new one on first call or if the old one is stale.
        """
        key = connection_key(server_url, transport_type, headers)
        lock = await self._get_lock(key)

        async with lock:
            entry = self._pool.get(key)

            # Reuse if still connected and not idle-timed-out
            if entry and entry.conn.connected and entry.idle_seconds < self._idle_timeout:
                entry.touch()
                logger.debug("Reusing scoped MCP connection")
                return entry.conn

            # Stale or missing — clean up old one if any
            if entry:
                logger.info(
                    "Replacing stale scoped MCP connection "
                    f"(idle {entry.idle_seconds:.0f}s, connected={entry.conn.connected})"
                )
                await self._close_entry(entry)

            # Create fresh connection
            conn = ServerConnection(server_url, transport_type=transport_type, headers=headers)
            connected = await conn.connect()
            if not connected:
                raise ConnectionError(f"Failed to connect to MCP server at {server_url}")

            async with self._global_lock:
                if key not in self._pool and len(self._pool) >= self._max_connections:
                    await conn.cleanup()
                    raise RuntimeError("MCP connection capacity reached; retry after idle connections expire")
                self._pool[key] = _PoolEntry(conn)
            logger.info("Pooled new scoped MCP connection (%s)", transport_type)
            return conn

    async def execute_tool(
        self, server_url: str, transport_type: str, tool_name: str, arguments: dict,
        headers: Optional[dict] = None, *, allow_retries: bool = True,
    ) -> dict:
        """
        High-level helper: get a pooled connection and execute a tool.
        On connection failure, retries once with a fresh connection when allowed.
        """
        if not allow_retries:
            conn = await self.get_connection(server_url, transport_type, headers=headers)
            return await conn.execute_tool(tool_name, arguments, retries=0)

        try:
            conn = await self.get_connection(server_url, transport_type, headers=headers)
            return await conn.execute_tool(tool_name, arguments)
        except (RuntimeError, ConnectionError, OSError):
            # Connection went bad between check and use — reconnect once
            logger.warning("Scoped MCP connection failed; reconnecting")
            key = connection_key(server_url, transport_type, headers)
            lock = await self._get_lock(key)
            async with lock:
                entry = self._pool.pop(key, None)
                if entry:
                    await self._close_entry(entry)

            conn = await self.get_connection(server_url, transport_type, headers=headers)
            return await conn.execute_tool(tool_name, arguments)

    async def list_tools(
        self, server_url: str, transport_type: str, headers: Optional[dict] = None
    ) -> list:
        """List tools available on the given MCP server via pooled connection."""
        conn = await self.get_connection(server_url, transport_type, headers=headers)
        return await conn.list_tools()

    async def read_resource(
        self, server_url: str, transport_type: str, uri: str, headers: dict | None = None
    ) -> dict:
        """Read an MCP resource via pooled connection.

        Same reconnection pattern as execute_tool().
        """
        try:
            conn = await self.get_connection(server_url, transport_type, headers=headers)
            return await conn.read_resource(uri)
        except (RuntimeError, ConnectionError, OSError):
            logger.warning("Scoped MCP resource connection failed; reconnecting")
            key = connection_key(server_url, transport_type, headers)
            lock = await self._get_lock(key)
            async with lock:
                entry = self._pool.pop(key, None)
                if entry:
                    await self._close_entry(entry)
            conn = await self.get_connection(server_url, transport_type, headers=headers)
            return await conn.read_resource(uri)

    async def close_all(self) -> None:
        """Close all pooled connections.  Safe to call on shutdown."""
        async with self._global_lock:
            for key, entry in list(self._pool.items()):
                await self._close_entry(entry)
            self._pool.clear()
            self._locks.clear()
            logger.info("MCP connection pool closed")

    @staticmethod
    async def _close_entry(entry: _PoolEntry) -> None:
        try:
            await entry.conn.cleanup()
        except Exception as e:
            logger.debug(f"Error closing pooled connection: {e}")

    @property
    def stats(self) -> dict:
        """Return diagnostic info about the pool."""
        return {
            "connections": len(self._pool),
            "details": {
                key[2]: {
                    "connected": entry.conn.connected,
                    "idle_seconds": round(entry.idle_seconds, 1),
                }
                for key, entry in self._pool.items()
            },
        }


# Module-level singleton
mcp_pool = MCPConnectionPool()


async def run_on_mcp_loop(coroutine):
    """Keep shared pooled transports on one loop while preserving request context."""
    from services.harness.runner import _get_mcp_loop
    loop = _get_mcp_loop()
    if asyncio.get_running_loop() is loop:
        return await coroutine
    future = asyncio.run_coroutine_threadsafe(coroutine, loop)
    return await asyncio.wrap_future(future)
