"""
Streamable HTTP transport client for MCP (Model Context Protocol).
This implements the Streamable HTTP transport as defined in MCP specification 2025-06-18.
"""

import asyncio
import json
import logging
import uuid
from typing import Any, Dict, List, Optional, AsyncIterator, Union
import aiohttp
from mcp.types import JSONRPCMessage, JSONRPCRequest, JSONRPCResponse, JSONRPCNotification

logger = logging.getLogger(__name__)

_DEFAULT_PROTOCOL_VERSION = "2025-06-18"
_FALLBACK_PROTOCOL_VERSION = "2025-11-25"


class _UnsupportedProtocolVersionError(Exception):
    "Retryable initialization protocol rejection."


def _supports_fallback(error_text: str, requested_version: str) -> bool:
    try:
        # Reject the non-JSON NaN and Infinity constants accepted by default.
        payload = json.loads(error_text, parse_constant=int)
    except (ValueError, RecursionError):
        return False

    if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
        return False
    response_id = payload.get("id")
    # Transport-level errors can use a null or synthetic JSON-RPC id.
    if (
        "id" not in payload
        or (response_id is not None and (
            isinstance(response_id, bool) or not isinstance(response_id, (str, int))
        ))
        or "result" in payload
    ):
        return False
    error = payload.get("error")
    if (
        not isinstance(error, dict)
        or not isinstance(error.get("code"), int)
        or error["code"] != -32022
        or error.get("message") != "Unsupported protocol version"
    ):
        return False
    data = error.get("data")
    if not isinstance(data, dict):
        return False
    supported = data.get("supported")
    return (
        isinstance(supported, list)
        and all(isinstance(version, str) for version in supported)
        and _FALLBACK_PROTOCOL_VERSION in supported
        and data.get("requested", requested_version) == requested_version
    )


class StreamableHTTPSession:
    """
    MCP client session using Streamable HTTP transport.
    
    Implements the Streamable HTTP transport as specified in:
    https://modelcontextprotocol.io/specification/2025-06-18/basic/transports#streamable-http
    """
    
    def __init__(self, endpoint_url: str, extra_headers: Optional[Dict[str, str]] = None):
        """
        Initialize the Streamable HTTP session.
        
        Args:
            endpoint_url: The MCP server endpoint URL
            extra_headers: Optional extra headers (e.g. Authorization) sent on
                every request to the server.
        """
        self.endpoint_url = endpoint_url
        self.session_id: Optional[str] = None
        self.protocol_version = _DEFAULT_PROTOCOL_VERSION
        self.request_id_counter = 0
        self._client_session: Optional[aiohttp.ClientSession] = None
        self._initialized = False
        self._extra_headers: Dict[str, str] = dict(extra_headers or {})
        
    async def __aenter__(self):
        """Async context manager entry."""
        await self._ensure_client_session()
        return self
        
    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """Async context manager exit."""
        await self.close()
        
    async def _ensure_client_session(self):
        """Ensure aiohttp ClientSession is created."""
        if self._client_session is None:
            # Disable automatic redirect following to prevent POST->GET conversion
            # MCP spec requires POST for all JSON-RPC messages
            self._client_session = aiohttp.ClientSession(
                auto_decompress=True,
                trust_env=True
            )
            
    async def close(self):
        """Close the HTTP session."""
        if self._client_session:
            await self._client_session.close()
            self._client_session = None
            
    def _get_headers(self) -> Dict[str, str]:
        """Get standard headers for MCP HTTP requests."""
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": self.protocol_version,
        }
        
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        if self._extra_headers:
            headers.update({
                name: value for name, value in self._extra_headers.items()
                if name.lower() != "mcp-protocol-version"
            })

        return headers

    def _next_request_id(self) -> str:
        """Generate next request ID."""
        self.request_id_counter += 1
        return str(self.request_id_counter)
        
    async def send_request(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        Send a JSON-RPC request and get response.
        
        Args:
            method: The JSON-RPC method name
            params: Optional parameters for the method
            
        Returns:
            The JSON-RPC response result
            
        Raises:
            Exception: If the request fails or returns an error
        """
        await self._ensure_client_session()
        
        # Create JSON-RPC request
        request = {
            "jsonrpc": "2.0",
            "id": self._next_request_id(),
            "method": method,
        }
        
        if params is not None:
            request["params"] = params
            
        logger.debug(f"Sending MCP request: {method}")
        logger.info(f"MCP HTTP: POST {self.endpoint_url} - method={method}")
        
        try:
            async with self._client_session.post(
                self.endpoint_url,
                json=request,
                headers=self._get_headers(),
                allow_redirects=False  # Prevent redirect from converting POST to GET
            ) as response:
                
                logger.info(f"MCP HTTP: Response status={response.status}, content-type={response.headers.get('Content-Type', 'unknown')}")
                
                # Check for HTTP errors
                if response.status >= 400:
                    error_text = await response.text()
                    error_message = f"HTTP {response.status}: {error_text}"
                    if (
                        response.status == 400
                        and method == "initialize"
                        and self.protocol_version == _DEFAULT_PROTOCOL_VERSION
                        and isinstance(params, dict)
                        and params.get("protocolVersion") == _DEFAULT_PROTOCOL_VERSION
                        and _supports_fallback(error_text, _DEFAULT_PROTOCOL_VERSION)
                    ):
                        logger.info("MCP protocol %s unsupported; retrying with %s", self.protocol_version, _FALLBACK_PROTOCOL_VERSION)
                        raise _UnsupportedProtocolVersionError(error_message)
                    logger.error(f"MCP HTTP: Error response - {error_text}")
                    raise Exception(error_message)

                # Handle session ID from response
                if "Mcp-Session-Id" in response.headers:
                    self.session_id = response.headers["Mcp-Session-Id"]
                    logger.debug(f"Received session ID: {self.session_id}")
                
                # Parse JSON response
                content_type = response.headers.get("Content-Type", "")
                
                if "application/json" in content_type:
                    # Single JSON response
                    json_response = await response.json()
                    
                    if "error" in json_response:
                        error = json_response["error"]
                        raise Exception(f"JSON-RPC error {error.get('code', 'unknown')}: {error.get('message', 'Unknown error')}")
                    
                    return json_response.get("result", {})
                    
                elif "text/event-stream" in content_type:
                    # SSE stream response - read until we get the response
                    async for line in response.content:
                        line = line.decode('utf-8').strip()
                        
                        if line.startswith("data: "):
                            data = line[6:]  # Remove "data: " prefix
                            
                            try:
                                json_data = json.loads(data)
                                
                                # Check if this is the response to our request
                                if json_data.get("id") == request["id"]:
                                    if "error" in json_data:
                                        error = json_data["error"]
                                        raise Exception(f"JSON-RPC error {error.get('code', 'unknown')}: {error.get('message', 'Unknown error')}")
                                    
                                    return json_data.get("result", {})
                                    
                            except json.JSONDecodeError:
                                # Skip invalid JSON lines
                                continue
                                
                    raise Exception("No valid response received from SSE stream")
                else:
                    raise Exception(f"Unexpected Content-Type: {content_type}")
                    
        except aiohttp.ClientError as e:
            raise Exception(f"HTTP client error: {e}")
            
    async def send_notification(self, method: str, params: Optional[Dict[str, Any]] = None):
        """
        Send a JSON-RPC notification (no response expected).
        
        Args:
            method: The JSON-RPC method name
            params: Optional parameters for the method
        """
        await self._ensure_client_session()
        
        # Create JSON-RPC notification (no id)
        notification = {
            "jsonrpc": "2.0",
            "method": method,
        }
        
        if params is not None:
            notification["params"] = params
            
        logger.debug(f"Sending MCP notification: {method}")
        
        try:
            async with self._client_session.post(
                self.endpoint_url,
                json=notification,
                headers=self._get_headers(),
                allow_redirects=False  # Prevent redirect from converting POST to GET
            ) as response:
                
                # Spec says 202 Accepted; some servers return 200/204.
                if response.status >= 400:
                    error_text = await response.text()
                    raise Exception(f"HTTP {response.status}: {error_text}")
                    
        except aiohttp.ClientError as e:
            raise Exception(f"HTTP client error: {e}")
            
    async def initialize(self, client_info: Dict[str, Any]) -> Dict[str, Any]:
        """
        Initialize the MCP session.
        
        Args:
            client_info: Client information for initialization
            
        Returns:
            Server initialization response
        """
        logger.info(f"Initializing MCP session with {self.endpoint_url}")

        params = {
            "protocolVersion": self.protocol_version,
            "capabilities": {
                "extensions": {
                    "io.modelcontextprotocol/ui": {
                        "mimeTypes": ["text/html;profile=mcp-app"]
                    }
                }
            },
            "clientInfo": client_info
        }
        try:
            result = await self.send_request("initialize", params)
        except _UnsupportedProtocolVersionError:
            self.protocol_version = _FALLBACK_PROTOCOL_VERSION
            try:
                result = await self.send_request(
                    "initialize", {**params, "protocolVersion": self.protocol_version}
                )
            except BaseException:
                self.protocol_version = params["protocolVersion"]
                raise

        negotiated = (result or {}).get("protocolVersion")
        if isinstance(negotiated, str) and negotiated:
            self.protocol_version = negotiated
        # Required by the MCP lifecycle; Foundry Toolbox expects it before tools/list.
        try:
            await self.send_notification("notifications/initialized")
        except Exception as exc:
            logger.warning("MCP initialized notification failed: %s", exc)

        self._initialized = True
        logger.info("MCP session initialized successfully")
        return result
        
    async def list_tools(self) -> List[Dict[str, Any]]:
        """
        List available tools from the MCP server.
        
        Returns:
            List of tool definitions
        """
        if not self._initialized:
            raise Exception("Session not initialized. Call initialize() first.")
            
        result = await self.send_request("tools/list")
        return result.get("tools", [])
        
    async def call_tool(self, name: str, arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        Call a tool on the MCP server.
        
        Args:
            name: Tool name
            arguments: Tool arguments
            
        Returns:
            Tool execution result
        """
        if not self._initialized:
            raise Exception("Session not initialized. Call initialize() first.")
            
        params = {"name": name}
        if arguments:
            params["arguments"] = arguments
            
        return await self.send_request("tools/call", params)

    async def read_resource(self, uri: str) -> Dict[str, Any]:
        """
        Read a resource from the MCP server by URI (for MCP Apps interactive UI).
        
        Args:
            uri: Resource URI, e.g. "ui://harisai-antvis-mcp/chart/pie"
            
        Returns:
            Resource result with 'contents' array
        """
        if not self._initialized:
            raise Exception("Session not initialized. Call initialize() first.")
            
        return await self.send_request("resources/read", {"uri": uri})

    async def list_prompts(self) -> List[Dict[str, Any]]:
        """
        List available prompts from the MCP server.
        
        Returns:
            List of prompt definitions
        """
        if not self._initialized:
            raise Exception("Session not initialized. Call initialize() first.")
            
        result = await self.send_request("prompts/list")
        return result.get("prompts", [])

    async def get_prompt(self, name: str, arguments: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        """
        Get a prompt from the MCP server.
        
        Args:
            name: Prompt name
            arguments: Optional string arguments for the prompt template
            
        Returns:
            Prompt result with 'description' and 'messages' keys
        """
        if not self._initialized:
            raise Exception("Session not initialized. Call initialize() first.")
            
        params = {"name": name}
        if arguments:
            params["arguments"] = arguments
            
        return await self.send_request("prompts/get", params)


# Factory function for compatibility with existing code
async def http_client(
    endpoint_url: str, extra_headers: Optional[Dict[str, str]] = None
) -> StreamableHTTPSession:
    """
    Create a new Streamable HTTP client session.
    
    Args:
        endpoint_url: The MCP server endpoint URL
        extra_headers: Optional extra headers (e.g. Authorization).
        
    Returns:
        A new StreamableHTTPSession instance
    """
    session = StreamableHTTPSession(endpoint_url, extra_headers=extra_headers)
    await session._ensure_client_session()
    return session