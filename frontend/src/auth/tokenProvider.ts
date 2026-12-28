import {
  InteractionRequiredAuthError,
  type IPublicClientApplication,
} from '@azure/msal-browser';
import axios, { type InternalAxiosRequestConfig } from 'axios';
import env from '../config/env';
import { apiRequest } from './msalConfig';

let msalInstance: IPublicClientApplication | null = null;

export function setMsalInstance(instance: IPublicClientApplication | null): void {
  msalInstance = instance;
}

/**
 * Acquire an access token for the Haris API.
 *
 * Returns null rather than throwing when the user is not signed in or Entra is
 * not configured, so the caller falls through to cookie auth instead of the app
 * breaking outright.
 */
export async function getAccessToken(): Promise<string | null> {
  if (!msalInstance || !env.ENTRA_ENABLED || apiRequest.scopes.length === 0) {
    return null;
  }

  const account = msalInstance.getActiveAccount() ?? msalInstance.getAllAccounts()[0];
  if (!account) {
    return null;
  }

  try {
    const result = await msalInstance.acquireTokenSilent({ ...apiRequest, account });
    return result.accessToken;
  } catch (error) {
    if (error instanceof InteractionRequiredAuthError) {
      // Refresh token expired or consent revoked: only a redirect can recover.
      await msalInstance.acquireTokenRedirect({ ...apiRequest, account });
      return null;
    }
    // Logged loudly: a silent failure here means every request goes out
    // unauthenticated and the UI just looks logged out for no visible reason.
    console.error('[auth] Failed to acquire an access token for the Haris API.', error);
    return null;
  }
}

/**
 * True for requests aimed at our own backend.
 *
 * Third-party origins must be excluded — leaking an access token to an unrelated
 * host would be a credential disclosure, not just a wasted header.
 */
function isBackendRequest(rawUrl: string): boolean {
  try {
    const backend = env.BACKEND_URL;
    if (backend && rawUrl.startsWith(backend)) {
      return true;
    }
    return new URL(rawUrl, window.location.origin).origin === window.location.origin;
  } catch {
    return false;
  }
}

function requestUrl(input: RequestInfo | URL): string {
  if (typeof input === 'string') return input;
  if (input instanceof URL) return input.href;
  return input.url;
}

let fetchPatched = false;

/**
 * Attach the bearer token to fetch calls aimed at the backend.
 *
 * Cookies were ambient — every existing call site got them for free. Tokens are
 * not, and this codebase has a dozen scattered fetch calls plus EventSource
 * connections. Patching the boundary keeps them all working, and means a new
 * call site cannot silently ship unauthenticated.
 */
export function installFetchAuth(): void {
  if (fetchPatched) return;
  fetchPatched = true;

  const originalFetch = window.fetch.bind(window);

  window.fetch = async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    if (!isBackendRequest(requestUrl(input))) {
      return originalFetch(input, init);
    }

    const token = await getAccessToken();
    if (!token) {
      return originalFetch(input, init);
    }

    const headers = new Headers(
      init?.headers ?? (input instanceof Request ? input.headers : undefined)
    );
    if (!headers.has('Authorization')) {
      headers.set('Authorization', `Bearer ${token}`);
    }

    if (input instanceof Request && !init) {
      // Rebuild from the Request so method and body survive.
      return originalFetch(new Request(input, { headers }));
    }
    return originalFetch(input, { ...init, headers });
  };
}

/** Axios request interceptor adding the bearer token. */
export async function attachAuthHeader(
  config: InternalAxiosRequestConfig
): Promise<InternalAxiosRequestConfig> {
  const token = await getAccessToken();
  if (token && !config.headers.Authorization) {
    config.headers.Authorization = `Bearer ${token}`;
  }
  return config;
}

/**
 * Axios instances created with axios.create() do not inherit interceptors from
 * the default instance, so each client registers its own. This covers the bare
 * axios calls in api/harisApi.ts.
 */
export function installAxiosAuth(): void {
  axios.interceptors.request.use(attachAuthHeader);
}

/** Headers for EventSource, which is XHR-based and bypasses the fetch patch. */
export async function eventSourceHeaders(): Promise<Record<string, string>> {
  const headers: Record<string, string> = { 'X-Requested-With': 'XMLHttpRequest' };
  const token = await getAccessToken();
  if (token) {
    headers.Authorization = `Bearer ${token}`;
  }
  return headers;
}
