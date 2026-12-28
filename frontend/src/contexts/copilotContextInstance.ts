/**
 * CopilotContext instance - separated for Vite fast-refresh compatibility.
 * The CopilotProvider component is in CopilotContext.tsx.
 */

import { createContext } from 'react';
import type { CopilotContextValue } from './CopilotContext';

export const CopilotContext = createContext<CopilotContextValue | null>(null);
