"""
MCP Client implementation for interacting with the MCP server.
This client follows Azure best practices for resource management, error handling,
and secure connection handling.
"""

import asyncio
import json
import logging
import re
from contextlib import AsyncExitStack
from typing import Any, Dict, List, Optional, Tuple, Union
from azure.identity import DefaultAzureCredential
from azure.core.credentials import TokenCredential
from dotenv import load_dotenv
from mcp import ClientSession
from mcp.client.sse import sse_client
from .streamable_http_client import http_client
import core.config as config

# Get logger for this module - use standard logging
logger = logging.getLogger(__name__)

# Chart image path pattern: /charts/<uuid>.png — rewrite to /api/charts/<uuid>.png
_CHART_PATH_RE = re.compile(r'https?://[^/]+(/charts/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.png)', re.IGNORECASE)


def _rewrite_chart_url(content: str) -> str:
    """Rewrite chart URLs to go through the backend proxy.

    Local/Container App chart URLs (http://localhost:1122/charts/uuid.png or
       http://internal-host/charts/uuid.png) → /api/charts/uuid.png
       (proxied by chart_routes.py, works in both local and production)
    """
    return _CHART_PATH_RE.sub(r'/api\1', content)


class Configuration:
    """Manages configuration and environment variables for the MCP client."""

    def __init__(self) -> None:
        """Initialize configuration with environment variables."""
        self.load_env()

        # MCP Server URL - Read from environment variable with fallback
        self.mcp_server_url = config.MCP_SERVER_URL
        if not self.mcp_server_url:
            self.mcp_server_url = "http://localhost:8000/sse"  # Only used as fallback
            logger.warning(
                f"MCP_SERVER_URL not found in environment, using default: {self.mcp_server_url}"
            )
        else:
            logger.info(f"Using MCP server URL from environment: {self.mcp_server_url}")

    @staticmethod
    def load_env() -> None:
        """Load environment variables from .env file."""
        load_dotenv()

    @staticmethod
    def load_config(file_path: str) -> Dict[str, Any]:
        """
        Load server configuration from JSON file.

        Args:
            file_path: Path to the JSON configuration file.

        Returns:
            Dict containing server configuration.

        Raises:
            FileNotFoundError: If configuration file doesn't exist.
            JSONDecodeError: If configuration file is invalid JSON.
        """
        try:
            with open(file_path, "r") as f:
                return json.load(f)
        except FileNotFoundError:
            logger.error(f"Configuration file not found: {file_path}")
            raise
        except json.JSONDecodeError as e:
            logger.error(f"Invalid JSON in configuration file: {e}")
            raise

    @property
    def azure_credential(self) -> TokenCredential:
        """
        Get Azure managed identity credential.

        Returns:
            DefaultAzureCredential
        """
        try:
            return DefaultAzureCredential()
        except Exception as e:
            logger.error(f"Error creating Azure credential: {e}")
            raise ValueError(f"Failed to create Azure managed identity credential: {e}")


class ServerConnection:
    """
    Manages connection to an MCP server with proper resource lifecycle management.
    Implements robust error handling and timeout management.
    Supports both SSE and HTTP transport protocols.
    """

    def __init__(self, server_url: str, transport_type: str = "sse", headers: Optional[Dict[str, str]] = None) -> None:
        """
        Initialize the ServerConnection with the server URL and transport type.

        Args:
            server_url: The URL of the MCP server, e.g., http://localhost:8000/sse
            transport_type: The transport protocol to use ("sse" or "http")
            headers: Optional extra HTTP headers (e.g. Authorization) sent to the
                server. Used for authenticated, user-added MCP servers.
        """
        self.server_url = server_url
        self.transport_type = transport_type.lower()
        self.headers: Dict[str, str] = dict(headers or {})
        self.session: Optional[ClientSession] = None
        self._cleanup_lock = asyncio.Lock()
        self.exit_stack = AsyncExitStack()
        self._tools_cache: Optional[List[Any]] = None
        self._prompts_cache: Optional[List[Dict[str, Any]]] = None
        self.connected = False

        # Normalize transport type (streamable-http maps to http)
        if self.transport_type == "streamable-http":
            self.transport_type = "http"
        
        # Validate transport type
        if self.transport_type not in ["sse", "http"]:
            raise ValueError(f"Unsupported transport type: {transport_type}. Use 'sse', 'http', or 'streamable-http'.")
        
        logger.info(f"Initialized ServerConnection for {server_url} using {transport_type.upper()} transport")

    async def connect(self, timeout: float = 30.0) -> bool:
        """
        Connect to the MCP server with timeout.

        Args:
            timeout: Connection timeout in seconds

        Returns:
            True if connection succeeded, False otherwise
        """
        try:
            # Create connection with timeout
            connection_task = self._connect()
            await asyncio.wait_for(connection_task, timeout=timeout)
            self.connected = True
            return True
        except asyncio.TimeoutError:
            logger.error(f"Connection to {self.server_url} timed out after {timeout}s")
            await self.cleanup()
            return False
        except Exception as e:
            logger.error(f"Failed to connect to {self.server_url}: {e}")
            await self.cleanup()
            return False

    async def _connect(self) -> None:
        """
        Internal method to establish server connection with proper resource tracking.
        Supports both SSE and HTTP transport protocols.
        """
        try:
            if self.transport_type == "sse":
                # Connect to the server using SSE
                read_write = await self.exit_stack.enter_async_context(
                    sse_client(self.server_url, headers=self.headers or None)
                )
                read_stream, write_stream = read_write
                
                # Create and initialize session
                # Note: SSE uses the standard mcp.ClientSession which does not expose
                # a capabilities/client_capabilities constructor parameter, so we cannot
                # advertise the io.modelcontextprotocol/ui extension here. UI capabilities
                # are only advertised on the streamable-http transport (StreamableHTTPSession).
                session = await self.exit_stack.enter_async_context(
                    ClientSession(read_stream, write_stream)
                )
                await session.initialize()
                self.session = session
                logger.info(f"Connected to MCP server at {self.server_url} using SSE transport")
                
            elif self.transport_type == "http":
                # Connect to the server using HTTP
                http_session = await http_client(self.server_url, extra_headers=self.headers or None)
                http_session = await self.exit_stack.enter_async_context(http_session)
                
                # Initialize the HTTP session
                client_info = {
                    "name": "Haris-Agent",
                    "version": "1.0.0"
                }
                await http_session.initialize(client_info)
                # Note: UI capabilities are advertised in StreamableHTTPSession.initialize()
                
                self.session = http_session
                logger.info(f"Connected to MCP server at {self.server_url} using HTTP transport")
                
            else:
                raise ValueError(f"Unsupported transport type: {self.transport_type}")

        except Exception as e:
            logger.error(f"Error connecting to MCP server with {self.transport_type.upper()} transport: {e}")
            await self.cleanup()
            raise



    async def list_prompts(self) -> List[Dict[str, Any]]:
        """
        List available prompts from the MCP server.

        Returns:
            List of prompt metadata dicts with 'name', 'description', and 'arguments' keys.
        Raises:
            RuntimeError: If not connected to server
        """
        if not self.session:
            raise RuntimeError("Not connected to MCP server")

        if self._prompts_cache is not None:
            return self._prompts_cache

        if self.transport_type == "sse":
            prompts_response = await self.session.list_prompts()
            self._prompts_cache = [
                {
                    "name": prompt.name,
                    "description": getattr(prompt, "description", ""),
                    "arguments": [
                        {"name": arg.name, "description": getattr(arg, "description", ""), "required": getattr(arg, "required", False)}
                        for arg in (getattr(prompt, "arguments", None) or [])
                    ],
                }
                for prompt in prompts_response.prompts
            ]
        elif self.transport_type == "http":
            prompts_list = await self.session.list_prompts()
            self._prompts_cache = [
                {
                    "name": p["name"],
                    "description": p.get("description", ""),
                    "arguments": p.get("arguments", []),
                }
                for p in prompts_list
            ]
        return self._prompts_cache or []

    async def get_prompt(self, prompt_name: str, arguments: Optional[Dict[str, str]] = None) -> List[Dict[str, Any]]:
        """
        Get a prompt from the MCP server with optional arguments.
        Uses the MCP 'prompts/get' method.

        Args:
            prompt_name: Name of the prompt to retrieve
            arguments: Optional dict of string arguments to fill prompt template

        Returns:
            List of prompt messages, each with 'role' and 'content' keys.

        Raises:
            RuntimeError: If not connected to server
            ValueError: If the prompt doesn't exist
        """
        if not self.session:
            raise RuntimeError("Not connected to MCP server")

        try:
            if self.transport_type == "sse":
                result = await self.session.get_prompt(prompt_name, arguments)
                return [
                    {
                        "role": msg.role,
                        "content": msg.content.text if hasattr(msg.content, "text") else str(msg.content),
                    }
                    for msg in (result.messages or [])
                ]
            elif self.transport_type == "http":
                result = await self.session.get_prompt(prompt_name, arguments)
                return [
                    {"role": msg["role"], "content": msg.get("content", "")}
                    for msg in result.get("messages", [])
                ]
            else:
                raise ValueError(f"Unsupported transport type: {self.transport_type}")
        except Exception as e:
            logger.error(f"Error getting prompt '{prompt_name}': {e}")
            raise



    async def list_tools(self) -> List[Dict[str, Any]]:
        """
        List available tools from the MCP server.

        Returns:
            List of tool definitions

        Raises:
            RuntimeError: If not connected to server
        """
        if not self.session:
            raise RuntimeError("Not connected to MCP server")

        if self._tools_cache is None:
            if self.transport_type == "sse":
                # SSE session returns a tools response object
                tools_response = await self.session.list_tools()
                self._tools_cache = [
                    {
                        "name": tool.name,
                        "description": tool.description,
                        "input_schema": tool.inputSchema,
                        **({
                            "visibility": tool.visibility
                        } if getattr(tool, "visibility", None) is not None else {}),
                    }
                    for tool in tools_response.tools
                ]
            elif self.transport_type == "http":
                # HTTP session returns a list directly
                tools_list = await self.session.list_tools()
                self._tools_cache = [
                    {
                        "name": tool["name"],
                        "description": tool.get("description", ""),
                        "input_schema": tool.get("inputSchema", {}),
                        **({"_meta": tool["_meta"]} if isinstance(tool.get("_meta"), dict) else {}),
                        **({
                            "visibility": tool["visibility"]
                        } if "visibility" in tool else {}),
                    }
                    for tool in tools_list
                ]

        return self._tools_cache

    async def execute_tool(
        self,
        tool_name: str,
        arguments: Dict[str, Any],
        retries: int = 3,
        retry_delay: float = 1.0,
    ) -> Dict[str, Any]:
        """
        Execute a tool on the MCP server with retry logic.

        Args:
            tool_name: Name of the tool to execute
            arguments: Arguments to pass to the tool
            retries: Number of retry attempts for transient failures
            retry_delay: Base delay between retries (will use exponential backoff)

        Returns:
            Tool execution result

        Raises:
            RuntimeError: If not connected to server
            ValueError: If the tool doesn't exist
            Exception: On tool execution failure after all retries
        """
        if not self.session:
            raise RuntimeError("Not connected to MCP server")

        # Verify tool exists
        tools = await self.list_tools()
        if not any(tool["name"] == tool_name for tool in tools):
            raise ValueError(f"Tool '{tool_name}' not found on MCP server")


        # Implement retry with exponential backoff
        attempt = 0
        last_exception = None

        while attempt <= retries:
            try:
                logger.info(
                    f"Executing tool '{tool_name}' (attempt {attempt + 1}/{retries + 1})..."
                )
                
                if self.transport_type == "sse":
                    # SSE session returns a tool result object
                    result = await self.session.call_tool(tool_name, arguments)
                    if result and result.content:
                        texts = [item.get("text") if isinstance(item, dict) else getattr(item, "text", None)
                                 for item in result.content]
                        if not getattr(result, "isError", False):
                            texts = texts[:1]
                        content_text = "\n".join(text for text in texts if isinstance(text, str))
                        response = {"content": _rewrite_chart_url(
                            content_text if content_text else str(result.content[0]))}
                        if getattr(result, "isError", False):
                            response["isError"] = True
                        # Forward _meta if present (MCP Apps UI pointer)
                        # Pydantic model uses 'meta' attribute (aliased as '_meta' on the wire)
                        result_meta = getattr(result, 'meta', None)
                        if result_meta:
                            response["_meta"] = result_meta
                        return response
                    else:
                        return {"error": "No content received from tool"}
                        
                elif self.transport_type == "http":
                    # HTTP session returns the result directly as a dict
                    result = await self.session.call_tool(tool_name, arguments)
                    # Extract text from content array: [{"type":"text","text":"url"}] → "url"
                    content_items = result.get("content", result) if isinstance(result, dict) else result
                    if isinstance(content_items, list) and content_items:
                        texts = [item.get("text") if isinstance(item, dict) else getattr(item, "text", None)
                                 for item in content_items]
                        if not (isinstance(result, dict) and result.get("isError") is True):
                            texts = texts[:1]
                        content_text = "\n".join(text for text in texts if isinstance(text, str))
                        if not content_text:
                            content_text = str(content_items[0])
                    else:
                        content_text = str(content_items)
                    response = {"content": _rewrite_chart_url(content_text)}
                    if isinstance(result, dict) and result.get("isError") is True:
                        response["isError"] = True
                    # Forward _meta if present (MCP Apps UI pointer)
                    meta = result.get("_meta") if isinstance(result, dict) else getattr(result, '_meta', None)
                    if meta:
                        response["_meta"] = meta
                    return response
                    
                else:
                    raise ValueError(f"Unsupported transport type: {self.transport_type}")

            except Exception as e:
                last_exception = e
                attempt += 1
                if attempt <= retries:
                    delay = retry_delay * (2 ** (attempt - 1))  # Exponential backoff
                    logger.warning(
                        f"Tool execution failed: {e}. Retrying in {delay:.1f}s..."
                    )
                    await asyncio.sleep(delay)
                else:
                    logger.error(
                        f"Tool execution failed after {retries + 1} attempts: {e}"
                    )
                    raise Exception(
                        f"Failed to execute tool '{tool_name}': {e}"
                    ) from last_exception
        
        # This is a fallback return in case all retries fail but no exception is raised
        return {"error": "All retry attempts failed without raising an exception"}

    async def read_resource(self, uri: str) -> dict:
        """Read an MCP resource by URI (for MCP Apps interactive UI).

        Args:
            uri: The resource URI, e.g. "ui://harisai-antvis-mcp/chart/line"

        Returns:
            Dict with uri, mimeType, and text keys on success,
            or {"error": "..."} on failure.
        """
        if not self.session:
            raise RuntimeError("Not connected to MCP server")

        logger.info(f"Reading MCP resource: {uri}")
        result = await self.session.read_resource(uri)

        # Handle both SDK result objects (SSE) and raw dicts (streamable-http)
        if isinstance(result, dict):
            contents = result.get("contents", [])
            if contents:
                content = contents[0]
                response = {
                    "uri": content.get("uri", uri),
                    "mimeType": content.get("mimeType", "text/html"),
                    "text": content.get("text", ""),
                }
                if content.get("_meta"):
                    response["_meta"] = content["_meta"]
                elif result.get("_meta"):
                    response["_meta"] = result["_meta"]
                return response
        elif result and hasattr(result, "contents") and result.contents:
            content = result.contents[0]
            response = {
                "uri": str(content.uri),
                "mimeType": getattr(content, "mimeType", None) or "text/html",
                "text": getattr(content, "text", "") or "",
            }
            # Pydantic model uses 'meta' attribute (aliased as '_meta' on the wire)
            result_meta = getattr(result, 'meta', None)
            content_meta = getattr(content, 'meta', None)
            if result_meta:
                response["_meta"] = result_meta
            elif content_meta:
                response["_meta"] = content_meta
            return response
        return {"error": "No content returned for resource"}

    async def cleanup(self) -> None:
        """
        Clean up all resources safely. Can be called multiple times.
        """
        async with self._cleanup_lock:
            logger.debug("Cleaning up server connection resources")
            try:
                await self.exit_stack.aclose()
                self.session = None
                self._tools_cache = None
                self._prompts_cache = None
                self.connected = False
                logger.info("Server connection resources cleaned up")
            except Exception as e:
                # Suppress known warning about exiting cancel scope in a different task
                if (
                    hasattr(e, "args")
                    and e.args
                    and "exit cancel scope in a different task" in str(e.args[0])
                ):
                    logger.debug(f"Suppressed AsyncExitStack warning: {e}")
                else:
                    logger.warning(f"Error during resource cleanup: {e}")


class Tool:
    """
    Represents an MCP tool with rich metadata and utility methods.
    """

    def __init__(
        self, name: str, description: str, input_schema: Dict[str, Any]
    ) -> None:
        """
        Initialize a Tool object.

        Args:
            name: Tool name
            description: Tool description
            input_schema: JSON schema for tool input
        """
        self.name = name
        self.description = description
        self.input_schema = input_schema
        self._required_params = input_schema.get("required", [])
        self._properties = input_schema.get("properties", {})

    @property
    def required_params(self) -> List[str]:
        """Get list of required parameters."""
        return self._required_params

    @property
    def parameters(self) -> Dict[str, Dict[str, Any]]:
        """Get tool parameter definitions."""
        return self._properties

    def validate_arguments(
        self, arguments: Dict[str, Any]
    ) -> Tuple[bool, Optional[str]]:
        """
        Validate arguments against tool schema.

        Args:
            arguments: Arguments to validate

        Returns:
            Tuple of (is_valid, error_message)
        """
        # Check required parameters
        for param in self.required_params:
            if param not in arguments:
                return False, f"Required parameter '{param}' is missing"

        # Validate parameter types (basic validation only)
        for param_name, param_value in arguments.items():
            if param_name in self._properties:
                param_schema = self._properties[param_name]
                param_type = param_schema.get("type")

                # Very basic type checking
                if param_type == "string" and not isinstance(param_value, str):
                    return False, f"Parameter '{param_name}' should be a string"
                elif param_type == "number" and not isinstance(
                    param_value, (int, float)
                ):
                    return False, f"Parameter '{param_name}' should be a number"
                elif param_type == "integer" and not isinstance(param_value, int):
                    return False, f"Parameter '{param_name}' should be an integer"
                elif param_type == "boolean" and not isinstance(param_value, bool):
                    return False, f"Parameter '{param_name}' should be a boolean"
                elif param_type == "array" and not isinstance(param_value, list):
                    return False, f"Parameter '{param_name}' should be an array"
                elif param_type == "object" and not isinstance(param_value, dict):
                    return False, f"Parameter '{param_name}' should be an object"

        return True, None

