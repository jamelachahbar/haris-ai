import React, { useEffect, useRef, useState, useCallback } from 'react';
import env from '../config/env';
import { useTheme } from '../contexts/ThemeContext';
import { withWidgetThemeHint } from '../utils/widgetTheme';
import './McpAppFrame.css';

// ── MCP Apps Spec Types (SEP-1865) ────────────────────────────────────────────

export interface McpUiResourceMeta {
  csp?: {
    connectDomains?: string[];
    resourceDomains?: string[];
    frameDomains?: string[];
  };
  permissions?: {
    camera?: Record<string, never>;
    microphone?: Record<string, never>;
    geolocation?: Record<string, never>;
    clipboardWrite?: Record<string, never>;
  };
  prefersBorder?: boolean;
  /** Accessible name for the frame (agent-generated widgets). */
  title?: string;
  description?: string;
}

interface McpAppFrameProps {
  resourceUri: string;
  fallbackContent?: React.ReactNode;
  onUserSelection?: (selection: { type: string; value: unknown }) => void;
  onMessage?: (message: { role: string; content: string }) => void;
  toolInput?: Record<string, unknown>;
  toolResult?: unknown;
  resourceMeta?: McpUiResourceMeta;
  onToolCall?: (toolName: string, args: Record<string, unknown>) => Promise<unknown>;
  /** View HTML delivered inline (agent-generated widgets); skips the resource fetch. */
  inlineHtml?: string;
}

// ── Host style variables (Haris tokens → MCP Apps standard names) ───────────

function buildHostStyleVariables(isDark: boolean): Record<string, string> {
  return {
    '--color-background-primary': isDark ? '#292a2d' : '#ffffff',
    '--color-background-secondary': isDark ? '#303134' : '#f8f9fa',
    '--color-text-primary': isDark ? '#e8eaed' : '#3c4043',
    '--color-text-secondary': isDark ? '#9aa0a6' : '#5f6368',
    '--color-border-primary': isDark ? '#3c4043' : '#e8eaed',
    '--font-sans': "'Google Sans', -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif",
    '--border-radius-sm': '8px',
    '--border-radius-md': '12px',
  };
}

// ── Sandbox proxy ─────────────────────────────────────────────────────────────
// Views load inside /sandbox-proxy.html (served with its own CSP by nginx), which
// renders the View HTML in an inner `allow-scripts` iframe and relays postMessage
// traffic. This keeps the app shell's strict CSP away from View content (a blob:
// iframe would inherit it and block CDN scripts) and lets each resource's
// declared `_meta.ui.csp` be enforced.

const SANDBOX_PROXY_URL = `${import.meta.env.BASE_URL}sandbox-proxy.html`;
const SANDBOX_PROXY_TIMEOUT_MS = 10_000;
const VIEW_SANDBOX = 'allow-scripts';
let proxyLoadCounter = 0;

// ── View-initiated chat messages ──────────────────────────────────────────────
// View HTML can be model-generated, so a message it posts is not proof that the
// user asked for it. Only accept one right after a real click/keypress (user
// activation propagates from the view frame to this window), rate-limit it, and
// never auto-send text from agent-generated widgets.

const WIDGET_URI_PREFIX = 'ui://haris-widgets/';
const MAX_VIEW_MESSAGE_CHARS = 2000;
const VIEW_MESSAGE_COOLDOWN_MS = 1500;

function hasTransientUserActivation(): boolean {
  const activation = (navigator as Navigator & { userActivation?: { isActive?: boolean } }).userActivation;
  return activation?.isActive === true;
}

function viewMessageLength(value: unknown): number {
  return Array.isArray(value) ? value.map(String).join(', ').length : String(value ?? '').length;
}

// ── URL validation for ui/open-link ───────────────────────────────────────────

function isValidOpenLinkUrl(url: unknown): url is string {
  if (typeof url !== 'string') return false;
  try {
    const parsed = new URL(url);
    return parsed.protocol === 'https:' || parsed.protocol === 'http:';
  } catch {
    return false;
  }
}

// ── Component ─────────────────────────────────────────────────────────────────

const McpAppFrame: React.FC<McpAppFrameProps> = ({
  resourceUri,
  fallbackContent = null,
  onUserSelection,
  onMessage,
  toolInput,
  toolResult,
  resourceMeta,
  onToolCall,
  inlineHtml,
}) => {
  const iframeRef = useRef<HTMLIFrameElement>(null);
  const viewHtmlRef = useRef<string | null>(null);
  const declaredCspRef = useRef<McpUiResourceMeta['csp'] | null>(null);
  const proxyReadyRef = useRef(false);
  const [status, setStatus] = useState<'loading' | 'ready' | 'error'>('loading');
  const [iframeHeight, setIframeHeight] = useState(300);
  const viewInitializedRef = useRef(false);
  const lastViewMessageAtRef = useRef(0);
  const { isDark } = useTheme();

  // Helpers to send JSON-RPC messages to iframe
  const sendJsonRpc = useCallback(
    (message: Record<string, unknown>) => {
      try {
        iframeRef.current?.contentWindow?.postMessage(message, '*');
      } catch { /* iframe not ready */ }
    },
    [],
  );

  const sendJsonRpcResponse = useCallback(
    (id: unknown, result: unknown) => {
      sendJsonRpc({ jsonrpc: '2.0', id, result });
    },
    [sendJsonRpc],
  );

  const sendJsonRpcNotification = useCallback(
    (method: string, params: unknown) => {
      sendJsonRpc({ jsonrpc: '2.0', method, params });
    },
    [sendJsonRpc],
  );

  // Build host context for ui/initialize response (F-001, F-003, F-005)
  const buildHostContext = useCallback(() => ({
    theme: isDark ? 'dark' : 'light',
    styles: { variables: buildHostStyleVariables(isDark) },
    displayMode: 'inline' as const,
    availableDisplayModes: ['inline'],
    containerDimensions: { maxHeight: 600 },
    locale: navigator.language,
    platform: 'web' as const,
  }), [isDark]);

  useEffect(() => {
    if (viewInitializedRef.current) {
      sendJsonRpcNotification('ui/notifications/host-context-changed', buildHostContext());
    }
  }, [buildHostContext, sendJsonRpcNotification]);

  // Get the View HTML (inline for agent-generated widgets, otherwise fetched
  // from the backend), then load the sandbox proxy, which receives the HTML
  // once it reports `sandbox-proxy-ready`.
  useEffect(() => {
    let cancelled = false;
    let proxyTimer: ReturnType<typeof setTimeout> | undefined;

    const loadProxy = (html: string, declaredCsp: McpUiResourceMeta['csp'] | null) => {
      viewHtmlRef.current = html;
      declaredCspRef.current = declaredCsp;
      setStatus('ready');
      proxyLoadCounter += 1;
      if (iframeRef.current) iframeRef.current.src = `${SANDBOX_PROXY_URL}?v=${proxyLoadCounter}`;
      proxyTimer = setTimeout(() => {
        if (!cancelled && !proxyReadyRef.current) {
          console.error('McpAppFrame: sandbox proxy did not respond', resourceUri);
          setStatus('error');
        }
      }, SANDBOX_PROXY_TIMEOUT_MS);
    };

    const fetchHtml = async () => {
      setStatus('loading');
      viewInitializedRef.current = false;
      proxyReadyRef.current = false;
      viewHtmlRef.current = null;
      declaredCspRef.current = null;

      if (inlineHtml != null) {
        if (!inlineHtml.trim()) {
          console.error('McpAppFrame: inline widget HTML is empty', resourceUri);
          setStatus('error');
          return;
        }
        loadProxy(inlineHtml, null);
        return;
      }

      try {
        const baseUrl = import.meta.env.DEV ? '' : env.BACKEND_URL;
        const res = await fetch(`${baseUrl}/api/mcp/resources/read`, {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            'X-Requested-With': 'XMLHttpRequest',
          },
          credentials: 'include',
          body: JSON.stringify({ uri: resourceUri }),
        });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        const html = data.text ?? data.contents?.[0]?.text;
        if (cancelled) return;
        if (typeof html !== 'string' || !html.trim()) {
          console.error('McpAppFrame: resource contained no HTML', resourceUri);
          setStatus('error');
          return;
        }
        loadProxy(html, data.contents?.[0]?._meta?.ui?.csp ?? data._meta?.ui?.csp ?? null);
      } catch (err) {
        console.error('McpAppFrame: failed to load resource', resourceUri, err);
        if (!cancelled) setStatus('error');
      }
    };
    fetchHtml();
    return () => {
      cancelled = true;
      if (proxyTimer) clearTimeout(proxyTimer);
    };
  }, [resourceUri, inlineHtml]);

  // Forward tool input/result when they arrive or after view initializes
  useEffect(() => {
    if (!viewInitializedRef.current) return;
    if (toolInput != null) {
      sendJsonRpcNotification('ui/notifications/tool-input', { arguments: toolInput });
    }
  }, [toolInput, sendJsonRpcNotification]);

  useEffect(() => {
    if (!viewInitializedRef.current) return;
    if (toolResult != null) {
      sendJsonRpcNotification('ui/notifications/tool-result', toolResult);
    }
  }, [toolResult, sendJsonRpcNotification]);

  // Handle postMessage from the iframe — JSON-RPC 2.0 + legacy
  const acceptViewMessage = useCallback((value: unknown): boolean => {
    const length = viewMessageLength(value);
    if (length === 0 || length > MAX_VIEW_MESSAGE_CHARS) return false;
    if (!hasTransientUserActivation()) return false;
    const now = Date.now();
    if (now - lastViewMessageAtRef.current < VIEW_MESSAGE_COOLDOWN_MS) return false;
    lastViewMessageAtRef.current = now;
    return true;
  }, []);

  const handleMessage = useCallback(
    async (event: MessageEvent) => {
      if (iframeRef.current && event.source !== iframeRef.current.contentWindow) return;
      const msg = event.data;
      if (!msg || typeof msg !== 'object') return;

      // ── JSON-RPC 2.0 protocol (MCP Apps spec) ──────────────────────────
      if (msg.jsonrpc === '2.0') {
        const method: string | undefined = msg.method;
        const id: unknown = msg.id;

        // Requests (have id + method)
        if (id != null && method) {
          switch (method) {
            case 'ui/initialize': {
              sendJsonRpcResponse(id, {
                protocolVersion: '2026-01-26',
                hostInfo: { name: 'finelle', version: '1.0.0' },
                hostCapabilities: {
                  openLinks: {},
                  serverTools: onToolCall ? {} : undefined,
                  serverResources: {},
                  logging: {},
                },
                hostContext: buildHostContext(),
              });
              break;
            }
            case 'ui/open-link': {
              const url = msg.params?.url;
              if (isValidOpenLinkUrl(url)) {
                window.open(url, '_blank', 'noopener,noreferrer');
                sendJsonRpcResponse(id, {});
              } else {
                sendJsonRpc({ jsonrpc: '2.0', id, error: { code: -32000, message: 'Invalid URL' } });
              }
              break;
            }
            case 'ui/message': {
              const role = msg.params?.role;
              const text = msg.params?.content?.text;
              if (typeof text !== 'string' || !onMessage || !acceptViewMessage(text.trim())) {
                sendJsonRpc({ jsonrpc: '2.0', id, error: { code: -32000, message: 'Message not accepted' } });
                break;
              }
              onMessage({ role: typeof role === 'string' ? role : 'user', content: text.trim() });
              sendJsonRpcResponse(id, {});
              break;
            }
            case 'tools/call': {
              if (onToolCall && typeof msg.params?.name === 'string') {
                try {
                  const result = await onToolCall(msg.params.name, msg.params.arguments ?? {});
                  sendJsonRpcResponse(id, result);
                } catch (err) {
                  sendJsonRpc({
                    jsonrpc: '2.0', id,
                    error: { code: -32000, message: err instanceof Error ? err.message : 'Tool call failed' },
                  });
                }
              } else {
                sendJsonRpc({
                  jsonrpc: '2.0', id,
                  error: { code: -32601, message: 'Tool calls not supported' },
                });
              }
              break;
            }
            case 'resources/read': {
              const uri = msg.params?.uri;
              if (typeof uri === 'string') {
                try {
                  const baseUrl = import.meta.env.DEV ? '' : env.BACKEND_URL;
                  const res = await fetch(`${baseUrl}/api/mcp/resources/read`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
                    credentials: 'include',
                    body: JSON.stringify({ uri }),
                  });
                  const data = await res.json();
                  sendJsonRpcResponse(id, { contents: data.contents ?? [data] });
                } catch (err) {
                  sendJsonRpc({
                    jsonrpc: '2.0', id,
                    error: { code: -32000, message: err instanceof Error ? err.message : 'Resource read failed' },
                  });
                }
              }
              break;
            }
            case 'ui/request-display-mode': {
              // Only inline supported for now
              sendJsonRpcResponse(id, { mode: 'inline' });
              break;
            }
            case 'ping': {
              sendJsonRpcResponse(id, {});
              break;
            }
            default: {
              sendJsonRpc({
                jsonrpc: '2.0', id,
                error: { code: -32601, message: `Method not found: ${method}` },
              });
            }
          }
          return;
        }

        // Notifications (have method but no id)
        if (method && id == null) {
          switch (method) {
            case 'ui/notifications/sandbox-proxy-ready': {
              // Proxy is up: hand it the View HTML plus the CSP the resource
              // declared. No declared CSP → proxy keeps its own header policy.
              proxyReadyRef.current = true;
              sendJsonRpcNotification('ui/notifications/sandbox-resource-ready', {
                html: withWidgetThemeHint(viewHtmlRef.current ?? '', buildHostContext().theme),
                csp: resourceMeta?.csp ?? declaredCspRef.current ?? null,
                permissions: resourceMeta?.permissions ?? {},
                sandbox: VIEW_SANDBOX,
                imageProxyOrigin: resourceUri.startsWith('ui://harisai-antvis-mcp/')
                  ? new URL(env.BACKEND_URL || window.location.href, window.location.href).origin
                  : undefined,
              });
              break;
            }
            case 'ui/notifications/initialized': {
              viewInitializedRef.current = true;
              sendJsonRpcNotification('ui/notifications/host-context-changed', buildHostContext());
              // Send pending tool data
              if (toolInput != null) {
                sendJsonRpcNotification('ui/notifications/tool-input', { arguments: toolInput });
              }
              if (toolResult != null) {
                sendJsonRpcNotification('ui/notifications/tool-result', toolResult);
              }
              break;
            }
            case 'ui/notifications/size-changed': {
              const h = msg.params?.height;
              if (typeof h === 'number' && h > 0) setIframeHeight(h);
              // Ignore width — always use 100% to fill container
              break;
            }
            case 'notifications/message': {
              // View logging — output to console
              console.log('[MCP View]', msg.params?.data ?? msg.params);
              break;
            }
            case 'ui/message': {
              // User selection from interactive UI (e.g., ask_user_choice), or a
              // widget follow-up, which is only placed in the composer.
              const text = msg.params?.content?.text;
              if (typeof text === 'string' && acceptViewMessage(text.trim())) {
                const type = resourceUri.startsWith(WIDGET_URI_PREFIX) ? 'prompt' : 'choice';
                onUserSelection?.({ type, value: text.trim() });
                onMessage?.({ role: msg.params?.role || 'user', content: text.trim() });
              }
              break;
            }
          }
          return;
        }

        // JSON-RPC responses (have id but no method) — ignore, we don't send requests to the View
        return;
      }

      // ── Legacy protocol (backward compat) ──────────────────────────────
      if (typeof msg.type !== 'string') return;
      switch (msg.type) {
        case 'finelle-user-choice':
          if (acceptViewMessage(msg.selected)) onUserSelection?.({ type: 'choice', value: msg.selected });
          break;
        case 'finelle-user-multiselect':
          if (acceptViewMessage(msg.selected)) onUserSelection?.({ type: 'multiselect', value: msg.selected });
          break;
        case 'finelle-chart-ready':
          if (typeof msg.height === 'number' && msg.height > 0) {
            setIframeHeight(msg.height);
          }
          break;
      }
    },
    [onUserSelection, onMessage, onToolCall, acceptViewMessage, buildHostContext, sendJsonRpc, sendJsonRpcResponse, sendJsonRpcNotification, toolInput, toolResult, resourceMeta, resourceUri],
  );

  useEffect(() => {
    window.addEventListener('message', handleMessage);
    return () => window.removeEventListener('message', handleMessage);
  }, [handleMessage]);

  // Determine border style based on prefersBorder
  const showBorder = resourceMeta?.prefersBorder !== false;

  if (status === 'error') return <>{fallbackContent}</>;

  return (
    <div className={`mcp-app-frame-container${showBorder ? '' : ' no-border'}`}>
      {status === 'loading' && (
        <>
          {fallbackContent}
          <div className="mcp-app-frame-skeleton" aria-label="Loading interactive view">
            <div className="mcp-app-frame-skeleton-bar" />
            <div className="mcp-app-frame-skeleton-bar short" />
          </div>
        </>
      )}
      <iframe
        ref={iframeRef}
        data-mcp-app
        sandbox="allow-scripts"
        title={resourceMeta?.title || 'MCP interactive view'}
        className="mcp-app-frame-iframe"
        style={{
          height: iframeHeight,
          width: '100%',
          minHeight: 200,
          display: status === 'ready' ? 'block' : 'none',
        }}
      />
    </div>
  );
};

export default McpAppFrame;
