"""
CSRF protection middleware using custom header check.
For SPA with same-origin API, requiring a custom header suffices for CSRF protection.
"""

from fastapi import Request, HTTPException, status
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response, JSONResponse
import logging

logger = logging.getLogger(__name__)

# HTTP methods that require CSRF protection
UNSAFE_METHODS = {"POST", "PUT", "DELETE", "PATCH"}

# Endpoints that don't require CSRF protection (e.g., login)
CSRF_EXEMPT_PATHS = {
    "/api/auth/login",  # Login needs to work without existing session
    # Preflight workflow endpoints: GitHub Actions OIDC bearer token only, no cookies, so no CSRF
    # risk. /api/preflight/verify/run is cookie-authenticated and stays protected.
    "/api/preflight/ingest",
    "/api/preflight/context",
    # "/a2a",  # A2A protocol — FUTURE: uncomment when A2A is enabled
    "/health",
    "/docs",
    "/openapi.json",
    "/redoc"
}


class CSRFMiddleware(BaseHTTPMiddleware):
    """
    CSRF protection middleware.
    
    For unsafe HTTP methods (POST, PUT, DELETE, PATCH), requires:
    1. Either a custom header (X-Requested-With or X-CSRF-Token)
    2. Or the endpoint is in the exempt list
    
    This is sufficient protection when:
    - SameSite cookie attribute is set (Lax or Strict)
    - API and frontend are on the same origin or trusted CORS origins
    """
    
    def __init__(self, app, required_header: str = "X-Requested-With"):
        """
        Initialize CSRF middleware.
        
        Args:
            app: FastAPI application
            required_header: Name of required custom header (default: X-Requested-With)
        """
        super().__init__(app)
        self.required_header = required_header.lower()
        self.exempt_paths = CSRF_EXEMPT_PATHS
        logger.info(f"CSRF protection enabled (required header: {required_header})")
    
    async def dispatch(self, request: Request, call_next):
        # Always allow OPTIONS (CORS preflight)
        if request.method == "OPTIONS":
            return await call_next(request)

        # Skip CSRF for safe methods
        if request.method not in UNSAFE_METHODS:
            return await call_next(request)

        # Check exempt paths
        path = request.url.path
        if any(path.startswith(p) for p in self.exempt_paths):
            return await call_next(request)

        # Accept custom header (X-Requested-With) OR CSRF token/cookie pair
        has_custom_header = request.headers.get(self.required_header) is not None
        
        if has_custom_header:
            return await call_next(request)

        # Fall back to CSRF token + cookie check
        csrf_token = request.headers.get("x-csrf-token") or request.headers.get("X-CSRF-Token")
        csrf_cookie = request.cookies.get("csrf_token")

        if not csrf_token or not csrf_cookie or csrf_token != csrf_cookie:
            logger.warning(f"CSRF validation failed for {request.method} {path}")
            return JSONResponse(
                status_code=403,
                content={"detail": "CSRF token missing or invalid"}
            )

        # CSRF valid - proceed
        try:
            response = await call_next(request)
            return response
        except RuntimeError as e:
            if "No response returned" in str(e):
                logger.error(f"No response returned for {request.method} {path}")
                return JSONResponse(
                    status_code=500,
                    content={"detail": "Internal server error - no response generated"}
                )
            raise
