// src/pages/McpServersPanel.tsx
//
// MCP Servers catalog — manage the Model Context Protocol servers the agent
// can reach. Built-in servers (shipped with the deployment) are always listed
// and can be toggled on/off but not removed. Custom servers are added at
// runtime by URL, with an optional bearer token, and support full CRUD.

import { useCallback, useEffect, useRef, useState } from 'react';
import {
  Button,
  Checkbox,
  Dialog,
  DialogActions,
  DialogBody,
  DialogContent,
  DialogSurface,
  DialogTitle,
  DialogTrigger,
  Dropdown,
  Field,
  Input,
  MessageBar,
  MessageBarBody,
  Option,
  Spinner,
  Switch,
  Tab,
  TabList,
  Tooltip,
} from '@fluentui/react-components';
import {
  Add24Regular,
  ArrowClockwise24Regular,
  Delete24Regular,
  Edit24Regular,
  PlugConnected24Regular,
  PlugDisconnected24Regular,
  Settings24Regular,
  Cloud24Regular,
  BookOpen24Regular,
  Info16Regular,
} from '@fluentui/react-icons';
import {
  mcpServersApi,
  REVIEWED_ARM_TOOLS,
  type McpServer,
  type McpServerCreate,
  type McpTestResult,
  type FoundryConnectionsResponse,
  type McpAdminCapabilities,
  type McpConnector,
} from '../api/platformApi';
import McpConnectionManager, { UnifiedMcpSetup } from './McpConnectionManager';
import './Panels.css';
import type { ApiErrorLike } from '../utils/apiError';

const DEFAULT_TRANSPORTS = ['streamable-http', 'sse', 'http'];
const DEFAULT_AUTH_MODES = ['none', 'bearer', 'entra_client_credentials'];
const DEFAULT_APPROVAL_MODES = ['never', 'always'];
const ARM_URL = 'https://mcp.management.azure.com/';
const ARM_TOOLS = ['cost_query', 'get_budgets', 'get_cost_forecast', 'get_cost_details'];
const ARM_READ_CAP = [...ARM_TOOLS, ...REVIEWED_ARM_TOOLS];
const NATIVE_STATUS_LABELS: Record<string, string> = {
  configuration_validated: 'Configuration valid; discovery unverified',
  approval_required: 'Discovery requires approval; not connected',
  authorization_required: 'Foundry authorization required; contact your administrator',
  target_mismatch: 'Connection target does not match the approved endpoint',
  tool_mismatch: 'Discovered tools do not match the allowed tools',
  timeout: 'Foundry discovery timed out',
  failed: 'Foundry discovery failed',
};

function TestFeedback({ result }: { result: McpTestResult }) {
  const native = result.execution_mode === 'foundry' || result.test_kind === 'foundry_discovery';
  const discovered = native && result.status === 'discovered' && result.connected === true && result.ok;
  const success = native ? discovered : result.ok;
  return (
    <MessageBar intent={success ? 'success' : native && ['configuration_validated', 'approval_required', 'authorization_required'].includes(result.status || '') ? 'warning' : 'error'}>
      <MessageBarBody>
        {success
          ? `${native ? 'Discovered through Foundry' : 'Connection verified'}: ${result.tool_count ?? 0} tools found`
          : <>{native ? NATIVE_STATUS_LABELS[result.status || 'failed'] : 'Connection failed'}{result.error ? `: ${result.error}` : ''}</>}
      </MessageBarBody>
    </MessageBar>
  );
}
// Friendly labels for the two meaningful approval modes. ("auto" was removed —
// the agent framework has no "auto" approval concept; it behaved like "never".)
const APPROVAL_LABELS: Record<string, string> = {
  never: 'Auto-run (no approval)',
  always: 'Require approval before running',
};
const AUTH_LABELS: Record<string, string> = {
  none: 'No authentication',
  bearer: 'Bearer token',
  entra_client_credentials: 'Entra ID (client credentials)',
};
const AUTH_HINTS: Record<string, string> = {
  none: 'The server accepts unauthenticated requests.',
  bearer:
    'For third-party servers that issue a static token or PAT. Azure-hosted servers should use Entra ID instead — you never paste a token there.',
  entra_client_credentials:
    'Haris mints the token itself from its managed identity on every call. Enter the resource URI below, not a token.',
};

interface FormState {
  execution_mode: 'local' | 'foundry';
  project_connection_id: string;
  allowed_tools: string;
  headers: Record<string, string>;
  name: string;
  url: string;
  transport: string;
  auth_mode: string;
  bearer_token: string;
  entra_audience: string;
  entra_scope: string;
  timeout_seconds: string;
  approval_mode: string;
  enabled: boolean;
}

const EMPTY_FORM: FormState = {
  execution_mode: 'local',
  project_connection_id: '',
  allowed_tools: '',
  headers: {},
  name: '',
  url: '',
  transport: 'streamable-http',
  auth_mode: 'none',
  bearer_token: '',
  entra_audience: '',
  entra_scope: '',
  timeout_seconds: '',
  approval_mode: 'never',
  enabled: true,
};

function ServerRow({
  server,
  busy,
  onToggle,
  onConnect,
  onDisconnect,
  onEdit,
  onDelete,
}: {
  server: McpServer;
  busy: boolean;
  onToggle: (s: McpServer, enabled: boolean) => void;
  onConnect?: (s: McpServer) => void;
  onDisconnect?: (s: McpServer) => void;
  onEdit?: (s: McpServer) => void;
  onDelete?: (s: McpServer) => void;
}) {
  const native = server.execution_mode === 'foundry';
  const facts = [
    server.transport,
    ...(server.builtin ? [] : native
      ? ['Foundry (native)', 'Project managed identity', `${server.allowed_tools?.length ?? 0} selected tools`]
      : [AUTH_LABELS[server.auth_mode] ?? server.auth_mode, 'Local']),
    ...(!server.builtin && server.auth_principal ? [server.auth_principal] : []),
  ];
  return (
    <div className={`mcp-server${server.enabled ? '' : ' mcp-server--off'}`} id={`mcp-server-${server.key}`} tabIndex={-1} aria-label={server.name}>
      <div className="mcp-server__icon" aria-hidden="true">
        {server.enabled ? <PlugConnected24Regular /> : <PlugDisconnected24Regular />}
      </div>
      <div className="mcp-server__main">
        <div className="mcp-server__title">
          <span className="mcp-server__name">{server.name}</span>
          {server.builtin && <span className="status-pill status-pill--untested">Built-in</span>}
          {(server.builtin || native) && (
            <span className={`status-pill ${server.enabled ? 'status-pill--active' : 'status-pill--untested'}`}>
              {server.enabled ? server.builtin ? 'Enabled' : 'Added to Haris' : 'Disabled'}
            </span>
          )}
          {server.has_token && <span className="status-pill status-pill--active">Auth</span>}
          {!server.builtin && !native && server.auth_mode !== 'none' && (
            <span className={`status-pill ${server.auth_connected ? 'status-pill--active' : 'status-pill--untested'}`}>
              {server.auth_connected ? 'Connected' : 'Not connected'}
            </span>
          )}
        </div>
        <div className="mcp-server__url" title={server.url}>{server.url}</div>
        {server.description && <p className="mcp-server__description">{server.description}</p>}
        <ul className="mcp-facts" aria-label={`${server.name} details`}>
          {facts.map(fact => <li key={fact}>{fact}</li>)}
        </ul>
      </div>
      <div className="mcp-server__actions">
          <Tooltip content={server.enabled ? 'Disable' : 'Enable'} relationship="label">
            <Switch
              checked={server.enabled}
              onChange={(_, d) => onToggle(server, d.checked)}
              disabled={busy}
            />
          </Tooltip>
          {!server.builtin && onEdit && (
            <Tooltip content="Edit" relationship="label">
              <Button appearance="subtle" icon={<Edit24Regular />} onClick={() => onEdit(server)} disabled={busy} />
            </Tooltip>
          )}
          {!server.builtin && server.execution_mode !== 'foundry' && server.auth_mode !== 'none' && onConnect && (
            <Button appearance="subtle" onClick={() => onConnect(server)} disabled={busy}>
              {server.auth_connected ? 'Re-authenticate' : 'Connect'}
            </Button>
          )}
          {!server.builtin && server.execution_mode !== 'foundry' && server.auth_mode !== 'none' && server.auth_connected && onDisconnect && (
            <Button appearance="subtle" onClick={() => onDisconnect(server)} disabled={busy}>
              Log out
            </Button>
          )}
          {!server.builtin && onDelete && (
            <Tooltip content="Delete" relationship="label">
              <Button appearance="subtle" icon={<Delete24Regular />} onClick={() => onDelete(server)} disabled={busy} />
            </Tooltip>
          )}
      </div>
    </div>
  );
}

export default function McpServersPanel() {
  const [builtin, setBuiltin] = useState<McpServer[]>([]);
  const [custom, setCustom] = useState<McpServer[]>([]);
  const [transports, setTransports] = useState<string[]>(DEFAULT_TRANSPORTS);
  const [authModes, setAuthModes] = useState<string[]>(DEFAULT_AUTH_MODES);
  const [approvalModes, setApprovalModes] = useState<string[]>(DEFAULT_APPROVAL_MODES);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const [dialogOpen, setDialogOpen] = useState(false);
  const [editingKey, setEditingKey] = useState<string | null>(null);
  const [form, setForm] = useState<FormState>(EMPTY_FORM);
  const [testResult, setTestResult] = useState<McpTestResult | null>(null);
  const [testing, setTesting] = useState(false);
  const testGeneration = useRef(0);
  const [connections, setConnections] = useState<FoundryConnectionsResponse | null>(null);
  const [connectionsLoading, setConnectionsLoading] = useState(false);
  const [connectionsError, setConnectionsError] = useState<string | null>(null);
  const [capabilities, setCapabilities] = useState<McpAdminCapabilities | null>(null);
  const [managerOpen, setManagerOpen] = useState(false);
  const [policyRevision, setPolicyRevision] = useState(0);
  const managerButton = useRef<HTMLButtonElement>(null);
  const [tab, setTab] = useState('connections');
  const [connectors, setConnectors] = useState<McpConnector[]>([]);
  const [catalogLoading, setCatalogLoading] = useState(true);
  const [catalogError, setCatalogError] = useState(false);
  const [catalogRevision, setCatalogRevision] = useState(0);
  const [setupConnector, setSetupConnector] = useState<McpConnector | null>(null);
  const [focusKey, setFocusKey] = useState<string | null>(null);
  const [learnError, setLearnError] = useState<string | null>(null);
  const catalogTrigger = useRef<HTMLButtonElement | null>(null);
  const learnGeneration = useRef(0);

  useEffect(() => {
    let active = true;
    setCatalogLoading(true);
    setCatalogError(false);
    void mcpServersApi.connectors().then(data => { if (active) setConnectors(data.connectors); })
      .catch(() => { if (active) { setConnectors([]); setCatalogError(true); } })
      .finally(() => { if (active) setCatalogLoading(false); });
    return () => { active = false; };
  }, [catalogRevision]);

  useEffect(() => {
    if (loading || !focusKey || tab !== 'connections' || setupConnector) return;
    const frame = requestAnimationFrame(() => document.getElementById(`mcp-server-${focusKey}`)?.focus());
    return () => cancelAnimationFrame(frame);
  }, [focusKey, loading, tab, setupConnector, custom, builtin]);

  useEffect(() => () => { learnGeneration.current += 1; }, []);

  const closeSetup = () => {
    learnGeneration.current += 1;
    if (setupConnector?.connection_kind === 'builtin') setBusy(false);
    setSetupConnector(null);
    setLearnError(null);
    catalogTrigger.current?.focus();
  };

  useEffect(() => {
    if (!managerOpen) managerButton.current?.focus();
  }, [managerOpen]);

  useEffect(() => {
    let active = true;
    void mcpServersApi.adminCapabilities().then(data => { if (active) setCapabilities(data); })
      .catch(() => { if (active) setCapabilities(null); });
    return () => { active = false; };
  }, []);

  useEffect(() => () => { testGeneration.current += 1; }, []);

  useEffect(() => {
    if (!dialogOpen || form.execution_mode !== 'foundry') return;
    let active = true;
    setConnections(null);
    setConnectionsError(null);
    setConnectionsLoading(true);
    void mcpServersApi.foundryConnections().then(data => {
      if (active) setConnections(data);
    }).catch((err: ApiErrorLike) => {
      if (active) setConnectionsError(err?.response?.data?.detail || err?.message || 'Unable to load approved connections. Contact your administrator.');
    }).finally(() => {
      if (active) setConnectionsLoading(false);
    });
    return () => { active = false; };
  }, [dialogOpen, form.execution_mode, policyRevision]);

  const native = form.execution_mode === 'foundry';
  const selectedConnection = connections?.connections.find(connection => connection.project_connection_id === form.project_connection_id);
  const allowedTools = form.allowed_tools.split(',').map(tool => tool.trim()).filter(Boolean);
  const nativeProblem = !native ? null
    : connectionsLoading ? 'Loading approved Foundry connections...'
    : connectionsError ? connectionsError
    : !connections?.execution_enabled ? 'Native Foundry execution is disabled. Ask your administrator to enable it and configure approved connections.'
    : !connections.connections.length ? 'No approved connections. Ask your administrator to publish a connection through Manage connections.'
    : !selectedConnection ? 'Select an administrator-approved project connection.'
    : selectedConnection.url !== form.url ? 'Select an approved connection matching this endpoint.'
    : !allowedTools.length || allowedTools.length > 50 || new Set(allowedTools).size !== allowedTools.length || allowedTools.some(tool => tool.length > 128 || tool.includes('*'))
      ? 'Enter 1 to 50 unique exact tool names, without wildcards.'
    : allowedTools.some(tool => (selectedConnection.allowed_tools != null && !selectedConnection.allowed_tools.includes(tool)) || (form.url === ARM_URL && !ARM_READ_CAP.includes(tool)))
      ? 'Allowed tools must stay within the approved connection cap and ARM read-only policy.'
    : null;

  const requestSettings = () => ({
    execution_mode: form.execution_mode,
    project_connection_id: native ? form.project_connection_id : null,
    allowed_tools: native ? allowedTools : [],
    headers: native ? form.headers : {},
    url: form.url.trim(),
    transport: native ? 'streamable-http' : form.transport,
    auth_mode: native ? 'none' : form.auth_mode,
    bearer_token: native ? '' : form.bearer_token.trim() || undefined,
    entra_audience: native ? '' : form.entra_audience.trim() || null,
    entra_scope: native ? '' : form.entra_scope.trim() || null,
    approval_mode: native ? 'always' : form.approval_mode,
    timeout_seconds: form.timeout_seconds.trim() ? Number.parseInt(form.timeout_seconds, 10) : null,
  });

  const invalidateTest = () => {
    testGeneration.current += 1;
    setTestResult(null);
    setTesting(false);
  };

  const changeForm = (changes: Partial<FormState>) => {
    invalidateTest();
    setForm(current => ({ ...current, ...changes }));
  };

  const closeDialog = () => {
    invalidateTest();
    setDialogOpen(false);
    setForm(EMPTY_FORM);
  };

  const reload = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const data = await mcpServersApi.list();
      setBuiltin(data.builtin);
      setCustom(data.custom);
      if (data.transports?.length) setTransports(data.transports);
      if (data.auth_modes?.length) setAuthModes(data.auth_modes);
      if (data.approval_modes?.length) setApprovalModes(data.approval_modes);
      return true;
    } catch (err) {
      const e = err as ApiErrorLike;
      setError(e?.response?.data?.detail || e?.message || 'Failed to load MCP servers');
      return false;
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void reload();
  }, [reload]);

  const handleToggle = async (server: McpServer, enabled: boolean) => {
    setBusy(true);
    setError(null);
    try {
      await mcpServersApi.toggle(server.key, enabled);
      await reload();
    } catch (err) {
      const e = err as ApiErrorLike;
      setError(e?.response?.data?.detail || e?.message || 'Toggle failed');
    } finally {
      setBusy(false);
    }
  };

  const handleDelete = async (server: McpServer) => {
    if (!window.confirm(`Remove "${server.name}"? This cannot be undone.`)) return;
    setBusy(true);
    setError(null);
    try {
      await mcpServersApi.remove(server.key);
      await reload();
    } catch (err) {
      const e = err as ApiErrorLike;
      setError(e?.response?.data?.detail || e?.message || 'Delete failed');
    } finally {
      setBusy(false);
    }
  };

  const handleConnect = async (server: McpServer) => {
    setBusy(true);
    setError(null);
    try {
      await mcpServersApi.connect(server.key);
      await reload();
    } catch (err) {
      const e = err as ApiErrorLike;
      setError(e?.response?.data?.detail || e?.message || 'Connection failed');
    } finally {
      setBusy(false);
    }
  };

  const handleDisconnect = async (server: McpServer) => {
    setBusy(true);
    setError(null);
    try {
      await mcpServersApi.disconnect(server.key);
      await reload();
    } catch (err) {
      const e = err as ApiErrorLike;
      setError(e?.response?.data?.detail || e?.message || 'Disconnect failed');
    } finally {
      setBusy(false);
    }
  };

  const openAdd = () => {
    invalidateTest();
    setEditingKey(null);
    setForm(EMPTY_FORM);
    setTestResult(null);
    setDialogOpen(true);
  };

  const openEdit = (server: McpServer) => {
    invalidateTest();
    setEditingKey(server.key);
    setForm({
      execution_mode: server.execution_mode || 'local',
      project_connection_id: server.project_connection_id || '',
      allowed_tools: (server.allowed_tools || []).join(', '),
      headers: server.headers || {},
      name: server.name,
      url: server.url,
      transport: server.transport,
      auth_mode: server.auth_mode || 'none',
      bearer_token: '', // never round-tripped; blank = leave unchanged
      entra_audience: server.entra_audience || '',
      entra_scope: server.entra_scope || '',
      timeout_seconds: server.timeout_seconds != null ? String(server.timeout_seconds) : '',
      // Coerce any legacy 'auto' (or unknown) value to 'never' so re-saving
      // doesn't resend a mode the UI no longer offers.
      approval_mode: ['never', 'always'].includes(server.approval_mode) ? server.approval_mode : 'never',
      enabled: server.enabled,
    });
    setTestResult(null);
    setDialogOpen(true);
  };

  const handleTest = async () => {
    if (!form.url.trim() || nativeProblem) return;
    const generation = ++testGeneration.current;
    setTesting(true);
    setTestResult(null);
    try {
      const result = await mcpServersApi.test({
        ...requestSettings(),
      });
      if (testGeneration.current === generation) setTestResult(result);
    } catch (err) {
      const e = err as ApiErrorLike;
      if (testGeneration.current === generation) setTestResult({ ok: false, execution_mode: form.execution_mode, status: 'failed', error: e?.response?.data?.detail || e?.message || 'Test failed' });
    } finally {
      if (testGeneration.current === generation) setTesting(false);
    }
  };

  const handleSave = async () => {
    if (nativeProblem) return;
    if (!form.name.trim() || !form.url.trim()) {
      setError('Name and URL are required');
      return;
    }
    setBusy(true);
    setError(null);
    try {
      if (editingKey) {
        await mcpServersApi.update(editingKey, {
          ...requestSettings(),
          name: form.name.trim(),
          enabled: form.enabled,
        });
      } else {
        const body: McpServerCreate = {
          ...requestSettings(),
          name: form.name.trim(),
          enabled: form.enabled,
        };
        await mcpServersApi.add(body);
      }
      closeDialog();
      await reload();
    } catch (err) {
      const e = err as ApiErrorLike;
      setError(e?.response?.data?.detail || e?.message || 'Save failed');
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="panel-page mcp-page">
      <div className="panel-header">
        <h1>MCP Servers</h1>
        <p>Choose which tool servers Haris can call. Built-in servers ship with Haris; add your own or connect a catalog connector.</p>
        {!loading && <div className="mcp-summary">
          <span><strong>{[...builtin, ...custom].filter(server => server.enabled).length}</strong> enabled</span>
          <span><strong>{builtin.length + custom.length}</strong> configured</span>
        </div>}
      </div>

      <TabList selectedValue={tab} onTabSelect={(_, data) => setTab(String(data.value))} aria-label="MCP connections">
        <Tab value="connections" id="mcp-your-tab" aria-label="Your connections">Your connections</Tab>
        <Tab value="available" id="mcp-available-tab" aria-label="Available connectors">Available connectors</Tab>
      </TabList>

      <div className="panel-toolbar">
        {capabilities?.can_manage && <Button ref={managerButton} icon={<Settings24Regular />} onClick={() => setManagerOpen(true)}>Manage connections</Button>}
        <Button appearance="primary" icon={<Add24Regular />} onClick={openAdd} disabled={busy}>
          Add MCP server
        </Button>
        <Button
          appearance="subtle"
          icon={<ArrowClockwise24Regular />}
          onClick={reload}
          disabled={loading || busy}
        >
          Refresh
        </Button>
      </div>

      {error && <div className="panel-error">{error}</div>}
      <div role="status" className="mcp-notice">
        <Info16Regular aria-hidden="true" />
        {capabilities?.can_manage
          ? 'Connector setup available. Azure checks your delegated permissions for each change; access is not guaranteed.'
          : 'Connector setup unavailable: delegated Entra authorization and consent required. You can still add servers by URL.'}
      </div>
      {managerOpen && capabilities?.can_manage && <McpConnectionManager
        creationEnabled={capabilities.creation_enabled}
        onClose={() => setManagerOpen(false)}
        onPolicyChanged={async () => {
          invalidateTest();
          setConnections(null);
          setForm(current => ({ ...current, project_connection_id: '' }));
          setPolicyRevision(current => current + 1);
          const choices = await mcpServersApi.foundryConnections();
          setConnections(choices);
          await reload();
        }}
      />}

      {setupConnector?.connection_kind === 'project_connection' && <UnifiedMcpSetup key={setupConnector.id} connector={setupConnector}
        registeredServers={custom}
        onClose={closeSetup}
        onComplete={async () => {
          const [choices, rowsLoaded] = await Promise.all([mcpServersApi.foundryConnections(), reload()]);
          setConnections(choices);
          setPolicyRevision(current => current + 1);
          setCatalogRevision(current => current + 1);
          if (!rowsLoaded) throw new Error('Rows could not be refreshed');
        }}
        onView={key => { closeSetup(); setFocusKey(key); setTab('connections'); }}
      />}
      {setupConnector?.connection_kind === 'builtin' && <Dialog open onOpenChange={(_, data) => { if (!data.open) closeSetup(); }}>
        <DialogSurface className="mcp-setup"><DialogBody>
          <DialogTitle>{setupConnector.name}</DialogTitle>
          <DialogContent className="mcp-setup__content">
            <div>Public built-in · No authentication · Local</div>
            <div>{setupConnector.description_short}</div>
            <div>Enables the existing built-in in your Haris list. No Foundry connection or project policy will be created.</div>
            {learnError && <MessageBar intent="error"><MessageBarBody>{learnError}</MessageBarBody></MessageBar>}
          </DialogContent>
          <DialogActions><Button onClick={closeSetup}>Close setup</Button><Button appearance="primary" disabled={busy || !setupConnector.builtin_key || !builtin.some(item => item.key === setupConnector.builtin_key && !item.enabled)} onClick={async () => {
            const key = setupConnector.builtin_key;
            if (!key || !builtin.some(item => item.key === key && !item.enabled)) return;
            const current = ++learnGeneration.current;
            setBusy(true);
            try {
              await mcpServersApi.toggle(key, true);
              if (current !== learnGeneration.current) return;
              const rowsLoaded = await reload();
              if (current !== learnGeneration.current) return;
              if (!rowsLoaded) { setLearnError('Enabled, but rows could not be refreshed. Close setup and refresh your connections.'); return; }
              setCatalogRevision(value => value + 1);
              closeSetup(); setTab('connections'); setFocusKey(key);
            } catch { if (current === learnGeneration.current) setLearnError('Unable to enable the built-in. Review its availability and retry.'); }
            finally { if (current === learnGeneration.current) setBusy(false); }
          }}>Enable Microsoft Learn</Button></DialogActions>
        </DialogBody></DialogSurface>
      </Dialog>}

      {tab === 'available' ? <section role="tabpanel" aria-labelledby="mcp-available-tab" className="mcp-catalog">
        {catalogLoading && <Spinner size="small" label="Loading connectors" />}
        {catalogError && <MessageBar intent="error"><MessageBarBody>Unable to load connector presets. Check your session and connectivity, then retry. No fallback catalog is available.
          <Button onClick={() => setCatalogRevision(value => value + 1)}>Retry connectors</Button>
        </MessageBarBody></MessageBar>}
        {!catalogLoading && !catalogError && connectors.map(connector => {
          const toolboxSource = connector.id === 'learn' && connector.connection_kind === 'builtin'
            ? builtin.find(item => item.key === 'toolbox-source:microsoft_learn') : undefined;
          const builtIn = toolboxSource ?? builtin.find(item => item.key === connector.builtin_key);
          const toolboxDisabled = toolboxSource && builtin.some(item => item.url === toolboxSource.url
            && !item.key.startsWith('toolbox-source:') && !item.enabled);
          const enabled = connector.connection_kind === 'builtin' && Boolean(builtIn?.enabled) && !toolboxDisabled;
          const unavailable = connector.connection_kind === 'builtin' && !builtIn;
          const nativeRows = connector.connection_kind === 'project_connection' ? custom.filter(server => server.execution_mode === 'foundry' && server.url === connector.endpoint) : [];
          const configured = nativeRows.length > 0 || enabled || Boolean(toolboxSource);
          const viewLabel = toolboxSource ? 'View source' : nativeRows.length > 1 ? 'Your connections' : 'View connection';
          const active = nativeRows.some(server => server.enabled) || enabled;
          return <article className="mcp-connector" key={connector.id}>
            <div className="mcp-connector__heading">
              <span className={`mcp-connector__icon mcp-connector__icon--${connector.id === 'arm' ? 'azure' : 'learn'}`} aria-hidden="true">{connector.id === 'arm' ? <Cloud24Regular /> : <BookOpen24Regular />}</span>
              <div><h2>{connector.name}</h2><div className="mcp-connector__kind">{toolboxSource ? 'Managed by Toolbox' : connector.connection_kind === 'builtin' ? 'Public built-in · Local' : 'Foundry · Project managed identity'}</div></div>
            </div>
            <p>{connector.description_short}</p>
            <div className="mcp-connector__footer">
            <span className={`status-pill ${active ? 'status-pill--active' : 'status-pill--untested'}`}>{nativeRows.length ? nativeRows.length === 1 ? nativeRows[0].enabled ? 'Added to Haris' : 'Added to Haris - Disabled' : `${nativeRows.length} added to Haris (${nativeRows.filter(server => !server.enabled).length} disabled)` : toolboxSource ? enabled ? 'Enabled via Toolbox' : 'Disabled via Toolbox' : enabled ? 'Enabled' : unavailable ? 'Unavailable' : 'Not added'}</span>
            {!unavailable && <Button appearance={configured ? 'secondary' : 'primary'} icon={configured ? <PlugConnected24Regular /> : undefined} aria-label={configured ? `${viewLabel} ${connector.name}` : `Connect ${connector.name}`} disabled={loading || busy || (!configured && connector.connection_kind === 'project_connection' && (!capabilities?.can_manage || !capabilities.creation_enabled))}
              onClick={event => { catalogTrigger.current = event.currentTarget; if (configured) { setFocusKey(nativeRows.length ? nativeRows.length === 1 ? nativeRows[0].key : null : builtIn?.key ?? null); setTab('connections'); } else { setLearnError(null); setSetupConnector(connector); } }}>
              {configured ? viewLabel : 'Connect'}
            </Button>}
            </div>
          </article>;
        })}
      </section> : loading ? (
        <div className="panel-empty">
          <Spinner size="small" label="Loading MCP servers…" />
        </div>
      ) : (
        <section role="tabpanel" aria-labelledby="mcp-your-tab">
          <div className="mcp-section">
            <div className="mcp-section__header">
              <h2>Default servers <span className="mcp-section__count">{builtin.length}</span></h2>
              <p>Shipped with the deployment. Toggle to enable or disable.</p>
            </div>
            {builtin.length === 0 ? (
              <div className="panel-empty">No built-in servers configured.</div>
            ) : (
              <div className="panel-list">
                {builtin.map((s) => (
                  <ServerRow key={s.key} server={s} busy={busy} onToggle={handleToggle} />
                ))}
              </div>
            )}
          </div>

          <div className="mcp-section">
            <div className="mcp-section__header">
              <h2>Your servers <span className="mcp-section__count">{custom.length}</span></h2>
              <p>Servers you added by URL or through a connector.</p>
            </div>
            {custom.length === 0 ? (
              <div className="panel-empty mcp-empty">
                <PlugDisconnected24Regular aria-hidden="true" />
                <div>No custom servers yet.</div>
                <div style={{ fontSize: 12 }}>Add one to give the agent access to more tools.</div>
                <Button appearance="primary" icon={<Add24Regular />} onClick={openAdd} disabled={busy}>Add MCP server</Button>
              </div>
            ) : (
              <div className="panel-list">
                {custom.map((s) => (
                  <ServerRow
                    key={s.key}
                    server={s}
                    busy={busy}
                    onToggle={handleToggle}
                    onConnect={handleConnect}
                    onDisconnect={handleDisconnect}
                    onEdit={openEdit}
                    onDelete={handleDelete}
                  />
                ))}
              </div>
            )}
          </div>
        </section>
      )}

      <Dialog open={dialogOpen} onOpenChange={(_, data) => { if (!data.open) closeDialog(); }}>
        <DialogSurface>
          <DialogBody>
            <DialogTitle>{editingKey ? 'Edit MCP server' : 'Add MCP server'}</DialogTitle>
            <DialogContent style={{ display: 'grid', gridTemplateColumns: 'minmax(0, 1fr)', gridAutoRows: 'max-content', gap: 12, minHeight: 0, overflowY: 'auto' }}>
              {error && <MessageBar intent="error"><MessageBarBody>{error}</MessageBarBody></MessageBar>}
              <Field label="Execution mode">
                <Dropdown
                  value={native ? 'Foundry (native)' : 'Haris backend (local)'}
                  selectedOptions={[form.execution_mode]}
                  disabled={testing || busy}
                  onOptionSelect={(_, data) => changeForm({
                    execution_mode: data.optionValue === 'foundry' ? 'foundry' : 'local',
                    auth_mode: 'none', bearer_token: '', entra_audience: '', entra_scope: '',
                    project_connection_id: '', allowed_tools: '', headers: {},
                    transport: 'streamable-http', approval_mode: data.optionValue === 'foundry' ? 'always' : 'never',
                  })}
                >
                  <Option value="local">Haris backend (local)</Option>
                  <Option value="foundry">Foundry (native)</Option>
                </Dropdown>
              </Field>
              <Button disabled={testing || busy} onClick={() => changeForm({
                name: 'Azure Resource Manager', url: ARM_URL, transport: 'streamable-http',
                execution_mode: 'foundry', auth_mode: 'none', bearer_token: '', entra_audience: '', entra_scope: '',
                approval_mode: 'always', project_connection_id: '', allowed_tools: ARM_TOOLS.join(', '),
                headers: { 'x-mcp-toolset': 'CostManagement' },
              })}>Azure Resource Manager</Button>
              {native && <>
                <Field label="Approved project connection" required>
                  <Dropdown
                    placeholder="Select approved connection"
                    value={form.project_connection_id}
                    selectedOptions={form.project_connection_id ? [form.project_connection_id] : []}
                    disabled={connectionsLoading || !connections?.execution_enabled || testing || busy}
                    onOptionSelect={(_, data) => {
                      const connection = connections?.connections.find(item => item.project_connection_id === data.optionValue);
                      if (connection) changeForm({
                        project_connection_id: connection.project_connection_id,
                        url: connection.url,
                        allowed_tools: connection.allowed_tools?.length ? connection.allowed_tools.join(', ') : form.allowed_tools,
                        headers: connection.url === ARM_URL ? form.headers : {},
                      });
                    }}
                  >
                    {connections?.connections.filter(connection => form.url !== ARM_URL || connection.url === ARM_URL).map(connection => (
                      <Option key={connection.project_connection_id} value={connection.project_connection_id}>
                        {connection.project_connection_id}
                      </Option>
                    ))}
                  </Dropdown>
                </Field>
                {nativeProblem && <MessageBar intent="warning"><MessageBarBody>{nativeProblem}</MessageBarBody></MessageBar>}
                <Field label="Allowed tools" required hint={`Comma-separated exact names; maximum 50.${selectedConnection?.allowed_tools ? ` Approved: ${selectedConnection.allowed_tools.join(', ')}` : ''}${form.url === ARM_URL ? ` ARM read-only: ${ARM_TOOLS.join(', ')}` : ''}`}>
                  <Input value={form.allowed_tools} onChange={(_, data) => changeForm({ allowed_tools: data.value })} />
                </Field>
                {form.url === ARM_URL && <Checkbox label="CostManagement toolset" checked={form.headers['x-mcp-toolset'] === 'CostManagement'} onChange={(_, data) => changeForm({ headers: data.checked ? { 'x-mcp-toolset': 'CostManagement' } : {} })} />}
              </>}
              <Field label="Name" required>
                <Input
                  value={form.name}
                  placeholder="My MCP server"
                  onChange={(_, d) => changeForm({ name: d.value })}
                />
              </Field>
              <Field
                label="Server URL"
                required
                hint="Remote MCP endpoint, e.g. https://example.com/mcp"
              >
                <Input
                  value={form.url}
                  readOnly={native}
                  placeholder="https://example.com/mcp"
                  onChange={(_, d) => changeForm({ url: d.value })}
                />
              </Field>
              <Field label="Transport">
                <Dropdown
                  value={form.transport}
                  disabled={native}
                  selectedOptions={[form.transport]}
                  onOptionSelect={(_, d) =>
                    changeForm({ transport: d.optionValue || form.transport })
                  }
                >
                  {transports.map((t) => (
                    <Option key={t} value={t}>
                      {t}
                    </Option>
                  ))}
                </Dropdown>
              </Field>
              {!native && <Field label="Authentication" hint={AUTH_HINTS[form.auth_mode]}>
                <Dropdown
                  value={AUTH_LABELS[form.auth_mode] ?? form.auth_mode}
                  selectedOptions={[form.auth_mode]}
                  onOptionSelect={(_, d) =>
                    changeForm({ auth_mode: d.optionValue || form.auth_mode })
                  }
                >
                  {authModes.map((m) => (
                    <Option key={m} value={m}>
                      {AUTH_LABELS[m] ?? m}
                    </Option>
                  ))}
                </Dropdown>
              </Field>}
              {!native && form.auth_mode === 'bearer' && (
                <Field
                  label="Bearer token"
                  hint={
                    editingKey
                      ? 'Leave blank to keep the existing token.'
                      : 'Sent as an Authorization: Bearer header.'
                  }
                >
                  <Input
                    type="password"
                    value={form.bearer_token}
                    placeholder={editingKey ? '••••••••' : ''}
                    onChange={(_, d) => changeForm({ bearer_token: d.value })}
                  />
                </Field>
              )}
              {!native && form.auth_mode === 'entra_client_credentials' && (
                <>
                  <Field
                    label="Entra audience (resource URI)"
                    hint="The API the token is issued for, e.g. api://<app-registration-client-id>. Haris requests <audience>/.default using its managed identity, so no token is stored here."
                  >
                    <Input
                      value={form.entra_audience}
                      placeholder="api://your-app-id-uri"
                      onChange={(_, d) => changeForm({ entra_audience: d.value })}
                    />
                  </Field>
                  <Field
                    label="Entra scope (optional override)"
                    hint="Example: api://your-app-id-uri/.default"
                  >
                    <Input
                      value={form.entra_scope}
                      placeholder="api://your-app-id-uri/.default"
                      onChange={(_, d) => changeForm({ entra_scope: d.value })}
                    />
                  </Field>
                </>
              )}
              <Field label="Timeout (seconds, optional)">
                <Input
                  type="number"
                  value={form.timeout_seconds}
                  placeholder="30"
                  onChange={(_, d) => changeForm({ timeout_seconds: d.value })}
                />
              </Field>
              <Field label="Tool approval">
                <Dropdown
                  value={native ? APPROVAL_LABELS.always : APPROVAL_LABELS[form.approval_mode] ?? form.approval_mode}
                  selectedOptions={[native ? 'always' : form.approval_mode]}
                  disabled={native}
                  onOptionSelect={(_, d) =>
                    changeForm({ approval_mode: d.optionValue || form.approval_mode })
                  }
                >
                  {approvalModes.filter((m) => Boolean(APPROVAL_LABELS[m])).map((m) => (
                    <Option key={m} value={m}>
                      {APPROVAL_LABELS[m]}
                    </Option>
                  ))}
                </Dropdown>
              </Field>
              <Switch
                label="Enabled"
                checked={form.enabled}
                onChange={(_, d) => changeForm({ enabled: d.checked })}
              />

              <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                <Button
                  appearance="secondary"
                  onClick={handleTest}
                  disabled={testing || busy || !form.url.trim() || Boolean(nativeProblem)}
                  icon={testing ? <Spinner size="tiny" /> : <PlugConnected24Regular />}
                >
                  {native ? 'Test Foundry discovery' : 'Test connection'}
                </Button>
                {!native && editingKey && form.auth_mode !== 'none' && (
                  <Button
                    appearance="secondary"
                    onClick={async () => {
                      setBusy(true);
                      setError(null);
                      try {
                        await mcpServersApi.update(editingKey, {
                          auth_mode: form.auth_mode,
                          bearer_token: form.auth_mode === 'bearer' ? (form.bearer_token.trim() ? form.bearer_token.trim() : undefined) : null,
                          entra_audience: form.auth_mode === 'entra_client_credentials' ? (form.entra_audience.trim() || null) : null,
                          entra_scope: form.auth_mode === 'entra_client_credentials' ? (form.entra_scope.trim() || null) : null,
                        });
                        const result = await mcpServersApi.connect(editingKey);
                        setTestResult(result);
                        await reload();
                      } catch (err) {
                        const e = err as ApiErrorLike;
                        setTestResult({ ok: false, error: e?.response?.data?.detail || e?.message || 'Authentication failed' });
                      } finally {
                        setBusy(false);
                      }
                    }}
                    disabled={busy}
                  >
                    Re-authenticate
                  </Button>
                )}
              </div>
              {testResult && <TestFeedback result={testResult} />}
            </DialogContent>
            <DialogActions>
              <DialogTrigger disableButtonEnhancement>
                <Button appearance="subtle" disabled={busy}>
                  Cancel
                </Button>
              </DialogTrigger>
              <Button
                appearance="primary"
                onClick={handleSave}
                disabled={busy || testing || !form.name.trim() || !form.url.trim() || Boolean(nativeProblem)}
              >
                {editingKey ? 'Save changes' : 'Add server'}
              </Button>
            </DialogActions>
          </DialogBody>
        </DialogSurface>
      </Dialog>
    </div>
  );
}
