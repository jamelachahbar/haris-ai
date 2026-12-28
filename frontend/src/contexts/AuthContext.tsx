import React, { createContext, useContext, useState, useEffect, useCallback } from 'react';
import type { AccountInfo } from '@azure/msal-browser';
import { authAPI } from '../services/api';
import {
  onSessionExpired,
  startSessionHeartbeat,
  stopSessionHeartbeat,
  setHeartbeatBaseUrl,
} from '../utils/sessionManager';
import env from '../config/env';
import { getMsalInstance } from '../auth/msalInstance';
import { loginRequest } from '../auth/msalConfig';

interface User {
  username: string;
  [key: string]: unknown;
}

interface AuthContextType {
  user: User | null;
  loading: boolean;
  error: string | null;
  login: (username: string, password: string) => Promise<{ success: boolean; error?: string }>;
  loginWithEntra: () => Promise<void>;
  logout: () => Promise<void>;
  /** Sign out of Haris only (the Entra session stays) after the idle timeout. */
  signOutForInactivity: () => Promise<void>;
  signedOutForInactivity: boolean;
  checkAuth: () => Promise<void>;
  isAuthenticated: boolean;
  sessionExpired: boolean;
  /** Whether the "Sign in with Microsoft" option should be offered. */
  entraEnabled: boolean;
  /** Whether the current session came from Entra rather than the password form. */
  signedInWithEntra: boolean;
}

const AuthContext = createContext<AuthContextType | null>(null);

function userFromAccount(account: AccountInfo): User {
  return {
    username: account.username || account.name || 'Signed in',
    user_id: account.localAccountId,
    tenant_id: account.tenantId,
    name: account.name,
  };
}

export const AuthProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const [user, setUser] = useState<User | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [sessionExpired, setSessionExpired] = useState(false);
  const [signedInWithEntra, setSignedInWithEntra] = useState(false);
  const [signedOutForInactivity, setSignedOutForInactivity] = useState(false);

  const baseUrl = import.meta.env.DEV ? '' : (env.BACKEND_URL || '');
  const entraEnabled = env.ENTRA_ENABLED && Boolean(getMsalInstance());

  // Handle session expiry events from sessionManager
  const handleSessionExpired = useCallback(() => {
    console.warn('Session expired detected in AuthContext');
    setUser(null);
    setSessionExpired(true);
  }, []);

  // Check session on mount & start heartbeat
  useEffect(() => {
    if (env.AUTH_DISABLED) {
      console.warn('VITE_AUTH_DISABLED=true — skipping login (local dev only)');
      setUser({ username: 'local-dev' });
      setLoading(false);
      return;
    }

    const account = getMsalInstance()?.getActiveAccount();
    if (account) {
      setUser(userFromAccount(account));
      setSignedInWithEntra(true);
      setLoading(false);
      // No cookie heartbeat for Entra sessions: MSAL refreshes tokens silently,
      // so polling for expiry adds nothing.
      return;
    }

    void checkAuth();

    // Subscribe to session-expired events
    const unsubscribe = onSessionExpired(handleSessionExpired);

    // Start periodic heartbeat (every 2 min) + tab-visibility check
    setHeartbeatBaseUrl(baseUrl);
    startSessionHeartbeat(baseUrl);

    return () => {
      unsubscribe();
      stopSessionHeartbeat();
    };
  }, []);

  const checkAuth = async () => {
    if (env.AUTH_DISABLED) {
      setUser({ username: 'local-dev' });
      setLoading(false);
      return;
    }
    try {
      setLoading(true);
      const response = await authAPI.checkSession();
      
      if (response.authenticated) {
        setUser(response.user);
      } else {
        setUser(null);
      }
    } catch (err) {
      console.error('Auth check failed:', err);
      // On network/server error (server down, 404, 502, etc.), preserve
      // existing user state. Only clear user on an explicit auth rejection
      // (401/403), which the sessionManager heartbeat handles separately.
      const axiosErr = err as { 
        code?: string; 
        response?: { status?: number };
        message?: string;
      };
      const status = axiosErr?.response?.status;
      const isServerUnreachable = 
        axiosErr?.code === 'ERR_NETWORK' ||
        !axiosErr?.response ||
        status === 404 ||
        status === 502 ||
        status === 503 ||
        status === 504 ||
        axiosErr?.message?.includes('Network Error');
      
      if (!isServerUnreachable) {
        // Actual auth rejection (401/403) — clear user
        setUser(null);
      }
      // If server unreachable + no existing user, stays null (first load)
    } finally {
      setLoading(false);
    }
  };

  // Clear the session-expired flag when user performs a new login
  const login = async (username: string, password: string) => {
    setSessionExpired(false);
    setSignedOutForInactivity(false);
    try {
      setError(null);
      const response = await authAPI.login(username, password);
      
      if (response.success) {
        // Fetch user info after successful login
        const userInfo = await authAPI.getCurrentUser();
        setUser(userInfo);
        return { success: true };
      }
      
      return { success: false, error: 'Login failed' };
    } catch (err: unknown) {
      let errorMessage = 'Login failed';
      
      // Distinguish network/server errors from auth errors
      if (err && typeof err === 'object') {
        const axiosError = err as { 
          code?: string; 
          response?: { status?: number; data?: { detail?: string } };
          message?: string;
        };
        
        const status = axiosError.response?.status;
        const isServerUnreachable = 
          axiosError.code === 'ERR_NETWORK' ||         // Network error (CORS block, DNS, offline)
          !axiosError.response ||                       // No response at all
          status === 404 ||                             // Backend container off, ingress returns 404
          status === 502 ||                             // Bad gateway
          status === 503 ||                             // Service unavailable
          status === 504 ||                             // Gateway timeout
          axiosError.message?.includes('Network Error');// Fallback network detection
        
        if (isServerUnreachable) {
          errorMessage = 'Unable to reach the server. Please check that the service is running and try again.';
        } else {
          errorMessage = axiosError.response?.data?.detail || 'Invalid username or password.';
        }
      }
      
      setError(errorMessage);
      return { success: false, error: errorMessage };
    }
  };

  const logout = async () => {
    const msal = getMsalInstance();
    if (signedInWithEntra && msal) {
      setUser(null);
      // Redirects away, so nothing after this runs.
      await msal.logoutRedirect({ account: msal.getActiveAccount() ?? undefined });
      return;
    }

    try {
      await authAPI.logout();
    } catch (err) {
      console.error('Logout error:', err);
    } finally {
      setUser(null);
    }
  };

  const signOutForInactivity = useCallback(async () => {
    setSignedOutForInactivity(true);
    const msal = getMsalInstance();
    if (signedInWithEntra && msal) {
      // clearCache drops this app's tokens without ending the Entra session used by other apps.
      try {
        await msal.clearCache({ account: msal.getActiveAccount() ?? undefined });
      } catch (err) {
        console.error('Clearing the Entra token cache failed:', err);
      }
      msal.setActiveAccount(null);
      setSignedInWithEntra(false);
    } else if (!env.AUTH_DISABLED) {
      try {
        await authAPI.logout();
      } catch (err) {
        console.error('Logout error:', err);
      }
    }
    setUser(null);
  }, [signedInWithEntra]);

  const loginWithEntra = async () => {
    const msal = getMsalInstance();
    if (!msal) {
      setError('Microsoft sign-in is not configured for this deployment.');
      return;
    }
    setSessionExpired(false);
    setError(null);
    try {
      // Redirect rather than popup: popups are blocked by default in several
      // browsers and fail silently when the app is embedded.
      await msal.loginRedirect(loginRequest);
    } catch (err) {
      console.error('Entra sign-in failed:', err);
      setError('Microsoft sign-in failed. Please try again.');
    }
  };

  const value: AuthContextType = {
    user,
    loading,
    error,
    login,
    loginWithEntra,
    logout,
    signOutForInactivity,
    signedOutForInactivity,
    checkAuth,
    isAuthenticated: !!user,
    sessionExpired,
    entraEnabled,
    signedInWithEntra,
  };

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
};

export const useAuth = () => {
  const context = useContext(AuthContext);
  if (!context) {
    throw new Error('useAuth must be used within AuthProvider');
  }
  return context;
};
