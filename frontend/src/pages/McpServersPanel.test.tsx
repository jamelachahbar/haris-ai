// @vitest-environment jsdom

import { act, createElement } from 'react';
import { AxiosError } from 'axios';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { createRoot, type Root } from 'react-dom/client';
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import type { McpServer, McpTestResult, McpConnector, McpConnectOperation } from '../api/platformApi';

const api = vi.hoisted(() => ({
  list: vi.fn(), foundryConnections: vi.fn(), add: vi.fn(), update: vi.fn(), test: vi.fn(),
  connect: vi.fn(), disconnect: vi.fn(), remove: vi.fn(), toggle: vi.fn(),
  adminCapabilities: vi.fn(), adminConnections: vi.fn(), setupConnection: vi.fn(), testConnection: vi.fn(), approveConnection: vi.fn(),
  managedIdentities: vi.fn(),
  connectors: vi.fn(), existingConnections: vi.fn(), connectReviewed: vi.fn(),
}));
vi.mock('../api/platformApi', async importOriginal => ({
  ...await importOriginal<typeof import('../api/platformApi')>(), mcpServersApi: api,
}));

const armUrl = 'https://mcp.management.azure.com/';
const armTools = ['cost_query', 'get_budgets', 'get_cost_forecast', 'get_cost_details'];
const nativeSettings = {
  execution_mode: 'foundry', project_connection_id: 'approved-arm', url: armUrl,
  transport: 'streamable-http', auth_mode: 'none', bearer_token: '', entra_audience: '', entra_scope: '',
  approval_mode: 'always', allowed_tools: armTools, headers: { 'x-mcp-toolset': 'CostManagement' },
  timeout_seconds: null,
};
const localServer: McpServer = {
  key: 'local', name: 'Existing local', url: 'https://local.example/mcp', transport: 'sse',
  auth_mode: 'bearer', approval_mode: 'never', enabled: true, builtin: false, has_token: true,
};

describe('MCP server onboarding', () => {
  let root: Root;
  let host: HTMLDivElement;
  let Panel: typeof import('./McpServersPanel').default;
  let Setup: typeof import('./McpConnectionManager').UnifiedMcpSetup;
  let Provider: typeof import('@fluentui/react-components').FluentProvider;
  let theme: typeof import('@fluentui/react-components').webLightTheme;

  beforeAll(async () => {
    vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
    vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => setTimeout(callback, 0));
    vi.stubGlobal('cancelAnimationFrame', clearTimeout);
    window.ResizeObserver = class {
      observe() {}
      unobserve() {}
      disconnect() {}
    };
    window.matchMedia = vi.fn().mockReturnValue({ matches: false, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {} });
    HTMLElement.prototype.scrollIntoView = vi.fn();
    const fluent = await import('@fluentui/react-components');
    Provider = fluent.FluentProvider;
    theme = fluent.webLightTheme;
    Panel = (await import('./McpServersPanel')).default;
    Setup = (await import('./McpConnectionManager')).UnifiedMcpSetup;
  }, 180000);

  beforeEach(() => {
    vi.clearAllMocks();
    api.adminCapabilities.mockResolvedValue({ can_manage: false, creation_enabled: false, reason: 'authorization_required' });
    api.adminConnections.mockResolvedValue({ connections: [] });
    api.connectors.mockResolvedValue({ connectors: [] });
    api.existingConnections.mockResolvedValue({ existing_connections: [], truncated: false });
    api.managedIdentities.mockResolvedValue({ identities: [{ id: 'configured-project-identity', name: 'project',
      identity_type: 'SystemAssigned', principal_id: 'configured-project-identity', tenant_id: 'tenant', resource_id: '/trusted/projects/project' }] });
    api.list.mockResolvedValue({ builtin: [], custom: [], transports: ['streamable-http', 'sse'], approval_modes: ['never', 'always'] });
    api.foundryConnections.mockResolvedValue({ execution_enabled: true, connections: [
      { project_connection_id: 'approved-arm', url: armUrl, allowed_tools: armTools },
      { project_connection_id: 'other', url: 'https://other.example/mcp', allowed_tools: null },
    ] });
    api.test.mockResolvedValue({ ok: true, connected: true, execution_mode: 'foundry', test_kind: 'foundry_discovery', status: 'discovered', tool_count: 4, tools: armTools });
    api.add.mockResolvedValue({});
    api.update.mockResolvedValue({});
  });

  afterEach(async () => {
    if (root) await act(async () => root.unmount());
    host?.remove();
  });
  afterAll(() => { vi.unstubAllGlobals(); });

  async function mount(custom: McpServer[] = []) {
    api.list.mockResolvedValue({ builtin: [], custom, transports: ['streamable-http', 'sse'], approval_modes: ['never', 'always'] });
    host = document.createElement('div');
    document.body.append(host);
    root = createRoot(host);
    await act(async () => root.render(createElement(Provider, { theme }, createElement(Panel))));
  }
  function button(label: string) {
    const scope = document.querySelector('[role="dialog"]') || document;
    const found = [...scope.querySelectorAll<HTMLButtonElement>('button, [role="tab"]')].find(item => item.textContent?.trim() === label || item.getAttribute('aria-label') === label);
    expect(found, label).toBeTruthy();
    return found!;
  }
  async function click(label: string) { await act(async () => button(label).click()); }
  function field(label: string) {
    const element = [...document.querySelectorAll('label')].find(item => item.textContent?.replace('*', '').trim() === label);
    expect(element, label).toBeTruthy();
    return document.getElementById(element!.htmlFor)!;
  }
  async function input(label: string, value: string) {
    const element = field(label) as HTMLInputElement;
    await act(async () => {
      Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value')!.set!.call(element, value);
      element.dispatchEvent(new window.Event('input', { bubbles: true }));
      element.dispatchEvent(new window.Event('change', { bubbles: true }));
    });
  }
  async function select(label: string, value: string) {
    await act(async () => (field(label) as HTMLButtonElement).click());
    const option = [...document.querySelectorAll<HTMLElement>('[role="option"]')].find(item => item.textContent?.trim() === value);
    expect(option, value).toBeTruthy();
    await act(async () => option!.click());
  }
  async function preset() {
    await click('Add MCP server');
    await click('Azure Resource Manager');
    await select('Approved project connection', 'approved-arm');
  }

  function pendingTest() {
    let resolve!: (result: McpTestResult) => void;
    let reject!: (error: Error) => void;
    const promise = new Promise<McpTestResult>((onResolve, onReject) => {
      resolve = onResolve;
      reject = onReject;
    });
    api.test.mockReturnValueOnce(promise);
    return { resolve, reject };
  }

  const discovered: McpTestResult = { ok: true, connected: true, execution_mode: 'foundry', status: 'discovered', tool_count: 4 };

  it('defaults new local servers to approval', async () => {
    await mount();
    await click('Add MCP server');
    expect(field('Tool approval').textContent).toContain('Require approval before running');
    await input('Name', 'New server');
    await input('Server URL', 'https://example.test/mcp');
    await click('Add server');
    expect(api.add).toHaveBeenCalledWith(expect.objectContaining({ approval_mode: 'always' }));
  });

  it('changes legacy auto to approval when editing', async () => {
    await mount([{ ...localServer, approval_mode: 'auto' }]);
    await click('Edit');
    expect(field('Tool approval').textContent).toContain('Require approval before running');
    await click('Save changes');
    expect(api.update).toHaveBeenCalledWith('local', expect.objectContaining({ approval_mode: 'always' }));
  });

  it('renders server entries with card layout', async () => {
    const style = document.createElement('style');
    style.textContent = readFileSync(resolve('src', 'pages', 'Panels.css'), 'utf8');
    document.head.append(style);
    try {
      await mount([localServer]);
      const card = document.getElementById('mcp-server-local');
      expect(card).not.toBeNull();
      const computed = window.getComputedStyle(card!);
      expect(computed.display).toBe('grid');
      expect(computed.gridTemplateColumns).toContain('minmax(');
      expect(computed.borderRadius).not.toBe('');
    } finally {
      style.remove();
    }
  });

  it('labels registered Foundry rows without claiming discovery', async () => {
    await mount([{ ...localServer, ...nativeSettings, has_token: false } as McpServer]);
    expect(document.body.textContent).toContain('Added to Haris');
    expect(document.body.textContent).toContain('4 selected tools');
    expect(document.body.textContent).not.toContain('MCP connected');
  });

  it.each([
    { ok: true, connected: false },
    { ok: false, connected: true },
    { ok: true, connected: undefined },
  ])('requires genuine discovered flags: %j', async flags => {
    api.test.mockResolvedValue({ ...discovered, ...flags });
    await mount();
    await preset();
    await click('Test Foundry discovery');
    expect(document.body.textContent).not.toContain('Discovered through Foundry');
  });

  it.each(['tools', 'headers'])('discards delayed discovery after changing %s', async setting => {
    await mount();
    await preset();
    const stale = pendingTest();
    await click('Test Foundry discovery');
    expect(button('Test Foundry discovery').disabled).toBe(true);
    if (setting === 'tools') {
      await input('Allowed tools', 'cost_query');
    } else {
      const checkbox = document.querySelector<HTMLInputElement>('input[type="checkbox"]')!;
      await act(async () => checkbox.click());
    }
    expect(button('Test Foundry discovery').disabled).toBe(false);
    const current = pendingTest();
    await click('Test Foundry discovery');
    await act(async () => stale.resolve(discovered));
    expect(document.body.textContent).not.toContain('Discovered through Foundry');
    expect(button('Test Foundry discovery').disabled).toBe(true);
    await act(async () => current.resolve(discovered));
    expect(document.body.textContent).toContain('Discovered through Foundry');
    await input('Name', 'Current configuration');
    expect(document.body.textContent).not.toContain('Discovered through Foundry');
    await click('Add server');
    expect(api.add).toHaveBeenCalledWith(expect.objectContaining({
      name: 'Current configuration',
      allowed_tools: setting === 'tools' ? ['cost_query'] : armTools,
      headers: setting === 'headers' ? {} : nativeSettings.headers,
    }));
  });

  it.each(['resolve', 'reject'] as const)('ignores stale %s and finally after closing and reopening', async outcome => {
    await mount();
    await preset();
    const stale = pendingTest();
    await click('Test Foundry discovery');
    await click('Cancel');
    await preset();
    expect(button('Test Foundry discovery').disabled).toBe(false);
    const current = pendingTest();
    await click('Test Foundry discovery');
    await act(async () => {
      if (outcome === 'resolve') stale.resolve(discovered);
      else stale.reject(new Error('Old credentials rejected'));
    });
    expect(document.body.textContent).not.toContain('Discovered through Foundry');
    expect(document.body.textContent).not.toContain('Old credentials rejected');
    expect(button('Test Foundry discovery').disabled).toBe(true);
    await act(async () => current.resolve(discovered));
    expect(document.body.textContent).toContain('Discovered through Foundry');
    expect(button('Test Foundry discovery').disabled).toBe(false);
  });

  it('does not restore canceled local credentials or form state after discovery settles', async () => {
    await mount([localServer]);
    await click('Edit');
    await input('Bearer token', 'canceled-secret');
    const stale = pendingTest();
    await click('Test connection');
    await click('Cancel');
    await preset();
    await act(async () => stale.resolve({ ok: true, tool_count: 2 }));
    expect(document.body.textContent).not.toContain('Connection verified');
    await click('Add server');
    expect(api.add).toHaveBeenCalledWith({ ...nativeSettings, name: 'Azure Resource Manager', enabled: true });
    expect(api.update).not.toHaveBeenCalled();
  });

  it('loads approved connections and uses the exact ARM read-only preset for test and save', async () => {
    await mount();
    await click('Add MCP server');
    expect(field('Execution mode').textContent).toContain('Haris backend (local)');
    expect(api.foundryConnections).not.toHaveBeenCalled();
    await click('Azure Resource Manager');
    expect(api.foundryConnections).toHaveBeenCalledOnce();
    expect(button('Add server').disabled).toBe(true);
    expect(button('Test Foundry discovery').disabled).toBe(true);
    expect((field('Server URL') as HTMLInputElement).readOnly).toBe(true);
    expect((field('Server URL') as HTMLInputElement).value).toBe(armUrl);
    expect(field('Tool approval').getAttribute('disabled')).not.toBeNull();
    expect(document.querySelector('input[type="password"]')).toBeNull();
    await select('Approved project connection', 'approved-arm');
    expect((field('Allowed tools') as HTMLInputElement).value).toBe(armTools.join(', '));
    await click('Test Foundry discovery');
    expect(api.test).toHaveBeenCalledWith(nativeSettings);
    expect(document.body.textContent).toContain('Discovered through Foundry: 4 tools found');
    expect(document.querySelector('.fui-MessageBar')?.getAttribute('data-testid')).toBeNull();
    await click('Add server');
    expect(api.add).toHaveBeenCalledWith({ ...nativeSettings, name: 'Azure Resource Manager', enabled: true });
    expect(api.connect).not.toHaveBeenCalled();
  });

  it('does not call configuration validation a successful discovery', async () => {
    api.test.mockResolvedValue({ ok: true, connected: false, execution_mode: 'foundry', status: 'configuration_validated' });
    await mount();
    await preset();
    await click('Test Foundry discovery');
    expect(document.body.textContent).toContain('Configuration valid; discovery unverified');
    expect(document.body.textContent).not.toContain('tools found');
    expect(document.body.textContent).not.toContain('Discovered through Foundry');
  });

  it.each(['approval_required', 'authorization_required', 'target_mismatch', 'tool_mismatch', 'timeout', 'failed'])(
    'does not show success for %s', async status => {
      api.test.mockResolvedValue({ ok: false, connected: false, execution_mode: 'foundry', status });
      await mount();
      await preset();
      await click('Test Foundry discovery');
      expect(document.body.textContent).not.toContain('Discovered through Foundry');
      expect(document.body.textContent).not.toContain('tools found');
    },
  );

  it('round-trips native edits and never offers backend sign-in', async () => {
    const server = { ...localServer, ...nativeSettings, name: 'Existing native', has_token: false } as McpServer;
    await mount([server]);
    expect(document.body.textContent).not.toContain('Re-authenticate');
    expect(document.body.textContent).not.toContain('Log out');
    await click('Edit');
    expect((field('Allowed tools') as HTMLInputElement).value).toBe(armTools.join(', '));
    expect(field('Approved project connection').textContent).toContain('approved-arm');
    await click('Save changes');
    expect(api.update).toHaveBeenCalledWith('local', { ...nativeSettings, name: 'Existing native', enabled: true });
  });

  it('retains a stored bearer token on unrelated local edits and preserves legacy test results', async () => {
    api.test.mockResolvedValue({ ok: true, tool_count: 2 });
    await mount([localServer]);
    await click('Edit');
    await input('Name', 'Renamed local');
    await click('Test connection');
    expect(api.test).toHaveBeenCalledWith(expect.objectContaining({ execution_mode: 'local', auth_mode: 'bearer', bearer_token: undefined, transport: 'sse' }));
    expect(document.body.textContent).toContain('Connection verified: 2 tools found');
    await click('Save changes');
    expect(api.update).toHaveBeenCalledWith('local', expect.objectContaining({ name: 'Renamed local', bearer_token: undefined, auth_mode: 'bearer', execution_mode: 'local', approval_mode: 'never' }));
  });

  it('clears entered and stored local credentials when switching to native', async () => {
    await mount([localServer]);
    await click('Edit');
    await input('Bearer token', 'do-not-send');
    await select('Execution mode', 'Foundry (native)');
    expect(document.querySelector('input[type="password"]')).toBeNull();
    await select('Approved project connection', 'other');
    await input('Allowed tools', 'read_items');
    expect((field('Server URL') as HTMLInputElement).value).toBe('https://other.example/mcp');
    await click('Test Foundry discovery');
    expect(api.test).toHaveBeenCalledWith(expect.objectContaining({ auth_mode: 'none', bearer_token: '', entra_audience: '', entra_scope: '', approval_mode: 'always' }));
    await click('Save changes');
    expect(api.update).toHaveBeenCalledWith('local', expect.objectContaining({ bearer_token: '', entra_audience: '', entra_scope: '' }));
    expect(api.connect).not.toHaveBeenCalled();
  });

  it.each([
    { execution_enabled: false, connections: [], message: 'execution is disabled' },
    { execution_enabled: true, connections: [], message: 'No approved connections' },
  ])('blocks unavailable policy: $message', async ({ message, ...response }) => {
    api.foundryConnections.mockResolvedValue(response);
    await mount();
    await click('Add MCP server');
    await click('Azure Resource Manager');
    expect(document.body.textContent).toContain(message);
    expect(button('Add server').disabled).toBe(true);
    expect(button('Test Foundry discovery').disabled).toBe(true);
  });

  it('shows policy load errors and blocks tests and saves', async () => {
    api.foundryConnections.mockRejectedValue(new Error('Policy invalid; contact administrator'));
    await mount();
    await click('Add MCP server');
    await click('Azure Resource Manager');
    expect(document.body.textContent).toContain('Policy invalid; contact administrator');
    expect(button('Add server').disabled).toBe(true);
    expect(button('Test Foundry discovery').disabled).toBe(true);
  });

  it.each(['*', 'cost_query, cost_query', 'create_budget', '', Array.from({ length: 51 }, (_, index) => `tool_${index}`).join(',')])('rejects invalid or over-cap tools: %s', async tools => {
    await mount();
    await preset();
    await input('Allowed tools', tools);
    expect(button('Add server').disabled).toBe(true);
    expect(button('Test Foundry discovery').disabled).toBe(true);
  });

  const reviewedTools = ['query_costs', 'forecast_costs', 'list_dimensions'];
  const draft = {
    name: 'costs-a1', project_connection_id: 'costs-a1', status: 'draft',
    url: armUrl, audience: 'api://exact-resource', auth_type: 'ProjectManagedIdentity',
    allowed_tools: reviewedTools, headers: { 'x-mcp-toolset': 'CostManagement' },
    project_principal_id: 'configured-project-identity', actor_tenant_id: 'tenant', actor_object_id: 'admin', updated_at: '2026-12-02',
  };
  function admin(creationEnabled = true) {
    api.adminCapabilities.mockResolvedValue({ can_manage: true, creation_enabled: creationEnabled, reason: creationEnabled ? 'setup_available' : 'project_configuration_required' });
    api.setupConnection.mockResolvedValue(draft);
    api.testConnection.mockResolvedValue({ ok: true, connected: true, status: 'discovered', tools: reviewedTools });
    api.approveConnection.mockResolvedValue({ ...draft, status: 'approved' });
  }
  async function setupForm() {
    await click('Manage connections');
    await input('Connection name', 'costs');
    await input('Resource audience', 'api://exact-resource');
  }
  function checkbox(label: string) {
    const element = [...document.querySelectorAll<HTMLInputElement>('input[type="checkbox"]')].find(item =>
      document.querySelector(`label[for="${item.id}"]`)?.textContent === label);
    expect(element, label).toBeTruthy();
    return element!;
  }

  it.each(['missing consent', 'demo', 'break glass'])('hides setup actions for authorization_required: %s', async () => {
    api.adminCapabilities.mockResolvedValue({ can_manage: false, creation_enabled: false, reason: 'authorization_required' });
    await mount();
    expect(document.body.textContent).not.toContain('Manage connections');
    expect(document.body.textContent).toContain('delegated Entra authorization and consent required');
    await preset();
    expect(api.adminConnections).not.toHaveBeenCalled();
    expect(api.setupConnection).not.toHaveBeenCalled();
    expect(api.testConnection).not.toHaveBeenCalled();
    expect(api.approveConnection).not.toHaveBeenCalled();
  });

  it('fails closed when capabilities cannot be loaded', async () => {
    api.adminCapabilities.mockRejectedValue(new Error('private upstream details'));
    await mount();
    expect(document.body.textContent).toContain('delegated Entra authorization and consent required');
    expect(document.body.textContent).not.toContain('private upstream details');
    expect(api.adminConnections).not.toHaveBeenCalled();
  });

  it.each([false, true])('sends exact explicit setup contract; import=%s', async importExisting => {
    admin();
    await mount();
    expect(api.adminConnections).not.toHaveBeenCalled();
    await setupForm();
    expect(api.setupConnection).not.toHaveBeenCalled();
    expect(api.testConnection).not.toHaveBeenCalled();
    expect(api.approveConnection).not.toHaveBeenCalled();
    expect(document.body.textContent).not.toContain('create_budget');
    expect(document.body.textContent).not.toContain('cost_query');
    expect(document.querySelector('input[type="password"]')).toBeNull();
    expect(field('Authentication method').textContent).toBe('Managed identity');
    expect((field('Managed identity') as HTMLInputElement).value).toBe('project (System assigned)');
    if (importExisting) await select('Setup mode', 'Import existing');
    await click(importExisting ? 'Import connection' : 'Create connection');
    expect(api.setupConnection).toHaveBeenCalledExactlyOnceWith({
      name: 'costs', url: armUrl, audience: 'api://exact-resource', auth_type: 'ProjectManagedIdentity',
      allowed_tools: reviewedTools, headers: { 'x-mcp-toolset': 'CostManagement' },
    }, importExisting);
    expect(document.body.textContent).toContain('configured-project-identity');
    expect(document.body.textContent).toContain('Status: draft');
    expect(api.testConnection).not.toHaveBeenCalled();
    expect(api.approveConnection).not.toHaveBeenCalled();
    expect(button('Publish reviewed tools').disabled).toBe(true);
  });

  it('uses only Learn reviewed names and clears ARM headers on preset change', async () => {
    admin();
    await mount();
    await setupForm();
    await select('Endpoint preset', 'Microsoft Learn');
    await select('Setup mode', 'Import existing');
    expect(api.setupConnection).not.toHaveBeenCalled();
    await click('Import connection');
    expect(api.setupConnection).toHaveBeenCalledWith(expect.objectContaining({
      url: 'https://learn.microsoft.com/api/mcp', headers: {},
      allowed_tools: ['microsoft_docs_search', 'microsoft_docs_fetch', 'microsoft_code_sample_search'],
    }), true);
  });

  it('sets only the permitted header when CostManagement is toggled', async () => {
    admin();
    await mount();
    await setupForm();
    await act(async () => checkbox('CostManagement toolset').click());
    await click('Create connection');
    expect(api.setupConnection).toHaveBeenCalledWith(expect.objectContaining({ headers: {} }), false);
  });

  it.each(['api://resource/.default', 'https://user:secret@example.com', 'https://example.com?token=secret', 'not-an-audience'])('rejects invalid resource audience %s', async audience => {
    admin();
    await mount();
    await setupForm();
    await input('Resource audience', audience);
    expect(button('Create connection').disabled).toBe(true);
    expect(button('Import connection').disabled).toBe(true);
    expect(api.setupConnection).not.toHaveBeenCalled();
  });

  it('requires explicit discovery and explicit narrowed approval, then refreshes ordinary choices', async () => {
    admin();
    await mount();
    await setupForm();
    await click('Create connection');
    expect(document.body.textContent).toContain('does not run a model or tools');
    await click('Verify connection');
    expect(api.testConnection).toHaveBeenCalledExactlyOnceWith('costs-a1');
    expect(api.approveConnection).not.toHaveBeenCalled();
    await act(async () => checkbox('forecast_costs').click());
    expect(document.body.textContent).toContain('MCP tools discovered');
    await click('Publish reviewed tools');
    expect(api.approveConnection).toHaveBeenCalledExactlyOnceWith('costs-a1', { approved: true, allowed_tools: ['query_costs', 'list_dimensions'] });
    expect(api.foundryConnections).toHaveBeenCalledOnce();
    expect(document.body.textContent).toContain('Status: approved');
    expect(api.connect).not.toHaveBeenCalled();
  });

  it('intersects actual discovery with the reviewed cap and retains prior selection', async () => {
    admin();
    api.testConnection.mockResolvedValue({ ok: true, connected: true, status: 'discovered', tools: ['query_costs', 'create_budget', '*'] });
    await mount();
    await setupForm();
    await select('Setup mode', 'Import existing');
    await click('Import connection');
    await click('Verify connection');
    expect(checkbox('query_costs').checked).toBe(true);
    expect(document.querySelectorAll('input[type="checkbox"]')).toHaveLength(1);
    await click('Publish reviewed tools');
    expect(api.approveConnection).toHaveBeenCalledWith('costs-a1', { approved: true, allowed_tools: ['query_costs'] });
  });

  it.each([
    { status: 'configuration_validated', ok: true, connected: false, tools: reviewedTools },
    { status: 'discovered', ok: true, connected: true, tools: [] },
    { status: 'discovered', ok: true, connected: false, tools: reviewedTools },
    { status: 'approval_required', ok: false, connected: false, tools: [] },
    { status: 'authorization_required', ok: false, connected: false, tools: [] },
    { status: 'target_mismatch', ok: false, connected: false, tools: [] },
    { status: 'tool_mismatch', ok: false, connected: false, tools: [] },
    { status: 'timeout', ok: false, connected: false, tools: [] },
    { status: 'failed', ok: false, connected: false, tools: [] },
  ])('does not approve or report discovery without actual listing: $status $connected', async response => {
    admin();
    api.testConnection.mockResolvedValue(response);
    await mount();
    await setupForm();
    await click('Create connection');
    await click('Verify connection');
    expect(document.body.textContent).not.toContain('Discovered through Foundry');
    expect(button('Publish reviewed tools').disabled).toBe(true);
    expect(api.approveConnection).not.toHaveBeenCalled();
    if (response.status === 'configuration_validated') expect(document.body.textContent).toContain('Execution remains unverified');
  });

  it('shows safe actionable errors without upstream details', async () => {
    admin();
    api.setupConnection.mockRejectedValue(new Error('private bearer secret'));
    await mount();
    await setupForm();
    await click('Create connection');
    expect(document.body.textContent).toContain('Review delegated Azure permissions, Entra consent and project configuration');
    expect(document.body.textContent).not.toContain('private bearer secret');
    expect(button('Create connection').disabled).toBe(false);
  });

  it('allows confirmed revoke without creation configuration and renders returned tombstone', async () => {
    admin(false);
    api.adminConnections.mockResolvedValue({ connections: [{ ...draft, status: 'approved' }] });
    api.approveConnection.mockResolvedValue({ project_connection_id: 'costs-a1', status: 'revoked', actor_tenant_id: 'tenant', actor_object_id: 'admin', updated_at: 'now' });
    await mount();
    await click('Manage connections');
    await select('Tracked connection', 'costs-a1 (approved)');
    expect(button('Verify connection').disabled).toBe(true);
    await click('Revoke for users');
    expect(api.approveConnection).not.toHaveBeenCalled();
    expect(document.body.textContent).toContain('In-flight requests are not stopped atomically');
    await click('Confirm revoke');
    expect(api.approveConnection).toHaveBeenCalledWith('costs-a1', { approved: false });
    expect(api.foundryConnections).toHaveBeenCalledOnce();
    expect(document.body.textContent).toContain('Status: revoked');
    expect(document.body.textContent).toContain('Reimport this connection');
    expect(document.body.textContent).not.toContain('Project principal ID');
    expect(button('Reimport connection').disabled).toBe(true);
  });

  it.each([false, true])('recovers full 93-character revoked ID unchanged; metadata=%s', async metadata => {
    admin();
    const name = `${'a'.repeat(80)}-123456789abc`;
    api.adminConnections.mockResolvedValue({ connections: [{ ...(metadata ? draft : {}), project_connection_id: name, status: 'revoked' }] });
    api.setupConnection.mockResolvedValue({ ...draft, name, project_connection_id: name });
    await mount();
    await click('Manage connections');
    await select('Tracked connection', `${name} (revoked)`);
    expect(document.body.textContent).not.toContain('Verify connection');
    await click('Reimport connection');
    expect(field('Setup mode').textContent).toBe('Import existing');
    expect((field('Connection name') as HTMLInputElement).maxLength).toBe(100);
    expect((field('Connection name') as HTMLInputElement).value).toBe(name);
    expect(api.setupConnection).not.toHaveBeenCalled();
    await input('Resource audience', 'api://exact-resource');
    await click('Import connection');
    expect(api.setupConnection).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ name }), true);
    expect(document.body.textContent).toContain('Status: draft');
    expect(button('Publish reviewed tools').disabled).toBe(true);
    expect(api.testConnection).not.toHaveBeenCalled();
    expect(api.approveConnection).not.toHaveBeenCalled();
    expect(api.foundryConnections).not.toHaveBeenCalled();
  });

  it.each([
    { mode: 'Create new', length: 80, valid: true, importExisting: false },
    { mode: 'Create new', length: 81, valid: false, importExisting: false },
    { mode: 'Import existing', length: 93, valid: true, importExisting: true },
    { mode: 'Import existing', length: 100, valid: true, importExisting: true },
    { mode: 'Import existing', length: 101, valid: false, importExisting: true },
  ])('validates mounted $mode name length $length without truncation', async ({ mode, length, valid, importExisting }) => {
    admin();
    await mount();
    await setupForm();
    await select('Setup mode', mode);
    const nameInput = field('Connection name') as HTMLInputElement;
    expect(nameInput.maxLength).toBe(importExisting ? 100 : 80);
    const name = 'a'.repeat(length);
    await input('Connection name', name);
    expect(nameInput.value).toBe(name);
    const action = importExisting ? 'Import connection' : 'Create connection';
    expect(button(action).disabled).toBe(!valid);
    expect(button(importExisting ? 'Create connection' : 'Import connection').disabled).toBe(true);
    await click(action);
    if (valid) {
      expect(api.setupConnection).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ name }), importExisting);
    } else {
      expect(document.body.textContent).toContain(`Use 1-${nameInput.maxLength} ASCII`);
      expect(api.setupConnection).not.toHaveBeenCalled();
    }
  });

  it.each(['create', 'test', 'approve', 'revoke'])('ignores delayed %s after close and reopen', async action => {
    admin();
    api.adminConnections.mockResolvedValue({ connections: [draft] });
    let resolve!: (value: unknown) => void;
    const delayed = new Promise(onResolve => { resolve = onResolve; });
    await mount();
    await setupForm();
    if (action === 'create') {
      api.setupConnection.mockReturnValueOnce(delayed);
      await click('Create connection');
    } else {
      await select('Tracked connection', 'costs-a1 (draft)');
      if (action === 'test') {
        api.testConnection.mockReturnValueOnce(delayed);
        await click('Verify connection');
      } else {
        if (action === 'approve') await click('Verify connection');
        api.approveConnection.mockReturnValueOnce(delayed);
        if (action === 'revoke') {
          await click('Revoke for users');
          await click('Confirm revoke');
        } else await click('Publish reviewed tools');
      }
    }
    await click('Close setup');
    await click('Manage connections');
    await input('Connection name', 'fresh');
    await act(async () => resolve(action === 'test' ? { ok: true, connected: true, status: 'discovered', tools: reviewedTools } : draft));
    expect((field('Connection name') as HTMLInputElement).value).toBe('fresh');
    expect(document.body.textContent).not.toContain('Discovered through Foundry');
    expect(document.body.textContent).not.toContain('Status: draft');
  });

  it('ignores an old create response after an input change', async () => {
    admin();
    let resolve!: (value: unknown) => void;
    api.setupConnection.mockReturnValueOnce(new Promise(onResolve => { resolve = onResolve; }));
    await mount();
    await setupForm();
    await click('Create connection');
    await input('Connection name', 'new-draft');
    await act(async () => resolve(draft));
    expect((field('Connection name') as HTMLInputElement).value).toBe('new-draft');
    expect(document.body.textContent).not.toContain('Status: draft');
  });

  it('does not restore delayed discovery after selecting another tracked draft', async () => {
    admin();
    api.adminConnections.mockResolvedValue({ connections: [draft, { ...draft, name: 'other', project_connection_id: 'other' }] });
    let resolve!: (value: unknown) => void;
    api.testConnection.mockReturnValueOnce(new Promise(onResolve => { resolve = onResolve; }));
    await mount();
    await click('Manage connections');
    await select('Tracked connection', 'costs-a1 (draft)');
    await click('Verify connection');
    await select('Tracked connection', 'other (draft)');
    await act(async () => resolve({ ok: true, connected: true, status: 'discovered', tools: reviewedTools }));
    expect(field('Tracked connection').textContent).toContain('other (draft)');
    expect(document.body.textContent).not.toContain('Discovered through Foundry');
    expect(button('Publish reviewed tools').disabled).toBe(true);
    expect(button('Verify connection').disabled).toBe(false);
  });

  it('ignores delayed rejection and finally after closing and reopening setup', async () => {
    admin();
    let reject!: (value: Error) => void;
    api.setupConnection.mockReturnValueOnce(new Promise((_, onReject) => { reject = onReject; }));
    await mount();
    await setupForm();
    await click('Create connection');
    await click('Close setup');
    await setupForm();
    await act(async () => reject(new Error('old setup failed')));
    expect(document.body.textContent).not.toContain('Connection action failed');
    expect(button('Create connection').disabled).toBe(false);
  });

  it('ignores delayed tracked-list responses from a closed setup session', async () => {
    admin();
    let resolve!: (value: unknown) => void;
    api.adminConnections.mockReturnValueOnce(new Promise(onResolve => { resolve = onResolve; }));
    await mount();
    await click('Manage connections');
    await click('Close setup');
    await click('Manage connections');
    await act(async () => resolve({ connections: [draft] }));
    await act(async () => (field('Tracked connection') as HTMLButtonElement).click());
    expect(document.querySelector('[role="option"]')).toBeNull();
  });

  it('retains explicit selection across a repeated discovery, and clears results on New connection', async () => {
    admin();
    await mount();
    await setupForm();
    await click('Create connection');
    await click('Verify connection');
    await act(async () => checkbox('forecast_costs').click());
    await click('Verify connection');
    expect(checkbox('forecast_costs').checked).toBe(false);
    await click('New connection');
    expect(document.body.textContent).not.toContain('Discovered through Foundry');
    expect((field('Connection name') as HTMLInputElement).value).toBe('');
    expect(api.approveConnection).not.toHaveBeenCalled();
  });

  it('shows a safe tracked-list load error without enabling setup writes', async () => {
    admin();
    api.adminConnections.mockRejectedValue(new Error('upstream private body'));
    await mount();
    await click('Manage connections');
    expect(document.body.textContent).toContain('Unable to load tracked connections');
    expect(document.body.textContent).not.toContain('upstream private body');
    expect(api.setupConnection).not.toHaveBeenCalled();
  });

  it('publishes only an explicitly acknowledged configured subset with a fresh request', async () => {
    admin();
    api.testConnection.mockResolvedValue({ ok: false, connected: false, status: 'configuration_validated', execution_mode: 'foundry', test_kind: 'foundry_discovery', tool_count: 0, tools: [] });
    await mount();
    await setupForm();
    expect(document.body.textContent).toContain('Import writes Haris draft metadata to an existing Azure connection');
    await click('Create connection');
    await click('Verify connection');
    expect(document.body.textContent).not.toContain('Discovered through Foundry');
    expect(document.body.textContent).toContain('Execution remains unverified');
    expect(button('Publish reviewed tools').disabled).toBe(true);
    await click('Publish reviewed tools');
    expect(api.approveConnection).not.toHaveBeenCalled();
    await act(async () => checkbox('Discovery and cost access are not verified').click());
    expect(button('Publish reviewed tools').disabled).toBe(false);
    await act(async () => checkbox('forecast_costs').click());
    expect(checkbox('Discovery and cost access are not verified').checked).toBe(false);
    expect(button('Publish reviewed tools').disabled).toBe(true);
    await act(async () => checkbox('Discovery and cost access are not verified').click());
    expect(api.approveConnection).not.toHaveBeenCalled();
    await click('Publish reviewed tools');
    expect(api.approveConnection).toHaveBeenCalledExactlyOnceWith('costs-a1', { approved: true, allowed_tools: ['query_costs', 'list_dimensions'] });
    expect(api.foundryConnections).toHaveBeenCalledOnce();
    expect(button('Publish reviewed tools').disabled).toBe(true);
    expect(api.test).not.toHaveBeenCalled();
    expect(api.connect).not.toHaveBeenCalled();
  });

  it('resets acknowledgment on verification, tracked selection, close and input changes', async () => {
    admin();
    api.adminConnections.mockResolvedValue({ connections: [draft, { ...draft, project_connection_id: 'other' }] });
    api.testConnection.mockResolvedValue({ ok: false, connected: false, status: 'configuration_validated', tools: [] });
    await mount();
    await click('Manage connections');
    await select('Tracked connection', 'costs-a1 (draft)');
    await click('Verify connection');
    await act(async () => checkbox('Discovery and cost access are not verified').click());
    await click('Verify connection');
    expect(checkbox('Discovery and cost access are not verified').checked).toBe(false);
    await act(async () => checkbox('Discovery and cost access are not verified').click());
    await select('Tracked connection', 'other (draft)');
    expect(button('Publish reviewed tools').disabled).toBe(true);
    await click('Verify connection');
    expect(checkbox('Discovery and cost access are not verified').checked).toBe(false);
    await act(async () => checkbox('Discovery and cost access are not verified').click());
    await click('Close setup');
    await click('Manage connections');
    await select('Tracked connection', 'other (draft)');
    await click('Verify connection');
    expect(checkbox('Discovery and cost access are not verified').checked).toBe(false);
    await act(async () => checkbox('Discovery and cost access are not verified').click());
    await click('New connection');
    await input('Connection name', 'changed');
    await input('Resource audience', 'invalid');
    expect(document.body.textContent).not.toContain('Discovery and cost access are not verified');
    expect(button('Create connection').disabled).toBe(true);
    expect(api.approveConnection).not.toHaveBeenCalled();
  });

  it('rejects empty or unreviewed configured caps even after acknowledgment', async () => {
    admin();
    api.setupConnection.mockResolvedValue({ ...draft, allowed_tools: ['query_costs', 'create_budget', '*'] });
    api.testConnection.mockResolvedValue({ ok: false, connected: false, status: 'configuration_validated', tools: [] });
    await mount();
    await setupForm();
    await click('Create connection');
    await click('Verify connection');
    expect(document.querySelectorAll('fieldset input')).toHaveLength(1);
    await act(async () => checkbox('Discovery and cost access are not verified').click());
    expect(button('Publish reviewed tools').disabled).toBe(true);
    await act(async () => checkbox('query_costs').click());
    await act(async () => checkbox('Discovery and cost access are not verified').click());
    await click('Publish reviewed tools');
    expect(api.approveConnection).not.toHaveBeenCalled();
  });

  it.each(['create', 'import', 'publish', 'revoke'])('shows safe delegated 403 for Reader %s without successful policy side effects', async action => {
    admin();
    const denied = { response: { status: 403, data: { detail: 'permission_denied: private upstream body' } } };
    api.testConnection.mockResolvedValue({ ok: false, connected: false, status: 'configuration_validated', tools: [] });
    await mount();
    await setupForm();
    expect(document.body.textContent).toContain('access is not guaranteed');
    if (action === 'create' || action === 'import') {
      api.setupConnection.mockRejectedValueOnce(denied);
      if (action === 'import') await select('Setup mode', 'Import existing');
      await click(action === 'create' ? 'Create connection' : 'Import connection');
      expect(document.body.textContent).not.toContain('Status: draft');
    } else {
      await click('Create connection');
      api.approveConnection.mockRejectedValueOnce(denied);
      if (action === 'publish') {
        await click('Verify connection');
        await act(async () => checkbox('Discovery and cost access are not verified').click());
        await click('Publish reviewed tools');
        expect(checkbox('Discovery and cost access are not verified').checked).toBe(false);
        expect(button('Publish reviewed tools').disabled).toBe(true);
      } else {
        await click('Revoke for users');
        await click('Confirm revoke');
      }
      expect(document.body.textContent).toContain('Status: draft');
    }
    expect(document.body.textContent).toContain('Review delegated Azure permissions, Entra consent and project configuration');
    expect(document.body.textContent).not.toContain('private upstream body');
    expect(document.body.textContent).not.toContain('Status: approved');
    expect(document.body.textContent).not.toContain('Status: revoked');
    expect(api.foundryConnections).not.toHaveBeenCalled();
    expect(api.connect).not.toHaveBeenCalled();
  });

  it('restores keyboard focus to Manage connections after closing setup', async () => {
    admin();
    await mount();
    await click('Manage connections');
    await click('Close setup');
    expect(document.activeElement).toBe(button('Manage connections'));
  });

  const armConnector: McpConnector = {
    id: 'arm', name: 'Azure Resource Manager', description_short: 'Reviewed Azure resource and cost tools.',
    endpoint: armUrl, auth_methods: ['ProjectManagedIdentity'], audience: 'api://server-owned-resource',
    audience_provenance: 'https://learn.microsoft.com/azure/metadata', identity_compatibility: 'unverified',
    reviewed_tool_cap: ['query_costs', 'forecast_costs', 'list_dimensions'], default_tools: ['query_costs', 'forecast_costs'],
    headers: { 'x-mcp-toolset': 'CostManagement' }, connection_kind: 'project_connection', builtin_key: null, already_added: false,
  };
  const learnConnector: McpConnector = {
    ...armConnector, id: 'learn', name: 'Microsoft Learn', description_short: 'Microsoft documentation.',
    endpoint: 'https://learn.microsoft.com/api/mcp', audience: null, audience_provenance: null,
    auth_methods: ['none'], identity_compatibility: 'not_applicable', reviewed_tool_cap: [], default_tools: [],
    headers: {}, connection_kind: 'builtin', builtin_key: 'learn',
  };
  const existingDraft = {
    project_connection_id: 'user-created-arm', name: 'My existing ARM', preset_id: 'arm', endpoint: armUrl,
    auth_type: 'ProjectManagedIdentity', audience: armConnector.audience, project_principal_id: 'configured-project-identity',
    status: 'draft', publication_revision: 'draft-revision', metadata_status: 'verified',
  };
  const completed: McpConnectOperation = {
    stage: 'complete', status: 'complete', operation_id: 'operation-1', project_connection_id: 'user-created-arm',
    server_key: 'new-arm', publication_revision: 'published-revision', metadata_status: 'verified',
    discovery_status: 'not_tested', cost_status: 'not_tested', next_request_ready: true, error: null,
  };
  function unified() {
    admin();
    api.connectors.mockResolvedValue({ connectors: [armConnector, learnConnector] });
    api.existingConnections.mockResolvedValue({ existing_connections: [existingDraft], truncated: false });
    api.connectReviewed.mockResolvedValue(completed);
  }
  async function openUnified() {
    await click('Available connectors');
    await click('Connect Azure Resource Manager');
  }
  async function mountRegisteredSetup(servers: McpServer[]) {
    await act(async () => root.render(createElement(Provider, { theme }, createElement(Setup, {
      connector: armConnector, registeredServers: servers,
      onClose: () => {}, onComplete: async () => {}, onView: () => {},
    }))));
  }
  async function reviewUnified() {
    await openUnified();
    await click('Continue');
    await click('Continue');
    await click('Continue');
    await act(async () => checkbox('I acknowledge MCP discovery and cost access are not tested').click());
  }

  const registeredArm: McpServer = {
    ...localServer, ...nativeSettings, key: 'registered-arm', name: 'Existing ARM', has_token: false,
    execution_mode: 'foundry',
    project_connection_id: existingDraft.project_connection_id,
    allowed_tools: Array.from({ length: 11 }, (_, index) => `reviewed_tool_${index}`),
  };

  async function expectRowFocus(key: string) {
    await act(async () => { await new Promise<void>(resolve => requestAnimationFrame(() => resolve())); });
    expect(document.activeElement?.id).toBe(`mcp-server-${key}`);
  }

  function expectNoRegistrationWrites() {
    for (const method of [api.connectReviewed, api.add, api.update, api.toggle, api.setupConnection, api.approveConnection]) {
      expect(method).not.toHaveBeenCalled();
    }
  }

  it('shows the actual registered ARM catalog state and views its row without Azure setup calls', async () => {
    unified();
    await mount([registeredArm]);
    await click('Available connectors');
    expect(document.querySelector('.mcp-connector')?.textContent).toContain('Added to Haris');
    expect(document.querySelector('.mcp-connector')?.textContent).not.toContain('Not added');
    expect(document.querySelector('.mcp-connector')?.textContent).not.toContain('Connect');
    expect(document.querySelector('.mcp-connector')?.textContent).not.toContain('Add another');
    await click('View connection Azure Resource Manager');
    await expectRowFocus(registeredArm.key);
    expect(api.managedIdentities).not.toHaveBeenCalled();
    expect(api.existingConnections).not.toHaveBeenCalled();
    expectNoRegistrationWrites();
  });

  it.each([true, false])('blocks redundant setup without replacing the existing 11 tools; enabled=%s', async enabled => {
    unified();
    api.connectors.mockResolvedValue({ connectors: [{ ...armConnector, default_tools: ['query_costs'] }] });
    await mount([{ ...registeredArm, enabled }]);
    await click('Available connectors');
    if (!enabled) expect(document.querySelector('.mcp-connector')?.textContent).toContain('Disabled');
    expect(document.querySelector('.mcp-connector')?.textContent).not.toContain('Connect');
    await mountRegisteredSetup([{ ...registeredArm, enabled }]);
    const dialog = document.querySelector('[role="dialog"]')!;
    expect(dialog.textContent).toContain('11 selected tools');
    expect(dialog.textContent).toContain('Existing settings will not be changed');
    expect(dialog.textContent).not.toContain('Connected');
    if (!enabled) expect(dialog.textContent).toContain('but disabled');
    expect(button('Continue').disabled).toBe(true);
    await click('Continue');
    expect(dialog.textContent).toContain('Configure connection');
    await click('View existing connection');
    expectNoRegistrationWrites();
    expect(registeredArm.allowed_tools).toHaveLength(11);
  });

  it.each(['connection', 'endpoint', 'execution'] as const)('does not confuse a different %s with the selected registration', async difference => {
    unified();
    const server = { ...registeredArm,
      ...(difference === 'connection' ? { project_connection_id: 'another-arm' }
        : difference === 'endpoint' ? { url: 'https://other.example/mcp' } : { execution_mode: 'local' as const }),
    };
    await mount([server]);
    await mountRegisteredSetup([server]);
    expect(button('Continue').disabled).toBe(false);
    expect(document.querySelector('[role="dialog"]')?.textContent).not.toContain('11 selected tools');
    await click('Continue'); await click('Continue'); await click('Continue');
    await act(async () => checkbox('I acknowledge MCP discovery and cost access are not tested').click());
    await click('Connect');
    expect(api.connectReviewed).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
      project_connection_id: existingDraft.project_connection_id, allowed_tools: armConnector.default_tools,
    }), expect.any(String));
    expect(api.update).not.toHaveBeenCalled();
  });

  it('allows another candidate or explicit creation after recognizing a registered candidate', async () => {
    unified();
    api.existingConnections.mockResolvedValue({ existing_connections: [existingDraft,
      { ...existingDraft, project_connection_id: 'another-arm', name: 'Other ARM' }], truncated: false });
    await mount([registeredArm]);
    await mountRegisteredSetup([registeredArm]);
    expect(button('Continue').disabled).toBe(true);
    await select('Foundry connection', 'My existing ARM (draft)');
    expect(button('Continue').disabled).toBe(true);
    await select('Foundry connection', 'Other ARM (draft)');
    expect(button('Continue').disabled).toBe(false);
    await select('Foundry connection', 'Create new connection');
    expect(button('Continue').disabled).toBe(false);
    expectNoRegistrationWrites();
  });

  it('requires review of ambiguous registrations without choosing an arbitrary row', async () => {
    unified();
    await mount([registeredArm, { ...registeredArm, key: 'duplicate-arm', name: 'Another registration', enabled: false }]);
    await click('Available connectors');
    expect(document.querySelector('.mcp-connector')?.textContent).toContain('2 added to Haris (1 disabled)');
    await click('Your connections Azure Resource Manager');
    expect(document.querySelector('[role="tabpanel"]')?.textContent).toContain('Another registration');
    await mountRegisteredSetup([registeredArm, { ...registeredArm, key: 'duplicate-arm' }]);
    expect(document.querySelector('[role="dialog"]')?.textContent).toContain('Multiple Haris registrations match');
    expect(button('Continue').disabled).toBe(true);
    await click('Your connections');
    expectNoRegistrationWrites();
  });

  it.each([
    ['owner_tools_conflict', 'different tool selection'],
    ['owner_registration_disabled', 'not automatically enabled'],
    ['stale_owner_configuration', 'registration differs'],
  ])('explains %s without permission blame and routes a raced registration to its real row', async (code, explanation) => {
    unified();
    api.connectReviewed.mockRejectedValueOnce({ response: { status: 409, data: {
      ...completed, status: 'partial', stage: 'save_owner_row', server_key: registeredArm.key, next_request_ready: false,
      error: { code, retryable: false, outcome_unknown: false, message: 'private SDK payload' },
    } } });
    await mount();
    await reviewUnified();
    api.list.mockResolvedValue({ builtin: [], custom: [registeredArm] });
    await click('Connect');
    const text = document.querySelector('[role="dialog"]')!.textContent;
    expect(text).toContain(explanation);
    expect(text).toContain(code);
    expect(text).toContain('Your Haris list: Requires review');
    expect(text).toContain('Reviewed tools: Complete');
    expect(text).not.toContain('delegated Azure permissions');
    expect(text).not.toContain('private SDK payload');
    expect(text).not.toContain('revoked publication revision');
    expect(text).not.toContain('Ready for your next chat request');
    expect([...document.querySelectorAll('button')].some(item => item.textContent === 'Retry Connect')).toBe(false);
    expect(api.connectReviewed).toHaveBeenCalledOnce();
    expect(api.update).not.toHaveBeenCalled();
    expect(api.toggle).not.toHaveBeenCalled();
    expect(api.add).not.toHaveBeenCalled();
    expect(api.list).toHaveBeenCalledTimes(2);
    await click('View existing connection');
    await expectRowFocus(registeredArm.key);
  });

  it.each(['storage_unavailable', 'owner_save_failed'])('explains %s at the Haris save stage and retries only the frozen body and key', async code => {
    unified();
    api.connectReviewed.mockRejectedValueOnce({ response: { status: 503, data: {
      ...completed, status: 'partial', stage: 'save_owner_row', server_key: null, next_request_ready: false,
      error: { code, retryable: true, outcome_unknown: true },
    } } });
    await mount(); await reviewUnified(); await click('Connect');
    const text = document.querySelector('[role="dialog"]')!.textContent;
    expect(text).toContain('Azure connection and policy stages completed');
    expect(text).toContain('saving to your Haris list could not be confirmed');
    expect(text).toContain('may already appear');
    expect(text).toContain(code);
    expect(text).not.toContain('delegated Azure permissions');
    expect(text).not.toContain('Azure write outcome is unknown');
    expect(text).not.toContain('Ready for your next chat request');
    expect(api.list).toHaveBeenCalledOnce();
    const original = api.connectReviewed.mock.calls[0];
    await click('Retry Connect');
    expect(api.connectReviewed).toHaveBeenCalledTimes(2);
    expect(api.connectReviewed.mock.calls[1]).toEqual(original);
    expect(api.connectReviewed.mock.calls[1][0]).toBe(original[0]);
  });

  it('uses server-owned presets, real identity search, and selects the single matching user draft', async () => {
    unified();
    await mount();
    await openUnified();
    expect(api.managedIdentities).toHaveBeenCalledExactlyOnceWith();
    expect(api.existingConnections).toHaveBeenCalledExactlyOnceWith();
    expect(field('Foundry connection').textContent).toBe('My existing ARM (draft)');
    expect(document.body.textContent).toContain('api://server-owned-resource');
    expect(document.querySelector('input[required][value="api://server-owned-resource"]')).toBeNull();
    expect(field('Authentication').textContent).toBe('Managed identity');
    await input('Project managed identity', 'invented user identity');
    expect(button('Continue').disabled).toBe(true);
    await act(async () => (field('Project managed identity') as HTMLInputElement).click());
    expect([...document.querySelectorAll('[role="option"]')].some(item => item.textContent?.includes('invented'))).toBe(false);
    await input('Project managed identity', 'configured-project');
    const option = [...document.querySelectorAll<HTMLElement>('[role="option"]')].find(item => item.textContent?.includes('configured-project-identity'));
    expect(option).toBeTruthy();
    await act(async () => option!.click());
    expect(button('Continue').disabled).toBe(false);
    expect(api.connectReviewed).not.toHaveBeenCalled();
    expect(api.setupConnection).not.toHaveBeenCalled();
  });

  it('shows metadata-only green configuration checks with neutral untested discovery and cost', async () => {
    unified();
    await mount();
    await openUnified();
    await click('Continue');
    expect(document.body.textContent).toContain('Configuration verified');
    expect(document.body.textContent).toContain('metadata only');
    expect(document.body.textContent).toContain('MCP discovery: Not tested');
    expect(document.body.textContent).toContain('Cost access: Not tested');
    expect(api.testConnection).not.toHaveBeenCalled();
    expect(api.test).not.toHaveBeenCalled();
    expect(api.connectReviewed).not.toHaveBeenCalled();
    expect(document.activeElement?.textContent).toBe('Review checks');
  });

  it('makes exactly one explicit compound Connect with exact reviewed intent and UUID, then refreshes both lists', async () => {
    unified();
    await mount();
    await reviewUnified();
    expect(api.connectReviewed).not.toHaveBeenCalled();
    api.list.mockResolvedValue({ builtin: [], custom: [{ ...localServer, ...nativeSettings, key: 'new-arm', name: 'Azure Resource Manager', has_token: false }] });
    const oldListCalls = api.list.mock.calls.length;
    await click('Connect');
    expect(api.connectReviewed).toHaveBeenCalledExactlyOnceWith({
      preset_id: 'arm', name: 'Azure Resource Manager', auth_type: 'ProjectManagedIdentity',
      project_connection_id: 'user-created-arm', allowed_tools: ['query_costs', 'forecast_costs'],
      expected_revision: 'draft-revision', acknowledge_unverified: true,
    }, expect.stringMatching(/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i));
    expect(api.foundryConnections).toHaveBeenCalledOnce();
    expect(api.list.mock.calls.length).toBe(oldListCalls + 1);
    expect(document.body.textContent).toContain('Ready for your next chat request');
    expect(document.body.textContent).not.toContain('MCP connected');
    await click('View connection');
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 10)); });
    expect(document.body.textContent).toContain('Added to Haris');
    expect(document.activeElement?.id).toBe('mcp-server-new-arm');
    expect(api.setupConnection).not.toHaveBeenCalled();
    expect(api.approveConnection).not.toHaveBeenCalled();
  });

  it('keeps new setup metadata honest and sends null connection/revision only after explicit review', async () => {
    unified();
    api.existingConnections.mockResolvedValue({ existing_connections: [], truncated: false });
    await mount();
    await openUnified();
    expect(field('Foundry connection').textContent).toBe('Create new connection');
    await input('Display name', 'Finance costs');
    await click('Continue');
    expect(document.body.textContent).toContain('Preset validated');
    expect(document.body.textContent).not.toContain('Configuration verified');
    expect(document.body.textContent).toContain('No Foundry connection has been created or tested');
    await click('Continue');
    await act(async () => checkbox('forecast_costs').click());
    await click('Continue');
    expect(button('Connect').disabled).toBe(true);
    await act(async () => checkbox('I acknowledge MCP discovery and cost access are not tested').click());
    await click('Connect');
    expect(api.connectReviewed).toHaveBeenCalledWith(expect.objectContaining({
      name: 'Finance costs', project_connection_id: null, expected_revision: null, allowed_tools: ['query_costs'],
    }), expect.any(String));
  });

  it('resumes partial failure with exactly the same body/key, freezes edits, and preserves completed stages', async () => {
    unified();
    const partial = { ...completed, stage: 'save_owner_row', status: 'partial', server_key: null,
      error: { code: 'owner_save_failed', retryable: true, outcome_unknown: false } };
    api.connectReviewed.mockRejectedValueOnce({ response: { status: 503, data: partial } });
    await mount();
    await reviewUnified();
    await click('Connect');
    expect(document.body.textContent).toContain('Foundry connection: Complete');
    expect(document.body.textContent).toContain('Your Haris list: Stopped');
    expect(document.body.textContent).toContain('user-created-arm');
    expect(document.body.textContent).not.toContain('Ready for your next chat request');
    expect([...document.querySelectorAll('button')].some(item => item.textContent === 'Back')).toBe(false);
    expect(checkbox('I acknowledge MCP discovery and cost access are not tested').disabled).toBe(true);
    const [body, key] = api.connectReviewed.mock.calls[0];
    await click('Close setup');
    expect(document.body.textContent).toContain('Leaving abandons this reviewed intent');
    await click('Keep setup');
    await click('Retry Connect');
    expect(api.connectReviewed).toHaveBeenCalledTimes(2);
    expect(api.connectReviewed.mock.calls[1]).toEqual([body, key]);
  });

  it.each([401, 403, 409, 422, 502])('shows stage failure for HTTP %s, never adds optimistic rows or retries nonretryable outcomes', async status => {
    unified();
    api.connectReviewed.mockRejectedValue({ response: { status, data: { ...completed, status: 'failed', stage: 'authorize', next_request_ready: false,
      error: { code: 'authorization_denied', retryable: false, outcome_unknown: false } } } });
    await mount();
    await reviewUnified();
    await click('Connect');
    expect(document.body.textContent).toContain('Delegated authorization: Stopped');
    expect(document.body.textContent).not.toContain('Ready for your next chat request');
    expect(document.querySelector('.status-pill--active')).toBeNull();
    expect(button('Retry Connect').disabled).toBe(true);
    expect(api.list).toHaveBeenCalledOnce();
    expect(api.foundryConnections).not.toHaveBeenCalled();
  });

  it.each([401, 403, 409, 422, 502].flatMap(status => ['text', 'array'].map(shape => ({ status, shape }))))('blocks unstructured HTTP $status denial: $shape', async ({ status, shape }) => {
    unified();
    api.connectReviewed.mockRejectedValue({ response: { status, data: {
      detail: shape === 'array' ? [{ msg: 'private upstream', loc: ['body', 'name'] }] : 'private upstream',
    } } });
    await mount();
    await reviewUnified();
    await click('Connect');
    expect(document.body.textContent).toContain('Connect could not be confirmed');
    expect(document.body.textContent).not.toContain('private');
    expect(button('Retry Connect').disabled).toBe(true);
  });

  it.each([
    new Error('private token'),
    new AxiosError('private token', 'ERR_NETWORK'),
    new AxiosError('private token', 'ECONNABORTED'),
    { response: { status: 0 } },
  ])('allows only manual exact-intent retry after transport-unknown failure: %j', async failure => {
    unified();
    api.connectReviewed.mockRejectedValueOnce(failure).mockResolvedValueOnce(completed);
    await mount();
    await reviewUnified();
    await click('Connect');
    expect(document.body.textContent).toContain('The write outcome is unknown');
    expect(document.body.textContent).not.toContain('private');
    expect(button('Retry Connect').disabled).toBe(false);
    expect(checkbox('I acknowledge MCP discovery and cost access are not tested').disabled).toBe(true);
    expect([...document.querySelectorAll('button')].some(item => item.textContent === 'Back')).toBe(false);
    expect(api.connectReviewed).toHaveBeenCalledOnce();
    expect(api.foundryConnections).not.toHaveBeenCalled();
    const [body, key] = api.connectReviewed.mock.calls[0];
    expect(body).toEqual({
      preset_id: 'arm', name: 'Azure Resource Manager', auth_type: 'ProjectManagedIdentity',
      project_connection_id: 'user-created-arm', allowed_tools: ['query_costs', 'forecast_costs'],
      expected_revision: 'draft-revision', acknowledge_unverified: true,
    });
    expect(key).toMatch(/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i);
    await click('Retry Connect');
    expect(api.connectReviewed).toHaveBeenCalledTimes(2);
    expect(api.connectReviewed.mock.calls[1]).toEqual([body, key]);
    expect(api.connectReviewed.mock.calls[1][0]).toBe(body);
    expect(document.body.textContent).toContain('Ready for your next chat request');
    expect(api.setupConnection).not.toHaveBeenCalled();
    expect(api.approveConnection).not.toHaveBeenCalled();
    expect(api.add).not.toHaveBeenCalled();
    expect(api.connect).not.toHaveBeenCalled();
  });

  it.each(['identities', 'existing'])('blocks Connect on failed %s lookup and supports safe retry', async source => {
    unified();
    const method = source === 'identities' ? api.managedIdentities : api.existingConnections;
    method.mockRejectedValueOnce(new Error('private upstream credentials'));
    await mount();
    await openUnified();
    expect(button('Continue').disabled).toBe(true);
    expect(field('Foundry connection').textContent).not.toContain('Create new');
    expect(document.body.textContent).not.toContain('private upstream credentials');
    await click('Retry checks');
    expect(button('Continue').disabled).toBe(false);
    expect(api.connectReviewed).not.toHaveBeenCalled();
  });

  it('fails closed on preset read failure with retry and no fabricated fallback catalog', async () => {
    unified();
    api.connectors.mockRejectedValueOnce(new Error('private upstream'));
    await mount();
    await click('Available connectors');
    expect(document.body.textContent).toContain('Unable to load connector presets');
    expect(document.body.textContent).not.toContain('Azure Resource Manager');
    await click('Retry connectors');
    expect(button('Connect Azure Resource Manager').disabled).toBe(false);
  });

  it('requires explicit selection for truncated or ambiguous inventory, excluding revoked and mismatched identities', async () => {
    unified();
    api.existingConnections.mockResolvedValue({ existing_connections: [
      { ...existingDraft, status: 'revoked' }, { ...existingDraft, project_connection_id: 'other-identity', project_principal_id: 'someone-else' },
    ], truncated: true });
    await mount();
    await openUnified();
    expect(document.body.textContent).toContain('This list is incomplete');
    expect(button('Continue').disabled).toBe(true);
    await act(async () => (field('Foundry connection') as HTMLButtonElement).click());
    expect([...document.querySelectorAll('[role="option"]')].map(item => item.textContent)).toEqual(['Create new connection']);
    await act(async () => document.querySelector<HTMLElement>('[role="option"]')!.click());
    expect(button('Continue').disabled).toBe(false);
    expect(api.connectReviewed).not.toHaveBeenCalled();
  });

  it('lets users select an existing approved or untracked connection without another portal step', async () => {
    unified();
    api.existingConnections.mockResolvedValue({ existing_connections: [
      { ...existingDraft, status: 'approved', publication_revision: 'current-approved' },
      { ...existingDraft, project_connection_id: 'untracked', name: 'Portal ARM', status: 'untracked', publication_revision: null },
    ], truncated: false });
    await mount();
    await openUnified();
    expect(button('Continue').disabled).toBe(true);
    await select('Foundry connection', 'My existing ARM (approved)');
    await click('Continue'); await click('Continue'); await click('Continue');
    await act(async () => checkbox('I acknowledge MCP discovery and cost access are not tested').click());
    await click('Connect');
    expect(api.connectReviewed).toHaveBeenCalledWith(expect.objectContaining({ project_connection_id: 'user-created-arm', expected_revision: 'current-approved' }), expect.any(String));
    expect(api.approveConnection).not.toHaveBeenCalled();
  });

  it('ignores delayed setup lookup after close/reopen and restores trigger focus', async () => {
    unified();
    let resolve!: (value: unknown) => void;
    api.existingConnections.mockReturnValueOnce(new Promise(done => { resolve = done; }));
    await mount();
    await openUnified();
    await click('Close setup');
    expect(document.activeElement).toBe(button('Connect Azure Resource Manager'));
    await click('Connect Azure Resource Manager');
    await input('Display name', 'Fresh intent');
    await act(async () => resolve({ existing_connections: [], truncated: true }));
    expect((field('Display name') as HTMLInputElement).value).toBe('Fresh intent');
    expect(field('Foundry connection').textContent).toContain('My existing ARM');
    expect(document.body.textContent).not.toContain('This list is incomplete');
  });

  it('ignores an abandoned compound response when a new setup opens', async () => {
    unified();
    let resolve!: (value: unknown) => void;
    api.connectReviewed.mockReturnValueOnce(new Promise(done => { resolve = done; }));
    await mount();
    await reviewUnified();
    await click('Connect');
    await click('Close setup');
    await click('Abandon and close');
    await click('Connect Azure Resource Manager');
    await input('Display name', 'Fresh setup');
    await act(async () => resolve(completed));
    expect((field('Display name') as HTMLInputElement).value).toBe('Fresh setup');
    expect(document.body.textContent).not.toContain('Ready for your next chat request');
    expect(api.foundryConnections).not.toHaveBeenCalled();
  });

  it.each([true, false])('never creates a Foundry connection for Learn; already enabled=%s', async enabled => {
    unified();
    await mount();
    api.list.mockResolvedValue({ builtin: [{ ...localServer, builtin: true, key: 'learn', name: 'Microsoft Learn', enabled, auth_mode: 'none' }], custom: [] });
    await click('Refresh');
    await click('Available connectors');
    if (enabled) {
      expect(document.querySelectorAll('.mcp-connector')[1]?.textContent).not.toContain('Connect');
      await click('View connection Microsoft Learn');
      await expectRowFocus('learn');
    } else {
      await click('Connect Microsoft Learn');
      await click('Enable Microsoft Learn');
      expect(api.toggle).toHaveBeenCalledExactlyOnceWith('learn', true);
    }
    expect(api.connectReviewed).not.toHaveBeenCalled();
    expect(api.managedIdentities).not.toHaveBeenCalled();
    expect(api.setupConnection).not.toHaveBeenCalled();
  });

  it.each([true, false])('views the canonical Toolbox Learn source without connecting; enabled=%s', async enabled => {
    unified();
    api.connectors.mockResolvedValue({ connectors: [{ ...learnConnector, builtin_key: null }] });
    await mount();
    api.list.mockResolvedValue({ builtin: [{ ...localServer, builtin: true, key: 'toolbox-source:microsoft_learn',
      name: 'Microsoft Learn (Toolbox source)', enabled, auth_mode: 'none' }], custom: [] });
    await click('Refresh');
    await click('Available connectors');
    expect(document.querySelector('.mcp-connector')?.textContent).not.toContain('Connect');
    expect(document.body.textContent).toContain('Managed by Toolbox');
    expect(document.body.textContent).toContain(enabled ? 'Enabled via Toolbox' : 'Disabled via Toolbox');
    await click('View source Microsoft Learn');
    await expectRowFocus('toolbox-source:microsoft_learn');
    expect(api.add).not.toHaveBeenCalled();
    expect(api.toggle).not.toHaveBeenCalled();
  });

  it('shows an absent built-in as unavailable without offering Connect', async () => {
    unified();
    api.connectors.mockResolvedValue({ connectors: [{ ...learnConnector, builtin_key: null, already_added: true }] });
    await mount(); await click('Available connectors');
    expect(document.querySelector('.mcp-connector')?.textContent).toContain('Unavailable');
    expect(document.querySelector('.mcp-connector')?.querySelector('button')).toBeNull();
    expectNoRegistrationWrites();
  });

  it('does not claim Toolbox Learn is enabled when its shared endpoint is disabled', async () => {
    unified();
    api.connectors.mockResolvedValue({ connectors: [{ ...learnConnector, builtin_key: null }] });
    await mount();
    api.list.mockResolvedValue({ builtin: [
      { ...localServer, builtin: true, key: 'toolbox-source:microsoft_learn', enabled: true },
      { ...localServer, builtin: true, key: 'foundry_toolbox', enabled: false },
    ], custom: [] });
    await click('Refresh'); await click('Available connectors');
    expect(document.querySelector('.mcp-connector')?.textContent).toContain('Disabled via Toolbox');
    expect(document.querySelector('.mcp-connector')?.textContent).not.toContain('Enabled via Toolbox');
    expect(document.querySelector('.mcp-connector')?.textContent).not.toContain('Connect');
    expectNoRegistrationWrites();
  });

  it('does not treat a similarly named ARM built-in as a native preset registration', async () => {
    unified(); await mount();
    api.list.mockResolvedValue({ builtin: [{ ...registeredArm, builtin: true, key: 'azure_resource_manager', execution_mode: 'local' }], custom: [] });
    await click('Refresh'); await openUnified();
    expect(button('Continue').disabled).toBe(false);
    expectNoRegistrationWrites();
  });

  it('reviews a returned owner conflict without requiring an HTTP rejection', async () => {
    unified();
    api.connectReviewed.mockResolvedValueOnce({ ...completed, stage: 'resolve', status: 'failed',
      server_key: registeredArm.key, error: { code: 'owner_tools_conflict', retryable: false, outcome_unknown: false } });
    await mount(); await reviewUnified(); await click('Connect');
    expect(document.querySelector('[role="dialog"]')?.textContent).toContain('different tool selection');
    expect(document.querySelector('[role="dialog"]')?.textContent).toContain('Project policy: Pending');
    expect([...document.querySelectorAll('button')].some(item => item.textContent === 'Retry Connect')).toBe(false);
    expect(api.list).toHaveBeenCalledTimes(2);
    expect(api.connectReviewed).toHaveBeenCalledOnce();
  });

  it.each(['owner_tools_conflict', 'owner_registration_disabled', 'stale_owner_configuration', 'duplicate_owner_registration'])('reviews %s at resolve without claiming policy writes or retrying', async code => {
    unified();
    const duplicate = code === 'duplicate_owner_registration';
    api.connectReviewed.mockRejectedValueOnce({ response: { status: 409, data: {
      ...completed, stage: 'resolve', status: 'failed', server_key: duplicate ? null : registeredArm.key,
      next_request_ready: false, error: { code, retryable: false, outcome_unknown: false },
    } } });
    await mount(); await reviewUnified();
    api.list.mockResolvedValue({ builtin: [], custom: duplicate ? [registeredArm, { ...registeredArm, key: 'duplicate-arm' }] : [registeredArm] });
    await click('Connect');
    const dialog = document.querySelector('[role="dialog"]')!;
    expect(dialog.textContent).toContain('Delegated authorization: Complete');
    expect(dialog.textContent).toContain('Foundry connection: Requires review');
    expect(dialog.textContent).toContain('Project policy: Pending');
    expect(dialog.textContent).toContain('Reviewed tools: Pending');
    expect(dialog.textContent).not.toContain('delegated Azure permissions');
    expect([...dialog.querySelectorAll('button')].some(item => item.textContent === 'Retry Connect')).toBe(false);
    expect(api.list).toHaveBeenCalledTimes(2);
    expect(api.foundryConnections).toHaveBeenCalledOnce();
    await click(duplicate ? 'Your connections' : 'View existing connection');
    if (!duplicate) await expectRowFocus(registeredArm.key);
    expect(api.connectReviewed).toHaveBeenCalledOnce();
    expect(api.update).not.toHaveBeenCalled();
    expect(api.toggle).not.toHaveBeenCalled();
    expect(api.add).not.toHaveBeenCalled();
  });

  it('keeps nonadmin catalog setup closed while preserving local and approved-choice workflows', async () => {
    api.connectors.mockResolvedValue({ connectors: [armConnector] });
    await mount([localServer]);
    await click('Available connectors');
    expect(button('Connect Azure Resource Manager').disabled).toBe(true);
    await click('Your connections');
    await click('Edit');
    expect((field('Name') as HTMLInputElement).value).toBe('Existing local');
    expect(api.managedIdentities).not.toHaveBeenCalled();
    expect(api.existingConnections).not.toHaveBeenCalled();
  });

  it('does not claim readiness when complete operation is not ready for the next request', async () => {
    unified();
    api.connectReviewed.mockResolvedValue({ ...completed, next_request_ready: false });
    await mount();
    await reviewUnified();
    await click('Connect');
    expect(document.body.textContent).toContain('Not yet ready for the next chat request');
    expect(document.body.textContent).not.toContain('Ready for your next chat request.');
  });
});