import { useEffect, useState } from 'react';
import { skillFactoryApi } from '../api/platformApi';

const DRAFTS_CHANGED = 'haris:skill-drafts-changed';

export function notifySkillDraftsChanged(): void {
  window.dispatchEvent(new Event(DRAFTS_CHANGED));
}

/** Skill drafts waiting for this user. Zero while signed out, unknown or unavailable. */
export function useSkillDraftCount(identity: string): number {
  const [state, setState] = useState({ identity: '', count: 0 });
  useEffect(() => {
    if (!identity) return;
    let active = true;
    let latest = 0;
    const load = () => {
      if (document.hidden) return;
      const request = ++latest;
      const show = (count: number) => {
        if (active && request === latest) setState({ identity, count });
      };
      skillFactoryApi.countProposed().then(show, () => show(0));
    };
    load();
    // Haris drafts in the background after an answer, so nothing on the page announces a new one.
    const interval = window.setInterval(load, 120_000);
    window.addEventListener('focus', load);
    window.addEventListener(DRAFTS_CHANGED, load);
    document.addEventListener('visibilitychange', load);
    return () => {
      active = false;
      window.clearInterval(interval);
      window.removeEventListener('focus', load);
      window.removeEventListener(DRAFTS_CHANGED, load);
      document.removeEventListener('visibilitychange', load);
    };
  }, [identity]);
  return identity && state.identity === identity ? state.count : 0;
}
