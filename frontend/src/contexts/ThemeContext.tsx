// src/contexts/ThemeContext.tsx
import { createContext, useContext, useEffect, useState, type ReactNode } from "react";

type ThemeMode = "light" | "dark" | "system";

interface ThemeContextValue {
  /** The resolved theme — always "light" or "dark" */
  isDark: boolean;
  /** The user's explicit preference */
  mode: ThemeMode;
  /** Switch between "light", "dark", or "system" */
  setMode: (mode: ThemeMode) => void;
}

// eslint-disable-next-line react-refresh/only-export-components
export const ThemeContext = createContext<ThemeContextValue | null>(null);

const STORAGE_KEY = "finelle-theme-mode";

function resolveSystemDark() {
  return window.matchMedia("(prefers-color-scheme: dark)").matches;
}

export function ThemeProvider({ children }: { children: ReactNode }) {
  const [mode, setModeState] = useState<ThemeMode>(() => {
    const stored = localStorage.getItem(STORAGE_KEY);
    if (stored === "light" || stored === "dark" || stored === "system") return stored;
    return "system";
  });

  const [systemDark, setSystemDark] = useState(resolveSystemDark);

  // Listen for OS theme changes
  useEffect(() => {
    const mq = window.matchMedia("(prefers-color-scheme: dark)");
    const handler = (e: MediaQueryListEvent) => setSystemDark(e.matches);
    mq.addEventListener("change", handler);
    return () => mq.removeEventListener("change", handler);
  }, []);

  const setMode = (m: ThemeMode) => {
    setModeState(m);
    localStorage.setItem(STORAGE_KEY, m);
  };

  const isDark = mode === "system" ? systemDark : mode === "dark";

  // Sync data-theme attribute on <html> for CSS selectors
  // Also broadcast theme changes to MCP Apps iframes
  useEffect(() => {
    const theme = isDark ? "dark" : "light";
    document.documentElement.setAttribute("data-theme", theme);
    document.querySelectorAll<HTMLIFrameElement>("iframe[data-mcp-app]").forEach(iframe => {
      try {
        // MCP Apps standard (SEP-1865): JSON-RPC notification
        iframe.contentWindow?.postMessage({
          jsonrpc: "2.0",
          method: "ui/notifications/host-context-changed",
          params: { theme },
        }, "*");
        // Legacy: keep for backward compat with Views not yet on MCP Apps spec
        iframe.contentWindow?.postMessage({ type: "finelle-theme-change", theme }, "*");
      } catch { /* cross-origin / not ready */ }
    });
  }, [isDark]);

  return (
    <ThemeContext.Provider value={{ isDark, mode, setMode }}>
      {children}
    </ThemeContext.Provider>
  );
}

// eslint-disable-next-line react-refresh/only-export-components
export function useTheme() {
  const ctx = useContext(ThemeContext);
  if (!ctx) throw new Error("useTheme must be used within ThemeProvider");
  return ctx;
}
