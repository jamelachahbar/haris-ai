import { PublicClientApplication } from '@azure/msal-browser';
import env from '../config/env';
import { msalConfig } from './msalConfig';
import { installAxiosAuth, installFetchAuth, setMsalInstance } from './tokenProvider';

let instance: PublicClientApplication | null = null;

export function getMsalInstance(): PublicClientApplication | null {
  return instance;
}

/**
 * Initialise MSAL and complete any in-flight redirect.
 *
 * Must finish before the app renders: handleRedirectPromise() is what turns the
 * #code fragment from Entra into a cached account, and rendering first would
 * briefly show a signed-out UI and could clear the fragment.
 *
 * Resolves to false when Entra is not configured, leaving the app on cookie auth.
 */
export async function initializeAuth(): Promise<boolean> {
  if (!env.ENTRA_ENABLED) {
    console.info('[auth] Entra sign-in not configured; using password auth.');
    return false;
  }

  try {
    instance = new PublicClientApplication(msalConfig);
    await instance.initialize();

    const redirectResult = await instance.handleRedirectPromise();
    if (redirectResult?.account) {
      instance.setActiveAccount(redirectResult.account);
    } else if (!instance.getActiveAccount()) {
      const [existing] = instance.getAllAccounts();
      if (existing) {
        instance.setActiveAccount(existing);
      }
    }

    setMsalInstance(instance);
    installFetchAuth();
    installAxiosAuth();

    const active = instance.getActiveAccount();
    console.info(
      active
        ? `[auth] Entra session active for ${active.username}`
        : '[auth] Entra ready; no cached account (not signed in yet)'
    );
    return true;
  } catch (error) {
    // Falling back to cookie auth beats a blank page, but this must be loud:
    // otherwise a bad clientId looks like "sign-in button does nothing".
    console.error('[auth] MSAL initialisation failed; falling back to password auth.', error);
    instance = null;
    setMsalInstance(null);
    return false;
  }
}
