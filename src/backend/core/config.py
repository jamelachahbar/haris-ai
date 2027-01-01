from dotenv import load_dotenv
import os
import re
import sys
from urllib.parse import parse_qsl, urlsplit

from core.mcp_catalog import LEARN

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _safe_print(message: str, *, file=None) -> None:
    """print() that never crashes the process on a non-UTF8 console.

    Windows terminals without PYTHONUTF8=1 default to the cp1252 codepage,
    which cannot encode the emoji used in some startup log lines. A raw
    print() there raises UnicodeEncodeError before the app finishes
    importing, killing the whole process. Fall back to an ASCII-safe
    representation instead of crashing startup over a log message.
    """
    target = file or sys.stdout
    try:
        print(message, file=target)
    except UnicodeEncodeError:
        encoding = getattr(target, "encoding", None) or "ascii"
        print(message.encode(encoding, errors="replace").decode(encoding), file=target)


def store_backend_diagnostics(store, backend_env_key: str, container_env_key: str) -> dict:
    """Non-secret diagnostics for a durable store's health endpoint.

    Surfaces which backend a store actually resolved to and the Cosmos-related
    env the running container sees — so you can confirm, with a single no-auth
    curl, whether ``MEMORY_BACKEND=cosmos`` (and friends) is effective on the
    live revision. Returns booleans / names only — never secrets or tokens.
    """
    return {
        "backend": type(store).__name__,
        "env": {
            backend_env_key: os.environ.get(backend_env_key),
            "MEMORY_BACKEND": os.environ.get("MEMORY_BACKEND"),
            "cosmos_endpoint_set": bool(os.environ.get("COSMOS_ENDPOINT")),
            "cosmos_database": os.environ.get("COSMOS_DATABASE"),
            container_env_key: os.environ.get(container_env_key),
        },
    }


# Use agent_instructions directory relative to the backend root
PROMPT_PATH = os.getenv("PROMPT_PATH", os.path.join(os.path.dirname(BASE_DIR), "agent_instructions", "haris_agent.xml"))

# Model-family → prompt file mapping
# More specific keys must precede shorter ones (first substring match wins)
MODEL_PROMPT_FILES = {
    "gpt-5": "haris_agent.xml",        # GPT-5 family (5, 5.1, 5.2, 5.3, 5.4, chat variants)
    "gpt-4.1": "haris_agent.xml",      # GPT-4.1 family — capable enough for the GPT-5 prompt
    "gpt-4": "haris_agent-gpt4.xml",   # GPT-4o, GPT-4o-mini, GPT-4
    "o3": "haris_agent.xml",           # o3 reasoning models
    "o4": "haris_agent.xml",           # o4-mini / codex-mini
}
_AGENT_INSTRUCTIONS_DIR = os.path.join(os.path.dirname(BASE_DIR), "agent_instructions")

def get_prompt_path(model_name: str | None = None) -> str:
    """Resolve the prompt file path based on the model deployment name.

    If PROMPT_PATH env var is explicitly set, it always wins (manual override).
    Otherwise, match the model name against MODEL_PROMPT_FILES and return the
    appropriate path under agent_instructions/.
    """
    # Explicit override always wins
    explicit = os.getenv("PROMPT_PATH")
    if explicit:
        return explicit
    if model_name:
        model_lower = model_name.lower()
        for key, filename in MODEL_PROMPT_FILES.items():
            if key in model_lower:
                return os.path.join(_AGENT_INSTRUCTIONS_DIR, filename)
    # Default fallback
    return os.path.join(_AGENT_INSTRUCTIONS_DIR, "haris_agent.xml")

# Basic constants from the environment (Azure Container Apps environment variables take priority)
# New Foundry standard: AZURE_AI_PROJECT_ENDPOINT; legacy: PROJECT_ENDPOINT
PROJECT_ENDPOINT = os.getenv("AZURE_AI_PROJECT_ENDPOINT") or os.getenv("PROJECT_ENDPOINT")  # Azure AI Foundry project endpoint
AZURE_OPENAI_ENDPOINT = os.getenv("AZURE_OPENAI_ENDPOINT") or os.getenv("OPEN_AI_ENDPOINT")  # Agent Framework

# Load environment variables from .env file manually (local development only)
# Always try to load .env to ensure all variables (like AZURE_TENANT_ID) are available
backend_dir = os.path.dirname(BASE_DIR)
env_path = os.path.join(backend_dir, '.env')
if not os.path.exists(env_path):
    root_dir = os.path.dirname(os.path.dirname(backend_dir))
    env_path = os.path.join(root_dir, '.env')
if os.path.exists(env_path):
    load_dotenv(env_path, override=False)
    _safe_print(f"🔧 Loaded .env file from: {env_path}")
    # Re-read after loading .env
    if not PROJECT_ENDPOINT:
        PROJECT_ENDPOINT = os.getenv("AZURE_AI_PROJECT_ENDPOINT") or os.getenv("PROJECT_ENDPOINT")
    if not AZURE_OPENAI_ENDPOINT:
        AZURE_OPENAI_ENDPOINT = os.getenv("AZURE_OPENAI_ENDPOINT") or os.getenv("OPEN_AI_ENDPOINT")
else:
    _safe_print("🔧 No .env file found")

# Debug Configuration - Define these FIRST before using them
DEBUG = os.getenv("DEBUG", "false").lower() in ("true", "1", "yes", "on")
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO" if not DEBUG else "DEBUG").upper()
VERBOSE_AZURE_LOGS = os.getenv("VERBOSE_AZURE_LOGS", "false").lower() in ("true", "1", "yes", "on")
SHOW_DEBUG_PRINTS = os.getenv("SHOW_DEBUG_PRINTS", "false").lower() in ("true", "1", "yes", "on")

# Conditional debug logging for Azure deployment
if SHOW_DEBUG_PRINTS:
    _safe_print(f"🔍 Environment debug:")
    _safe_print(f"   PROJECT_ENDPOINT: {'Set' if PROJECT_ENDPOINT else 'Not set'}")
    _safe_print(f"   DEBUG: {DEBUG}")
    _safe_print(f"   LOG_LEVEL: {LOG_LEVEL}")
    
    if PROJECT_ENDPOINT:
        _safe_print(f"   PROJECT_ENDPOINT value: {PROJECT_ENDPOINT[:50]}...")
    
    # Additional debug info to stderr only when debugging
    import sys
    debug_info = f"DEBUG: PROJECT_ENDPOINT={'SET' if PROJECT_ENDPOINT else 'NOT_SET'}"
    _safe_print(debug_info, file=sys.stderr)
    _safe_print(f"DEBUG: All env vars: {[k for k in os.environ.keys() if 'PROJECT' in k]}", file=sys.stderr)

# Other configuration
AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME = os.getenv("AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME")
FRONTEND_ORIGIN = os.getenv("FRONTEND_ORIGIN", "http://localhost:5173")
MAX_TOOL_OUTPUT_LENGTH = int(os.getenv("MAX_TOOL_OUTPUT_LENGTH", 1048576))

# Agent pooling configuration (PERF-002)
AGENT_POOL_SIZE = int(os.getenv("AGENT_POOL_SIZE", 3))  # Number of pre-created reusable agents
AGENT_POOL_ENABLED = os.getenv("AGENT_POOL_ENABLED", "true").lower() in ("true", "1", "yes", "on")

# SSE heartbeat configuration (PERF-003)
SSE_HEARTBEAT_INTERVAL = float(os.getenv("SSE_HEARTBEAT_INTERVAL", 5.0))  # Seconds between keepalive heartbeats

# Streaming configuration (STREAM-002)
STREAMING_ENABLED = os.getenv("STREAMING_ENABLED", "true").lower() in ("true", "1", "yes", "on")

# Agent-generated interactive widgets (render_widget tool + widget-design skill).
# Set to false to remove the tool from the agent, e.g. for a customer demo.
WIDGETS_ENABLED = os.getenv("HARIS_WIDGETS_ENABLED", "true").lower() in ("true", "1", "yes", "on")
STREAMING_BATCH_SIZE = int(os.getenv("STREAMING_BATCH_SIZE", 100))  # Max chars before forcing batch flush
STREAMING_BATCH_TIMEOUT = float(os.getenv("STREAMING_BATCH_TIMEOUT", 0.5))  # Max seconds to wait before flushing
STREAMING_FALLBACK_POLL_INTERVAL = float(os.getenv("STREAMING_FALLBACK_POLL_INTERVAL", 0.5))  # Fallback polling interval

# Max context tokens per model family
# Models available in Microsoft Foundry Agent Service (as of March 2026):
#   GPT-5.4 / 5.3 / 5.2 / 5.1 / 5:  400K context (reasoning, Responses+Chat Completions API)
#   GPT-5*-chat variants:             128K context (preview, non-reasoning)
#   GPT-4.1 / 4.1-mini / 4.1-nano:   ~1M context
#   GPT-4o / 4o-mini / 4:             128K context
#   o3-pro / o3 / o4-mini / codex-mini: 200K context (reasoning models)
#   gpt-oss-120b:                      131K context (open-weight)
#   Claude, Grok, DeepSeek, Llama:     via Foundry model catalog
# Ordering matters: more specific keys must precede shorter ones (substring matching)
MODEL_CONTEXT_WINDOWS = {
    # GPT-6.1 Sol (1.05M context per OpenAI model docs); other GPT-6 tiers use the default
    "gpt-6.1-sol": 1050000,
    # GPT-5 series — chat variants (128K) must precede base key (400K)
    "gpt-5.2-chat": 128000,
    "gpt-5.1-chat": 128000,
    "gpt-5-chat": 128000,
    "gpt-5": 400000,          # Matches gpt-5*, gpt-5.1*, gpt-5.2*, gpt-5.3*, gpt-5.4*
    # GPT-4.1 series (~1M context)
    "gpt-4.1": 1047576,       # Matches gpt-4.1, gpt-4.1-mini, gpt-4.1-nano
    # GPT-4o / GPT-4 (128K context)
    "gpt-4o": 128000,         # Matches gpt-4o, gpt-4o-mini
    "gpt-4": 128000,
    # o-series reasoning models (200K input)
    "codex-mini": 200000,     # Fine-tuned o4-mini for Codex
    "o3-pro": 200000,
    "o4-mini": 200000,
    "o3": 200000,
    # Open-weight (131K)
    "gpt-oss": 131072,
    # Third-party via Foundry Agent Service model catalog
    "claude": 1000000,
    "grok": 131072,
    "deepseek": 131072,
    "llama": 131072,
}

def get_max_context_tokens(model_name: str | None = None) -> int:
    """Get max context tokens for the given model, falling back to env var or default."""
    override = os.getenv("MAX_CONTEXT_TOKENS")
    if override:
        return int(override)
    if model_name:
        for key, tokens in MODEL_CONTEXT_WINDOWS.items():
            if key in model_name.lower():
                return tokens
    return 128000

# Backward-compat: static value (use get_max_context_tokens() for model-aware lookup)
MAX_CONTEXT_TOKENS = int(os.getenv("MAX_CONTEXT_TOKENS", 128000))

# Reasoning model parameters (GPT-5 base, o3, o4-mini, codex-mini)
# These have no effect on non-reasoning models (gpt-4o, gpt-4.1, gpt-5-chat variants)
REASONING_EFFORT = os.getenv("REASONING_EFFORT", "medium")  # minimal | low | medium | high | xhigh
REASONING_VERBOSITY = os.getenv("REASONING_VERBOSITY", "low")  # low | medium | high

# Models that support reasoning parameters (Responses API with internal reasoning)
# Chat variants (gpt-5*-chat) do NOT support reasoning params despite having "gpt-5" in the name
REASONING_MODEL_PREFIXES = ["gpt-6", "gpt-5", "o3", "o4", "codex-mini"]
REASONING_MODEL_EXCLUSIONS = ["-chat"]  # gpt-5.2-chat uses Chat Completions, no reasoning

def supports_sampling(model_name: str) -> bool:
    """Only set sampling parameters for known compatible legacy GPT deployments."""
    lower = model_name.lower()
    return any(tag in lower for tag in ("gpt-4", "gpt-3.5", "gpt-35"))


def is_reasoning_model(model_name: str) -> bool:
    """Check if a model supports reasoning_effort and verbosity parameters."""
    lower = model_name.lower()
    if any(excl in lower for excl in REASONING_MODEL_EXCLUSIONS):
        return False
    return any(prefix in lower for prefix in REASONING_MODEL_PREFIXES)

# MCP server configuration
# Using Azure Container Apps hosted MCP server
MCP_SERVER_URL = os.getenv("MCP_SERVER_URL") or os.getenv("MCP_GENERIC_SERVER_URL")
# Entra resource URI the Azure MCP Server validates inbound tokens against
# (api://<app-registration-client-id>). Empty means the server is unauthenticated.
MCP_SERVER_AUDIENCE = (os.getenv("MCP_SERVER_AUDIENCE") or "").strip()
def parse_reviewed_reads(raw: str | None) -> str:
    value = (raw if raw is not None else "allow").strip().lower()
    return value if value in {"allow", "ask"} else "ask"


HARIS_REVIEWED_READS = parse_reviewed_reads(os.getenv("HARIS_REVIEWED_READS"))

# Multiple MCP Servers Configuration
# Each server should have a name, URL, transport type, approval mode and enabled flag.
# These ship with Haris and are trusted to run without approval; without a mode, tools ask.
MCP_SERVERS = {
    "azure": {
        "url": MCP_SERVER_URL,
        "name": "Azure MCP Server",
        # `azmcp server start --transport http` speaks streamable HTTP, not SSE.
        "transport": "streamable-http",
        # azmcp enforces inbound Entra auth; the backend's managed identity holds
        # the app role, so headers are minted per tool load rather than stored.
        "auth_mode": "entra_client_credentials" if MCP_SERVER_AUDIENCE else "none",
        "entra_audience": MCP_SERVER_AUDIENCE or None,
        "approval_mode": "never",
        "enabled": MCP_SERVER_URL is not None
    },
    "microsoft_learn": {
        "url": LEARN.url,
        "name": "Microsoft Learn MCP Server",
        "transport": "http",  # Microsoft Learn server requires HTTP transport
        "approval_mode": "never",
        "enabled": True  # Microsoft Learn MCP server is available
    },
    "antvis_chart": {
        "url": os.getenv("ANTVIS_CHART_SERVER_URL", "http://localhost:1122/mcp"),
        "name": "AntV Chart Visualization Server",
        "transport": "streamable-http",  # Streamable HTTP transport
        "approval_mode": "never",
        "enabled": True  # Enable chart visualization capabilities
    },
    "skaelvox_vm": {
        "url": os.getenv("SKAELVOX_VM_SERVER_URL"),
        "name": "Skævox VM Evolver",
        "transport": "streamable-http",  # MCP 2024-11 Streamable HTTP transport
        "approval_mode": "never",
        "enabled": bool(os.getenv("SKAELVOX_VM_SERVER_URL"))
    },
    "aro_mcp": {
        "url": os.getenv("ARO_MCP_SERVER_URL", "http://localhost:8000/mcp"),
        "name": "Haris ARO MCP Server",
        "transport": "streamable-http",
        "approval_mode": "never",
        "enabled": os.getenv("ARO_MCP_SERVER_URL") is not None
    }
}

# Foundry Toolbox routing mode. When MCP_TOOLBOX_URL is set, the built-in MCP
# sources listed in MCP_TOOLBOX_SERVERS are reached through one Foundry Toolbox
# MCP endpoint instead of directly. The Toolbox must already contain them
# (scripts/configure_foundry_toolbox.py builds it during azd provision).
MCP_TOOLBOX_URL = (os.getenv("MCP_TOOLBOX_URL") or "").strip()
MCP_TOOLBOX_AUDIENCE = (os.getenv("MCP_TOOLBOX_AUDIENCE") or "https://ai.azure.com").strip()
# always  - every Toolbox tool except tool_search needs human approval (default).
# toolbox - honor each tool's require_approval from the Toolbox; call_tool only
#           runs targets that tool_search reported as require_approval=never.
# never   - no approval; use only for read-only Toolbox versions.
MCP_TOOLBOX_APPROVAL_MODES = ("always", "toolbox", "never")
MCP_TOOLBOX_APPROVAL_MODE = (os.getenv("MCP_TOOLBOX_APPROVAL_MODE") or "always").strip().lower()
if MCP_TOOLBOX_APPROVAL_MODE not in MCP_TOOLBOX_APPROVAL_MODES:
    MCP_TOOLBOX_APPROVAL_MODE = "always"
# Built-in server keys the Toolbox replaces. Unset routes every built-in except
# antvis_chart, whose chart UI resources the Toolbox does not proxy.
TOOLBOX_SOURCE_LABELS = {
    "azure": "azure", "microsoft_learn": "learn", "skaelvox_vm": "skaelvox",
    "aro_mcp": "aro", "antvis_chart": "antv",
}
_DEFAULT_TOOLBOX_SERVERS = {"azure", "microsoft_learn", "skaelvox_vm", "aro_mcp"}
MCP_TOOLBOX_SERVERS = {
    key.strip() for key in (os.getenv("MCP_TOOLBOX_SERVERS") or "").split(",") if key.strip()
} or set(_DEFAULT_TOOLBOX_SERVERS)


def validate_toolbox_endpoint(endpoint: str, project_endpoint: str | None) -> None:
    """Never send the project credential to a different host or project."""
    target = urlsplit(endpoint)
    project = urlsplit(project_endpoint or "")
    prefix = project.path.rstrip("/")
    relative = target.path[len(prefix):] if prefix and target.path.startswith(prefix + "/") else ""
    parts = relative.strip("/").split("/")
    valid_path = (
        len(parts) == 3 and parts[0] == "toolboxes" and parts[2] == "mcp"
        or len(parts) == 5 and parts[0] == "toolboxes" and parts[2] == "versions" and parts[4] == "mcp"
    )
    identifiers = [parts[1]] + ([parts[3]] if len(parts) == 5 else []) if valid_path else []
    if not (
        project.scheme == target.scheme == "https"
        and project.hostname and target.hostname
        and not project.username and not project.password
        and not target.username and not target.password
        and project.netloc.lower() == target.netloc.lower()
        and not project.query and not project.fragment and not target.fragment
        and valid_path and all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._~-]*", item) for item in identifiers)
        and len(parse_qsl(target.query, keep_blank_values=True)) == 1
        and parse_qsl(target.query, keep_blank_values=True)[0][0] == "api-version"
        and parse_qsl(target.query, keep_blank_values=True)[0][1]
    ):
        raise ValueError("MCP_TOOLBOX_URL must be an HTTPS Toolbox endpoint in AZURE_AI_PROJECT_ENDPOINT")


def apply_toolbox_routing(servers: dict, toolbox_url: str, toolbox_keys: set) -> dict:
    """Replace the built-in MCP servers the Toolbox carries with one Toolbox entry."""
    if not toolbox_url:
        return servers
    validate_toolbox_endpoint(toolbox_url, PROJECT_ENDPOINT)
    unknown = set(toolbox_keys) - TOOLBOX_SOURCE_LABELS.keys()
    if not toolbox_keys or unknown:
        raise ValueError("MCP_TOOLBOX_SERVERS must contain known built-in server keys")
    routed = {key: cfg for key, cfg in servers.items() if key not in toolbox_keys}
    routed["foundry_toolbox"] = {
        "url": toolbox_url,
        "name": "Foundry Toolbox",
        "transport": "streamable-http",
        "auth_mode": "entra_client_credentials",
        "entra_audience": MCP_TOOLBOX_AUDIENCE,
        "approval_mode": MCP_TOOLBOX_APPROVAL_MODE,
        "toolbox": True,
        "toolbox_sources": sorted(toolbox_keys),
        "toolbox_source_names": {
            key: servers.get(key, {}).get("name", key) for key in sorted(toolbox_keys)
        },
        # The Toolbox MCP endpoint returns 500 for prompts/list.
        "supports_prompts": False,
        "enabled": True,
    }
    return routed


def toolbox_sources_disabled(server_cfg: dict, overrides: dict) -> bool:
    return bool(server_cfg.get("toolbox")) and any(
        overrides.get(source) is False for source in server_cfg.get("toolbox_sources", ())
    )


MCP_SERVERS = apply_toolbox_routing(MCP_SERVERS, MCP_TOOLBOX_URL, MCP_TOOLBOX_SERVERS)

# For backward compatibility, keep the original single server URL
# This will be used as fallback if MCP_SERVERS is not properly configured
MCP_MICROSOFT_DOCS_SERVER_URL = os.getenv("MCP_MICROSOFT_DOCS_SERVER_URL", LEARN.url)

# CORS origins (comma-separated)
CORS_ALLOW_ORIGINS = [origin.strip() for origin in os.getenv("CORS_ALLOW_ORIGINS", FRONTEND_ORIGIN).split(",") if origin.strip()]

# Azure Speech Services configuration
def get_azure_speech_key() -> str:
    """Get Azure Speech Services key from environment variable (injected by Container Apps secretRef)."""
    return os.getenv("AZURE_SPEECH_KEY", "")

def get_azure_speech_region() -> str:
    """Get Azure Speech Services region from environment."""
    return os.getenv("AZURE_SPEECH_REGION", "eastus")

def get_azure_speech_endpoint() -> str:
    """Get Azure Speech Services endpoint URL from environment."""
    return os.getenv("AZURE_SPEECH_ENDPOINT", "")

# Cache for discovered speech resource ID
_speech_resource_id_cache: str | None = None

def get_azure_speech_resource_id() -> str:
    """
    Get Azure Speech Services Resource ID for AAD authentication.
    Format: /subscriptions/{sub-id}/resourceGroups/{rg}/providers/Microsoft.CognitiveServices/accounts/{name}
    Required when disableLocalAuth=true on the Speech resource.
    
    Priority:
    1. AZURE_SPEECH_RESOURCE_ID env var (set by Bicep/azd in Azure)
    2. Dynamic discovery using Azure Resource Manager (for local development)
    """
    global _speech_resource_id_cache
    
    # First, check environment variable (set by Bicep for Azure deployment)
    resource_id = os.getenv("AZURE_SPEECH_RESOURCE_ID", "")
    if resource_id:
        return resource_id
    
    # Use cache if available
    if _speech_resource_id_cache is not None:
        return _speech_resource_id_cache
    
    # Try to dynamically discover the resource ID for local development
    _speech_resource_id_cache = _discover_speech_resource_id()
    return _speech_resource_id_cache

def _discover_speech_resource_id() -> str:
    """
    Dynamically discover the Speech Services resource ID using Azure Resource Manager.
    This is used for local development when AZURE_SPEECH_RESOURCE_ID is not set.
    """
    import logging
    logger = logging.getLogger(__name__)
    
    subscription_id = os.getenv("AZURE_SUBSCRIPTION_ID", "")
    if not subscription_id:
        logger.warning("AZURE_SUBSCRIPTION_ID not set - cannot discover Speech resource ID")
        return ""
    
    region = get_azure_speech_region()
    
    try:
        from azure.identity import DefaultAzureCredential
        from azure.mgmt.cognitiveservices import CognitiveServicesManagementClient
        
        logger.info(f"Discovering Speech Services resource in subscription {subscription_id}...")
        credential = DefaultAzureCredential()
        client = CognitiveServicesManagementClient(credential, subscription_id)
        
        # List all Cognitive Services accounts and find Speech Services in the same region
        for account in client.accounts.list():
            if account.kind == "SpeechServices" and account.location == region:
                logger.info(f"Found Speech Services resource: {account.name} in {account.location}")
                return account.id
        
        # If no exact region match, find any Speech Services resource
        for account in client.accounts.list():
            if account.kind == "SpeechServices":
                logger.info(f"Found Speech Services resource (different region): {account.name} in {account.location}")
                return account.id
        
        logger.warning("No Speech Services resource found in subscription")
        return ""
        
    except ImportError:
        logger.warning("azure-mgmt-cognitiveservices not installed - cannot discover Speech resource ID")
        return ""
    except Exception as e:
        logger.warning(f"Failed to discover Speech resource ID: {e}")
        return ""


# ============================================================================
# Authentication Configuration
# ============================================================================

def get_auth_password() -> str:
    """Get authentication password from environment variable (injected by Container Apps secretRef)."""
    return os.getenv("AUTH_PASSWORD", "")

# User credentials (single user for now, extensible to database/IDP later)
AUTH_USERNAME = os.getenv("AUTH_USERNAME", "admin")
AUTH_PASSWORD = get_auth_password()

# Session configuration
SESSION_TTL_HOURS = int(os.getenv("SESSION_TTL_HOURS", "2"))
SESSION_TTL_SECONDS = SESSION_TTL_HOURS * 3600

# Download token configuration
# Signed, time-limited tokens let agent-generated download links work when
# opened directly in the browser (where the session_id cookie is not reliably
# sent across the UI/API origin split). Falls back to AUTH_PASSWORD so a stable
# secret is shared across container replicas without extra configuration.
DOWNLOAD_TOKEN_SECRET = os.getenv("DOWNLOAD_TOKEN_SECRET", "") or AUTH_PASSWORD
DOWNLOAD_TOKEN_TTL_SECONDS = int(os.getenv("DOWNLOAD_TOKEN_TTL_SECONDS", "86400"))

# Cookie configuration
# COOKIE_SECURE should be True in production (HTTPS required)
# Set to False for local development with HTTP
COOKIE_SECURE = os.getenv("COOKIE_SECURE", "true").lower() in ("true", "1", "yes")
COOKIE_SAMESITE = os.getenv("COOKIE_SAMESITE", "lax")  # "lax", "strict", or "none"
COOKIE_DOMAIN = os.getenv("COOKIE_DOMAIN", None)  # None for same-domain only

# Backend public URL (for generating download links)
# In production, this is set to the container app's FQDN
BACKEND_PUBLIC_URL = os.getenv("BACKEND_PUBLIC_URL", "http://localhost:8000")

# ----------------------------------------------------------------------------
# Entra ID sign-in
# ----------------------------------------------------------------------------
# AUTH_MODE selects which credentials get_current_user accepts:
#   "password" - session cookie only (legacy)
#   "entra"    - Entra ID bearer token only
#   "both"     - either; used during the migration so the eval suite keeps working
AUTH_MODE = os.getenv("AUTH_MODE", "both").strip().lower()

ENTRA_TENANT_ID = os.getenv("ENTRA_TENANT_ID", "")
ENTRA_API_CLIENT_ID = os.getenv("ENTRA_API_CLIENT_ID", "")
# Tokens may carry either api://<client-id> or the bare client id as aud, depending
# on how the caller requested them; both are accepted when they match this app.
ENTRA_API_AUDIENCE = os.getenv("ENTRA_API_AUDIENCE", "") or (
    f"api://{ENTRA_API_CLIENT_ID}" if ENTRA_API_CLIENT_ID else ""
)
# App role a caller must hold. Empty disables the check, which lets any user in
# the tenant sign in — only appropriate for local development.
ENTRA_REQUIRED_ROLE = os.getenv("ENTRA_REQUIRED_ROLE", "Haris.User").strip()

ENTRA_AUTH_ENABLED = AUTH_MODE in ("entra", "both") and bool(
    ENTRA_TENANT_ID and ENTRA_API_CLIENT_ID
)
PASSWORD_AUTH_ENABLED = AUTH_MODE in ("password", "both")

if AUTH_MODE in ("entra", "both") and not ENTRA_AUTH_ENABLED:
    _safe_print(
        f"⚠️ WARNING: AUTH_MODE={AUTH_MODE} but ENTRA_TENANT_ID/ENTRA_API_CLIENT_ID "
        "are unset. Entra sign-in is inactive; bearer tokens will be rejected.",
        file=sys.stderr,
    )

# Warn if auth not configured in production
if not DEBUG and not AUTH_PASSWORD and PASSWORD_AUTH_ENABLED and not ENTRA_AUTH_ENABLED:
    _safe_print("⚠️ WARNING: AUTH_PASSWORD not set! Authentication is disabled.", file=sys.stderr)

# ----------------------------------------------------------------------------
# Local harness / demo mode (see scripts/dev.ps1, docs/development/local-development.md)
# ----------------------------------------------------------------------------
# HARIS_DEMO_MODE seeds synthetic FinOps data and gates scheduler/background
# jobs so a fresh clone can run end-to-end without live ADX/Cost Management
# access. AUTH_DISABLED bypasses get_current_user entirely (synthetic local
# user) so the harness can be exercised without Entra app registrations or a
# configured AUTH_PASSWORD. Both default to false/off and must never be set
# in production.
DEMO_MODE = os.getenv("HARIS_DEMO_MODE", "false").lower() in ("true", "1", "yes", "on")
AUTH_DISABLED = os.getenv("AUTH_DISABLED", "false").lower() in ("true", "1", "yes", "on")

# DEMO_CHAT_MODE additionally routes chat requests to the deterministic,
# credential-free demo adapter (services/harness/demo_chat.py) instead of the
# live Agent Framework agent. It defaults to DEMO_MODE (so `HARIS_DEMO_MODE=true`
# alone gives a fully working, credential-free chat experience) but can be
# forced off with HARIS_DEMO_CHAT=false to run live agent against demo *data*
# only.
#
# IMPORTANT invariant: DEMO_CHAT_MODE must never be true while the tool layer
# believes it is live. demo_chat.py calls the exact same tool functions the
# live agent uses (get_azure_cost_management_data, analyze_azure_ai_costs,
# forecast_month_end, etc.), and every one of those functions decides demo
# vs. live purely from `services.cost_data_source.demo_mode_enabled()` /
# `user_functions.finops_demo_data.demo_mode_enabled()`, both of which read
# the HARIS_DEMO_MODE env var directly (not this module's DEMO_MODE). If
# HARIS_DEMO_CHAT=true were allowed with HARIS_DEMO_MODE=false, those tools
# would take their live branch -- constructing a real CostManagementClient /
# ManagedIdentityCredential / AzureCliCredential and issuing real network
# calls that need live credentials and a real subscription -- while the
# response was still labeled "[DEMO MODE]". That contradiction is rejected
# here: enabling demo-chat always forces demo-data mode on too, so "demo
# chat implies demo data" holds everywhere the tools check it, not just in
# this module. There is intentionally no way to force demo-chat on while
# leaving the tool layer live.
_demo_chat_env = os.getenv("HARIS_DEMO_CHAT")
if _demo_chat_env is not None:
    DEMO_CHAT_MODE = _demo_chat_env.strip().lower() in ("true", "1", "yes", "on")
else:
    DEMO_CHAT_MODE = DEMO_MODE

if DEMO_CHAT_MODE and not DEMO_MODE:
    _safe_print(
        "ℹ️ HARIS_DEMO_CHAT=true implies HARIS_DEMO_MODE=true (demo chat only ever "
        "talks to the offline demo dataset); forcing HARIS_DEMO_MODE on for this process.",
        file=sys.stderr,
    )
    DEMO_MODE = True
    os.environ["HARIS_DEMO_MODE"] = "true"

if AUTH_DISABLED and not DEBUG:
    _safe_print(
        "⚠️ WARNING: AUTH_DISABLED=true with DEBUG=false. This should only be used "
        "for local development — do not deploy with AUTH_DISABLED set.",
        file=sys.stderr,
    )


# Writes default to the validated caller. Invalid values fail closed at execution.
HARIS_EXECUTION_IDENTITY = os.getenv("HARIS_EXECUTION_IDENTITY", "obo").strip().lower()
