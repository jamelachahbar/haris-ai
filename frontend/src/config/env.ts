// Runtime environment configuration helper
// This allows environment variables to be set at container runtime, not just build time

interface RuntimeEnv {
  // SECURITY NOTE: VITE_APPINSIGHTS_CONNECTION_STRING is intentionally excluded from
  // the public env-config.js file to prevent information disclosure. Use build-time
  // injection (import.meta.env) or server-side telemetry proxying instead.
  VITE_BACKEND_URL?: string;
  VITE_SHOW_INTRO_BANNER?: string;
  VITE_SHOW_MASCOT?: string;
  // Entra sign-in. These are public identifiers, not secrets: the SPA is a public
  // client and holds no credentials.
  VITE_AUTH_MODE?: string;
  VITE_ENTRA_SPA_CLIENT_ID?: string;
  VITE_ENTRA_TENANT_ID?: string;
  VITE_ENTRA_API_SCOPE?: string;
  VITE_IDLE_TIMEOUT_MINUTES?: string;
}

// Extend Window interface to include our runtime config
declare global {
  interface Window {
    _env_?: RuntimeEnv;
  }
}

// Load runtime config if it exists
const loadRuntimeConfig = async (): Promise<void> => {
  if (window._env_) {
    return; // Already loaded
  }
  
  try {
    // Try to load env-config.js dynamically
    const script = document.createElement('script');
    script.src = '/env-config.js';
    await new Promise((resolve) => {
      script.onload = resolve;
      script.onerror = () => {
        console.warn('⚠️ Could not load runtime config, using build-time environment variables');
        resolve(null); // Don't reject, just use fallback
      };
      document.head.appendChild(script);
    });
  } catch (error) {
    console.warn('⚠️ Runtime config load failed:', error);
  }
};

// Initialize runtime config on module load
loadRuntimeConfig();

/**
 * Get environment variable value
 * Priority: Runtime config (window._env_) > Build-time config (import.meta.env) > Inferred from location
 *
 * SECURITY NOTE: VITE_APPINSIGHTS_CONNECTION_STRING is only available via build-time
 * import.meta.env (not runtime window._env_) to prevent information disclosure through
 * the public /env-config.js file.
 */
export function getEnv(key: keyof RuntimeEnv): string {
  // First, try runtime config (set by env-config.sh at container startup)
  if (window._env_ && window._env_[key]) {
    return window._env_[key]!;
  }
  
  // Fall back to build-time config (for local development)
  const buildTimeValue = import.meta.env[key] as string;
  if (buildTimeValue) {
    return buildTimeValue;
  }

  // Final fallback for BACKEND_URL: try to infer from current location
  // This handles cases where frontend and backend are on the same origin (proxied)
  if (key === 'VITE_BACKEND_URL') {
    // Check if we're in a container environment (production) with no env set
    // In this case, assume backend is on same origin or use common defaults
    const origin = window.location.origin;
    
    // If running on localhost dev server (Vite default ports), assume backend is on 8080
    if (origin.includes('localhost:5173') || origin.includes('localhost:5174')) {
      console.warn('⚠️ VITE_BACKEND_URL not set, defaulting to http://localhost:8080');
      return 'http://localhost:8080';
    }
    
    // In production, if backend is proxied through same origin, use empty string
    // This makes URLs like /static/charts/... work as relative URLs
    console.warn('⚠️ VITE_BACKEND_URL not set, using same-origin (empty string)');
    return '';
  }

  return '';
}

export default {
  get APPINSIGHTS_CONNECTION_STRING() {
    // SECURITY: Only load from build-time environment, never from public runtime config
    return (import.meta.env.VITE_APPINSIGHTS_CONNECTION_STRING as string) || '';
  },
  get BACKEND_URL() {
    return getEnv('VITE_BACKEND_URL');
  },
  get SHOW_INTRO_BANNER() {
    const val = getEnv('VITE_SHOW_INTRO_BANNER');
    return val === 'true';  // default false when not set
  },
  get SHOW_MASCOT() {
    const val = getEnv('VITE_SHOW_MASCOT');
    return val === 'true';  // default false when not set
  },
  get ENTRA_SPA_CLIENT_ID() {
    return getEnv('VITE_ENTRA_SPA_CLIENT_ID');
  },
  get ENTRA_TENANT_ID() {
    return getEnv('VITE_ENTRA_TENANT_ID');
  },
  get ENTRA_API_SCOPE() {
    return getEnv('VITE_ENTRA_API_SCOPE');
  },
  /** password | entra | both. Falls back to entra once a client id is configured. */
  get AUTH_MODE() {
    const val = getEnv('VITE_AUTH_MODE');
    if (val) return val.toLowerCase();
    return getEnv('VITE_ENTRA_SPA_CLIENT_ID') ? 'both' : 'password';
  },
  /** Entra sign-in is only usable when both identifiers are present. */
  get ENTRA_ENABLED() {
    return Boolean(getEnv('VITE_ENTRA_SPA_CLIENT_ID') && getEnv('VITE_ENTRA_TENANT_ID'));
  },
  /** Minutes without activity before Haris signs the user out; 0 disables. Defaults to 30. */
  get IDLE_TIMEOUT_MINUTES() {
    const raw = getEnv('VITE_IDLE_TIMEOUT_MINUTES').trim();
    const minutes = raw === '' ? 30 : Number(raw);
    if (!Number.isFinite(minutes) || minutes < 0) return 30;
    return minutes === 0 ? 0 : Math.min(Math.max(minutes, 1), 1440);
  },
  /**
   * Local-dev auth bypass (VITE_AUTH_DISABLED=true) for running against a
   * backend with auth turned off. Build-time only and ignored in production
   * builds, so a runtime env-config.js can never switch the login gate off.
   */
  get AUTH_DISABLED() {
    return import.meta.env.DEV && String(import.meta.env.VITE_AUTH_DISABLED).toLowerCase() === 'true';
  },
};
