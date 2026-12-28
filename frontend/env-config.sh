#!/bin/sh
# This script injects runtime environment variables into the React app
# It runs automatically via nginx's /docker-entrypoint.d/ mechanism

echo "========================================="
echo "🚀 Runtime Environment Configuration"
echo "========================================="
echo "VITE_BACKEND_URL: ${VITE_BACKEND_URL}"
echo "========================================="

# Create runtime config file with only non-sensitive public configuration
# SECURITY: Application Insights connection string should be configured server-side
# or via environment variables, NOT exposed in publicly accessible JavaScript files
cat > /usr/share/nginx/html/env-config.js << EOF
window._env_ = {
  VITE_BACKEND_URL: "${VITE_BACKEND_URL}",
  VITE_SHOW_INTRO_BANNER: "${VITE_SHOW_INTRO_BANNER:-false}",
  VITE_SHOW_MASCOT: "${VITE_SHOW_MASCOT:-false}",
  VITE_AUTH_MODE: "${VITE_AUTH_MODE:-}",
  VITE_ENTRA_SPA_CLIENT_ID: "${VITE_ENTRA_SPA_CLIENT_ID:-}",
  VITE_ENTRA_TENANT_ID: "${VITE_ENTRA_TENANT_ID:-}",
  VITE_ENTRA_API_SCOPE: "${VITE_ENTRA_API_SCOPE:-}",
  VITE_IDLE_TIMEOUT_MINUTES: "${VITE_IDLE_TIMEOUT_MINUTES:-30}"
};
EOF

echo "✅ Runtime environment configuration created at /usr/share/nginx/html/env-config.js"
echo "File contents:"
cat /usr/share/nginx/html/env-config.js
echo "========================================="
