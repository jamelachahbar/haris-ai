import { LogLevel, type Configuration } from '@azure/msal-browser';
import env from '../config/env';

// Must exactly match a redirect URI registered on the SPA app registration
// (infra/modules/entra-auth.bicep registers the frontend FQDN and localhost:5173).
// window.location.origin has no trailing slash, matching how they are registered.
const redirectUri = window.location.origin;

export const msalConfig: Configuration = {
  auth: {
    clientId: env.ENTRA_SPA_CLIENT_ID,
    authority: `https://login.microsoftonline.com/${env.ENTRA_TENANT_ID}`,
    redirectUri,
    postLogoutRedirectUri: redirectUri,
  },
  cache: {
    // sessionStorage over localStorage: tokens die with the tab rather than
    // persisting on disk. Costs a silent re-auth when opening a new tab.
    cacheLocation: 'sessionStorage',
  },
  system: {
    loggerOptions: {
      logLevel: LogLevel.Warning,
      piiLoggingEnabled: false,
      loggerCallback: (level, message, containsPii) => {
        if (containsPii) return;
        if (level === LogLevel.Error) console.error('[msal]', message);
        else if (level === LogLevel.Warning) console.warn('[msal]', message);
      },
    },
  },
};

/** Scopes requested for the Haris API. */
export const apiRequest = {
  scopes: env.ENTRA_API_SCOPE ? [env.ENTRA_API_SCOPE] : [],
};

/** Scopes requested at sign-in. */
export const loginRequest = {
  scopes: env.ENTRA_API_SCOPE ? [env.ENTRA_API_SCOPE] : ['openid', 'profile'],
};
