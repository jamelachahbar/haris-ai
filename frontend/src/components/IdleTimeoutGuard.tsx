import React, { useEffect, useRef, useState } from 'react';
import {
  Button,
  Dialog,
  DialogActions,
  DialogBody,
  DialogContent,
  DialogSurface,
  DialogTitle,
} from '@fluentui/react-components';
import { useAuth } from '../contexts/AuthContext';
import env from '../config/env';
import { hasWorkInProgress, idleState, lastActivity, recordActivity } from '../utils/idleActivity';

const ACTIVITY_EVENTS = ['pointerdown', 'pointermove', 'keydown', 'wheel', 'touchstart', 'scroll'] as const;

function formatRemaining(ms: number): string {
  const seconds = Math.ceil(ms / 1000);
  return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`;
}

/** Signs the user out of Haris after the configured period without activity, with a warning first. */
const IdleTimeoutGuard: React.FC = () => {
  const { user, signOutForInactivity, logout } = useAuth();
  const timeoutMinutes = env.IDLE_TIMEOUT_MINUTES;
  const enabled = Boolean(user) && timeoutMinutes > 0 && !env.AUTH_DISABLED;
  const [remainingMs, setRemainingMs] = useState<number | null>(null);
  const warningRef = useRef(false);
  const signingOutRef = useRef(false);

  useEffect(() => {
    if (!enabled) return;
    const timeoutMs = timeoutMinutes * 60_000;
    signingOutRef.current = false;
    recordActivity(true);

    // While the warning is showing, only an explicit choice keeps the session.
    const onActivity = () => { if (!warningRef.current) recordActivity(); };
    ACTIVITY_EVENTS.forEach((name) => window.addEventListener(name, onActivity, { passive: true, capture: true }));

    const check = () => {
      if (signingOutRef.current) return;
      const now = Date.now();
      if (hasWorkInProgress()) recordActivity(false, now);
      const state = idleState(now, lastActivity(now), timeoutMs);
      if (state.phase === 'expired') {
        signingOutRef.current = true;
        warningRef.current = false;
        setRemainingMs(null);
        void signOutForInactivity();
        return;
      }
      warningRef.current = state.phase === 'warning';
      setRemainingMs(warningRef.current ? state.remainingMs : null);
    };
    const interval = window.setInterval(check, 1_000);
    // Background tabs throttle timers; re-check as soon as the tab is visible again.
    document.addEventListener('visibilitychange', check);
    check();
    return () => {
      window.clearInterval(interval);
      document.removeEventListener('visibilitychange', check);
      ACTIVITY_EVENTS.forEach((name) => window.removeEventListener(name, onActivity, { capture: true }));
      warningRef.current = false;
    };
  }, [enabled, timeoutMinutes, signOutForInactivity]);

  if (!enabled || remainingMs === null) return null;

  const staySignedIn = () => {
    warningRef.current = false;
    recordActivity(true);
    setRemainingMs(null);
  };

  return (
    <Dialog open modalType="alert" onOpenChange={(_, data) => { if (!data.open) staySignedIn(); }}>
      <DialogSurface aria-describedby="idle-timeout-description">
        <DialogBody>
          <DialogTitle>Are you still there?</DialogTitle>
          <DialogContent id="idle-timeout-description">
            For your security, Haris will sign you out in <strong>{formatRemaining(remainingMs)}</strong> because
            there has been no activity for a while.
          </DialogContent>
          <DialogActions>
            <Button onClick={() => { signingOutRef.current = true; setRemainingMs(null); void logout(); }}>
              Sign out
            </Button>
            <Button appearance="primary" onClick={staySignedIn}>Stay signed in</Button>
          </DialogActions>
        </DialogBody>
      </DialogSurface>
    </Dialog>
  );
};

export default IdleTimeoutGuard;
