"""
Custom credential wrapper for Azure AI Projects SDK.

NOTE: As of azure-ai-projects 2.0.0b4 and agent-framework-core 1.0.0rc2,
DefaultAzureCredential works directly for both Hub and Project endpoints.
This wrapper is kept for backward compatibility with older code paths
but is no longer needed for new code — use DefaultAzureCredential directly.

Legacy behavior:
- Azure AI Hub (legacy): uses https://ml.azure.com/.default
- Azure AI Project (Cognitive Services): uses https://ai.azure.com/.default
"""

from azure.core.credentials import TokenCredential, AccessToken
from typing import Any, Optional


class AzureAICredentialWrapper(TokenCredential):
    """
    Wrapper credential that uses the correct scope for Azure AI services.
    
    NOTE: As of azure-ai-projects 2.0.0b4, the SDK handles scope resolution
    automatically. This wrapper is retained for backward compatibility with
    code paths that still reference it (e.g. legacy test scripts).
    
    For new code, use DefaultAzureCredential directly with AIProjectClient.
    """
    
    def __init__(self, credential: TokenCredential, use_cognitive_services_scope: bool = True):
        """
        Initialize the wrapper with an underlying credential.
        
        Args:
            credential: The actual credential to use (AzureCliCredential, ManagedIdentityCredential, etc.)
            use_cognitive_services_scope: If True, uses Cognitive Services scope for AI Projects.
                                         If False, uses ML scope for AI Hubs.
        """
        self._credential = credential
        self._use_cognitive_services_scope = use_cognitive_services_scope
        
    def get_token(self, *scopes: str, **kwargs: Any) -> AccessToken:
        """
        Get an access token with the appropriate scope.
        
        Args:
            *scopes: The requested scopes
            **kwargs: Additional keyword arguments
            
        Returns:
            AccessToken with the correct scope for the deployment type
        """
        # Convert scopes to list for easier manipulation
        corrected_scopes = list(scopes)
        
        # If ML scope is requested and we're using Cognitive Services (PROJECT_ENDPOINT mode)
        if self._use_cognitive_services_scope:
            for i, scope in enumerate(corrected_scopes):
                if scope in ["https://ml.azure.com/.default", "https://ml.azure.com"]:
                    # Replace ML scope with AI.azure.com scope for AI Projects (Cognitive Services-based)
                    corrected_scopes[i] = "https://ai.azure.com/.default"
                    print(f"🔧 Using ai.azure.com scope for AI Project (Cognitive Services-based)")
                    break
        else:
            # For Azure AI Hub, keep the ML scope as-is
            _ml_scopes = {"https://ml.azure.com/.default", "https://ml.azure.com"}
            if any(s in _ml_scopes for s in corrected_scopes):
                print(f"🔧 Using ML scope for Azure AI Hub")
        
        # Get token with corrected scopes (or original if no changes needed)
        return self._credential.get_token(*corrected_scopes, **kwargs)
    
    def close(self) -> None:
        """Close the underlying credential if it supports closing."""
        if hasattr(self._credential, "close"):
            self._credential.close()
    
    def __enter__(self):
        """Context manager entry."""
        if hasattr(self._credential, "__enter__"):
            self._credential.__enter__()
        return self
    
    def __exit__(self, *args):
        """Context manager exit."""
        if hasattr(self._credential, "__exit__"):
            self._credential.__exit__(*args)
