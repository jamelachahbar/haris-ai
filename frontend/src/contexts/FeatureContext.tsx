/* eslint-disable react-refresh/only-export-components */
import { createContext, useContext, useEffect, useState, type ReactNode } from 'react';
import { capabilitiesApi } from '../api/harnessApi';
import { useAuth } from './AuthContext';

export type Feature = 'action_center' | 'weekly_insights' | 'savings_ledger' | 'preflight';
const disabledFeatures = { action_center: false, weekly_insights: false, savings_ledger: false, preflight: false };
export const FeatureContext = createContext({ features: disabledFeatures, loading: false, failed: false });

export function FeatureProvider({ children }: { children: ReactNode }) {
  const { user, signedInWithEntra, sessionExpired } = useAuth();
  const identity = user && !sessionExpired
    ? JSON.stringify([user.user_id, user.username, user.tenant_id, signedInWithEntra]) : '';
  return <IdentityFeatures key={identity} identity={identity}>{children}</IdentityFeatures>;
}

export function useFeatures() {
  return useContext(FeatureContext);
}

export function featureForPath(path: string): Feature | undefined {
  const pathname = path.split(/[?#]/)[0];
  if (/^\/actions(?:\/|$)/.test(pathname)) return 'action_center';
  if (/^\/insights(?:\/|$)/.test(pathname)) return 'weekly_insights';
  if (/^\/savings(?:\/|$)/.test(pathname)) return 'savings_ledger';
  if (/^\/preflight(?:\/|$)/.test(pathname)) return 'preflight';
  return undefined;
}

function IdentityFeatures({ identity, children }: { identity: string; children: ReactNode }) {
  const [state, setState] = useState({ identity: '', features: disabledFeatures, loading: true, failed: false });
  useEffect(() => {
    if (!identity) return;
    const controller = new AbortController();
    let active = true;
    let generation = 0;
    const load = () => {
      const request = ++generation;
      void capabilitiesApi.get(controller.signal).then(features => {
        if (active && request === generation) setState({ identity, features, loading: false, failed: false });
      }).catch(() => {
        if (active && request === generation) setState({ identity, features: disabledFeatures, loading: false, failed: true });
      });
    };
    load();
    const onVisible = () => { if (!document.hidden) load(); };
    const interval = window.setInterval(load, 60_000);
    window.addEventListener('focus', load);
    document.addEventListener('visibilitychange', onVisible);
    return () => {
      active = false;
      controller.abort();
      window.clearInterval(interval);
      window.removeEventListener('focus', load);
      document.removeEventListener('visibilitychange', onVisible);
    };
  }, [identity]);
  const value = identity && state.identity === identity
    ? state : { features: disabledFeatures, loading: Boolean(identity), failed: false };
  return <FeatureContext.Provider value={value}>{children}</FeatureContext.Provider>;
}
