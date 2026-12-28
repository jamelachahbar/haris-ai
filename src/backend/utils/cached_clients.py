"""
Centralized Azure client caching to avoid circular imports.

This module provides cached Azure clients without depending on agent_runner.py,
preventing circular import issues while still providing performance benefits.

Usage:
    from utils.cached_clients import get_azure_credential, get_kusto_client
    
    # Get cached clients
    credential = get_azure_credential()
    kusto_client = get_kusto_client("https://cluster.kusto.windows.net")
"""

import logging
import os
import threading
from functools import lru_cache
from typing import Any, Optional

logger = logging.getLogger(__name__)

# Global client caches
_azure_credential_cache = None
_kusto_client_cache = None
_resource_graph_client_cache = None
_cost_management_client_cache = None
_azure_openai_client_cache = None
_cosmos_client_cache = {}
_foundry_project_clients = {}
_foundry_project_lock = threading.Lock()


@lru_cache(maxsize=1)
def get_foundry_management_http_client():
    import requests

    return requests.Session()


def get_foundry_project_client(endpoint: str):
    """Reuse a project client and credential for guarded native MCP discovery."""
    if not endpoint:
        raise ValueError("Foundry project endpoint is required")
    with _foundry_project_lock:
        if endpoint not in _foundry_project_clients:
            from azure.ai.projects import AIProjectClient

            _foundry_project_clients[endpoint] = AIProjectClient(
                endpoint=endpoint, credential=get_azure_credential(),
                connection_timeout=5, read_timeout=10, retry_total=0,
            )
        return _foundry_project_clients[endpoint]


def get_azure_credential():
    """Get cached Azure credential or create new one."""
    global _azure_credential_cache
    
    if _azure_credential_cache is None:
        logger.info("🔐 Creating Azure credential (first time)")
        try:
            from azure.identity import ManagedIdentityCredential, AzureCliCredential, ChainedTokenCredential
            
            # Check if running in Azure Container Apps (AZURE_CLIENT_ID set)
            client_id = os.getenv("AZURE_CLIENT_ID")
            if client_id:
                # In Azure: use ONLY ManagedIdentityCredential with client_id
                logger.info(f"✅ Using user-assigned managed identity: {client_id[:8]}...")
                _azure_credential_cache = ManagedIdentityCredential(client_id=client_id)
            else:
                # Local development: try managed identity first, then CLI
                logger.info("⚠️ AZURE_CLIENT_ID not set, using fallback credentials for local development")
                tenant_id = os.getenv("AZURE_TENANT_ID")
                cli_kwargs = {"tenant_id": tenant_id} if tenant_id else {}
                _azure_credential_cache = ChainedTokenCredential(
                    ManagedIdentityCredential(),
                    AzureCliCredential(**cli_kwargs),
                )
            logger.info("✅ Azure credential created and cached")
        except Exception as e:
            logger.error(f"❌ Failed to create Azure credential: {str(e)}")
            raise
    else:
        logger.debug("🔄 Using cached Azure credential")
    
    return _azure_credential_cache


def get_kusto_client(cluster_url: str):
    """Get cached Kusto client or create new one."""
    global _kusto_client_cache
    
    if _kusto_client_cache is None:
        logger.info(f"🔐 Creating Kusto client for {cluster_url} (first time)")
        try:
            from azure.kusto.data import KustoClient, KustoConnectionStringBuilder
            
            # Check if running in Azure Container Apps (AZURE_CLIENT_ID set)
            client_id = os.getenv("AZURE_CLIENT_ID")
            if client_id:
                # In Azure: use ONLY managed identity with client_id
                logger.info(f"✅ Using user-assigned managed identity for Kusto: {client_id[:8]}...")
                kcsb = KustoConnectionStringBuilder.with_aad_managed_service_identity_authentication(
                    cluster_url,
                    client_id=client_id
                )
                _kusto_client_cache = KustoClient(kcsb)
                logger.info("✅ Kusto client created with user-assigned managed identity and cached")
            else:
                # Local development: try CLI auth first, then system-assigned managed identity
                try:
                    logger.debug("Trying Azure CLI authentication for Kusto (local dev)...")
                    kcsb = KustoConnectionStringBuilder.with_az_cli_authentication(cluster_url)
                    _kusto_client_cache = KustoClient(kcsb)
                    logger.info("✅ Kusto client created with CLI auth and cached")
                except Exception as cli_error:
                    logger.debug(f"CLI auth failed: {cli_error}, trying system-assigned managed identity...")
                    kcsb = KustoConnectionStringBuilder.with_aad_managed_service_identity_authentication(cluster_url)
                    _kusto_client_cache = KustoClient(kcsb)
                    logger.info("✅ Kusto client created with system-assigned managed identity and cached")
                
        except Exception as e:
            logger.error(f"❌ Failed to create Kusto client: {str(e)}")
            raise
    else:
        logger.debug("🔄 Using cached Kusto client")
    
    return _kusto_client_cache


def get_resource_graph_client():
    """Get cached Resource Graph client or create new one."""
    global _resource_graph_client_cache
    
    if _resource_graph_client_cache is None:
        logger.info("🔐 Creating Resource Graph client (first time)")
        try:
            from azure.mgmt.resourcegraph import ResourceGraphClient
            credential = get_azure_credential()
            _resource_graph_client_cache = ResourceGraphClient(credential)
            logger.info("✅ Resource Graph client created and cached")
        except Exception as e:
            logger.error(f"❌ Failed to create Resource Graph client: {str(e)}")
            raise
    else:
        logger.debug("🔄 Using cached Resource Graph client")
    
    return _resource_graph_client_cache


def get_cost_management_client():
    """Get cached Cost Management client or create new one."""
    global _cost_management_client_cache
    
    if _cost_management_client_cache is None:
        logger.info("🔐 Creating Cost Management client (first time)")
        try:
            from azure.mgmt.costmanagement import CostManagementClient
            credential = get_azure_credential()
            _cost_management_client_cache = CostManagementClient(credential)
            logger.info("✅ Cost Management client created and cached")
        except Exception as e:
            logger.error(f"❌ Failed to create Cost Management client: {str(e)}")
            raise
    else:
        logger.debug("🔄 Using cached Cost Management client")
    
    return _cost_management_client_cache


def get_azure_openai_client():
    """Get cached Azure OpenAI client or create new one.
    
    Authentication priority:
    1. Token-based auth (DefaultAzureCredential) - works with both Azure managed identity and local CLI
    2. Falls back to API key if token auth fails
    
    Note: Many Azure resources have key-based auth disabled, so token auth is preferred.
    """
    global _azure_openai_client_cache
    
    if _azure_openai_client_cache is None:
        logger.info("🔐 Creating Azure OpenAI client (first time)")
        try:
            from openai import AzureOpenAI
            from dotenv import load_dotenv
            
            load_dotenv()
            endpoint = os.getenv("AZURE_OPENAI_ENDPOINT") or os.getenv("OPEN_AI_ENDPOINT")
            
            if not endpoint:
                raise ValueError("AZURE_OPENAI_ENDPOINT or OPEN_AI_ENDPOINT must be set in environment")
            
            # Always try token-based auth first (works for both Azure and local CLI)
            logger.info("🔑 Using token-based authentication for Azure OpenAI")
            credential = get_azure_credential()
            
            # Create a token provider function that gets a fresh token on each call
            def azure_ad_token_provider():
                """Token provider for Azure OpenAI using DefaultAzureCredential."""
                token = credential.get_token("https://cognitiveservices.azure.com/.default")
                return token.token
            
            _azure_openai_client_cache = AzureOpenAI(
                azure_ad_token_provider=azure_ad_token_provider,
                azure_endpoint=endpoint,
                api_version="2024-12-01-preview",
            )
            logger.info("✅ Azure OpenAI client created with token-based auth")
        except Exception as e:
            logger.error(f"❌ Failed to create Azure OpenAI client: {str(e)}")
            raise
    else:
        logger.debug("🔄 Using cached Azure OpenAI client")
    
    return _azure_openai_client_cache


def get_cosmos_client(endpoint: str, credential=None):
    """Get a cached Cosmos DB client (singleton per account endpoint).

    Cosmos DB best practice (CRITICAL): reuse a single ``CosmosClient`` for the
    application lifetime. Each client owns its own TCP connection pool and
    endpoint-discovery cache, so creating one per store (memory, MCP servers,
    sessions) would triple the connections and waste resources. All Cosmos-backed
    stores share the same account, so they share one client here — keyed by
    endpoint in case a future store points at a different account.

    Auth is AAD/managed-identity only (no keys), via the shared cached credential.
    """
    endpoint = (endpoint or "").strip()
    if not endpoint:
        raise ValueError("endpoint is required for the Cosmos client")

    client = _cosmos_client_cache.get(endpoint)
    if client is None:
        host = endpoint.split("://", 1)[-1].rstrip("/")
        logger.info(f"🔐 Creating Cosmos DB client for {host} (first time)")
        try:
            from azure.cosmos import CosmosClient

            if credential is None:
                credential = get_azure_credential()

            from core.persistence_policy import strict_persistence

            # Constructor discovers the account synchronously, before container
            # readiness. Bound its SDK budget and both retry layers.
            options = {}
            if strict_persistence():
                options = dict(
                    timeout=5,
                    connection_timeout=5,
                    read_timeout=5,
                    retry_total=1,
                    retry_connect=1,
                    retry_read=1,
                    retry_status=1,
                    retry_backoff_max=1,
                    retry_throttle_total=1,
                    retry_throttle_backoff_max=1,
                )
            client = CosmosClient(endpoint, credential=credential, **options)
            _cosmos_client_cache[endpoint] = client
            logger.info("✅ Cosmos DB client created and cached (shared singleton)")
        except Exception as e:
            from core.persistence_policy import initialization_failed
            initialization_failed("COSMOS_ENDPOINT")
            logger.error(f"❌ Failed to create Cosmos DB client: {str(e)}")
            raise
    else:
        logger.debug("🔄 Using cached Cosmos DB client")

    return client


def get_cosmos_container(
    endpoint: str,
    database_id: str,
    container_id: str,
    partition_key_path: str,
    credential=None,
):
    """Resolve a Cosmos container client, skipping control-plane calls in Azure.

    In Azure the database + containers are provisioned by Bicep, so calling
    ``create_database_if_not_exists`` / ``create_container_if_not_exists`` on
    every cold start is wasted, rate-limited control-plane traffic. We therefore
    only create-if-missing for local/emulator runs (or when
    ``COSMOS_CREATE_IF_MISSING`` is set), and otherwise return plain references.

    Reuses the shared singleton client (see ``get_cosmos_client``).
    """
    client = get_cosmos_client(endpoint, credential=credential)

    create_if_missing = (
        "localhost" in endpoint
        or "127.0.0.1" in endpoint
        or os.environ.get("COSMOS_CREATE_IF_MISSING", "").strip().lower() in {"1", "true", "yes"}
    )

    from core.persistence_policy import strict_persistence
    if create_if_missing and not strict_persistence():
        try:
            from azure.cosmos import PartitionKey

            db = client.create_database_if_not_exists(id=database_id)
            return db.create_container_if_not_exists(
                id=container_id,
                partition_key=PartitionKey(path=partition_key_path),
            )
        except Exception as e:  # pragma: no cover - fall back to references
            logger.debug(f"Cosmos create-if-missing skipped ({container_id}): {e}")

    return client.get_database_client(database_id).get_container_client(container_id)


def clear_credential_caches():
    """Clear all cached credentials and clients."""
    global _azure_credential_cache, _kusto_client_cache, _resource_graph_client_cache, _cost_management_client_cache, _azure_openai_client_cache

    logger.info("🗑️ Clearing all cached credentials and clients")
    _azure_credential_cache = None
    _kusto_client_cache = None
    _resource_graph_client_cache = None
    _cost_management_client_cache = None
    _azure_openai_client_cache = None
    _cosmos_client_cache.clear()
    with _foundry_project_lock:
        for project in _foundry_project_clients.values():
            project.close()
        _foundry_project_clients.clear()
    logger.info("✅ All caches cleared")


def get_cache_status():
    """Get status of all cached clients for debugging."""
    return {
        "azure_credential": _azure_credential_cache is not None,
        "kusto_client": _kusto_client_cache is not None,
        "resource_graph_client": _resource_graph_client_cache is not None,
        "cost_management_client": _cost_management_client_cache is not None,
        "azure_openai_client": _azure_openai_client_cache is not None,
        "cosmos_client": len(_cosmos_client_cache) > 0,
    }


_federated_assertion_credentials: dict[str, Any] = {}
_federated_assertion_lock = threading.Lock()


def get_federated_assertion_credential(client_id: str):
    """Cached UAMI credential for client assertions; never CLI/system fallback."""
    if not client_id:
        raise ValueError("A user-assigned managed identity client id is required")
    with _federated_assertion_lock:
        if client_id not in _federated_assertion_credentials:
            from azure.identity import ManagedIdentityCredential

            _federated_assertion_credentials[client_id] = ManagedIdentityCredential(
                client_id=client_id
            )
        return _federated_assertion_credentials[client_id]
