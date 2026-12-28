"""
Centralized Azure client management with caching.

This module provides cached Azure clients to avoid re-authentication on every tool call.
All clients are created once and reused across the application.

Usage:
    from utils.azure_clients import get_azure_credential, get_resource_graph_client
    
    # Get cached clients
    credential = get_azure_credential()
    rg_client = get_resource_graph_client()
"""

import os
import logging
from typing import Any

logger = logging.getLogger(__name__)

# Import the cached client functions from cached_clients module
try:
    from utils.cached_clients import (
        get_azure_credential,
        get_kusto_client,
        get_resource_graph_client,
        get_cost_management_client,
        get_azure_openai_client,
        clear_credential_caches,
        get_cache_status
    )
    
    # Re-export for easy importing
    __all__ = [
        'get_azure_credential',
        'get_kusto_client', 
        'get_resource_graph_client',
        'get_cost_management_client',
        'get_azure_openai_client',
        'clear_credential_caches',
        'get_cache_status'
    ]
    
except ImportError as e:
    logger.warning(f"Could not import cached client functions: {e}")
    logger.warning("Falling back to creating clients on each call")
    
    # Fallback implementations that create clients on each call
    def get_azure_credential():
        """Fallback: Create credential on each call."""
        from azure.identity import AzureCliCredential, ChainedTokenCredential, ManagedIdentityCredential
        client_id = os.getenv("AZURE_CLIENT_ID")
        if client_id:
            return ManagedIdentityCredential(client_id=client_id)
        tenant_id = os.getenv("AZURE_TENANT_ID")
        cli_kwargs = {"tenant_id": tenant_id} if tenant_id else {}
        return ChainedTokenCredential(
            ManagedIdentityCredential(),
            AzureCliCredential(**cli_kwargs),
        )
    
    def get_kusto_client(cluster_url: str):
        """Fallback: Create Kusto client on each call."""
        from azure.kusto.data import KustoClient, KustoConnectionStringBuilder
        import os
        
        # Check if running in Azure Container Apps (AZURE_CLIENT_ID set)
        client_id = os.getenv("AZURE_CLIENT_ID")
        if client_id:
            # In Azure: use ONLY managed identity with client_id
            kcsb = KustoConnectionStringBuilder.with_aad_managed_service_identity_authentication(
                cluster_url,
                client_id=client_id
            )
            return KustoClient(kcsb)
        else:
            # Local development: try CLI first, then system-assigned managed identity
            try:
                kcsb = KustoConnectionStringBuilder.with_az_cli_authentication(cluster_url)
                return KustoClient(kcsb)
            except Exception:
                kcsb = KustoConnectionStringBuilder.with_aad_managed_service_identity_authentication(cluster_url)
                return KustoClient(kcsb)
    
    def get_resource_graph_client():
        """Fallback: Create Resource Graph client on each call."""
        from azure.mgmt.resourcegraph import ResourceGraphClient
        return ResourceGraphClient(get_azure_credential())
    
    def get_cost_management_client():
        """Fallback: Create Cost Management client on each call."""
        from azure.mgmt.costmanagement import CostManagementClient
        return CostManagementClient(get_azure_credential())
    
    def get_azure_openai_client():
        """Fallback: Create Azure OpenAI client on each call."""
        from openai import AzureOpenAI
        endpoint = os.getenv("AZURE_OPENAI_ENDPOINT") or os.getenv("OPEN_AI_ENDPOINT")
        api_key = os.getenv("AZURE_OPENAI_KEY")
        
        if not endpoint:
            raise ValueError("Azure OpenAI endpoint not found in environment variables")
        
        if api_key:            return AzureOpenAI(
                azure_endpoint=endpoint,
                api_key=api_key,
                api_version="2024-02-01"
            )
        else:
            credential = get_azure_credential()
            return AzureOpenAI(
                azure_endpoint=endpoint,
                azure_ad_token_provider=lambda: credential.get_token("https://cognitiveservices.azure.com/.default").token,
                api_version="2024-02-01"
            )
    
    def clear_credential_caches():
        """Fallback: No-op since no caching in fallback mode."""
        pass
    
    def get_cache_status():
        """Fallback: Return empty status since no caching in fallback mode."""
        return {
            "azure_credential": False,
            "kusto_client": False,
            "resource_graph_client": False,
            "cost_management_client": False,
            "azure_openai_client": False,
        }
    
    __all__ = [
        'get_azure_credential',
        'get_kusto_client', 
        'get_resource_graph_client',
        'get_cost_management_client',
        'get_azure_openai_client',
        'clear_credential_caches',
        'get_cache_status'
    ]
