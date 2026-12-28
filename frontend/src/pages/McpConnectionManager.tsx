import { useEffect, useRef, useState } from 'react';
import type { AxiosError } from 'axios';
import {
  Badge, Button, Checkbox, Combobox, Dialog, DialogActions, DialogBody, DialogContent,
  DialogSurface, DialogTitle, Dropdown, Field, Input, MessageBar, MessageBarBody, Option,
} from '@fluentui/react-components';
import { Add24Regular, Checkmark24Regular, Delete24Regular, PlugConnected24Regular } from '@fluentui/react-icons';
import { mcpServersApi, REVIEWED_ARM_TOOLS, type ConnectionRecord, type ConnectionSetup, type ManagedConnection, type McpTestResult, type ProjectManagedIdentity, type McpConnector, type ExistingMcpConnection, type McpConnectIntent, type McpConnectOperation, type McpServer } from '../api/platformApi';

const operationStages = [
  ['authorize', 'Delegated authorization'], ['resolve', 'Foundry connection'],
  ['verify_metadata', 'Connection metadata'], ['publish_remote', 'Project policy'],
  ['save_policy', 'Reviewed tools'], ['save_owner_row', 'Your Haris list'],
] as const;

function operationError(error: unknown): McpConnectOperation | null {
  const data = (error as { response?: { data?: unknown } })?.response?.data;
  if (!data || typeof data !== 'object') return null;
  const result = data as McpConnectOperation;
  return ['failed', 'partial'].includes(result.status) && operationStages.some(([stage]) => stage === result.stage)
    && typeof result.operation_id === 'string' && typeof result.error?.code === 'string'
    && typeof result.error.retryable === 'boolean' && typeof result.error.outcome_unknown === 'boolean' ? result : null;
}

const ownerReviewCodes = ['owner_tools_conflict', 'owner_registration_disabled', 'stale_owner_configuration', 'duplicate_owner_registration'];

function operationFailureMessage(result: McpConnectOperation) {
  const code = result.error?.code;
  if (code === 'owner_tools_conflict') return 'This connection already has a different tool selection in Haris. Existing settings were not changed. Open the existing connection to review or edit its tools. (owner_tools_conflict)';
  if (code === 'owner_registration_disabled') return 'This connection is disabled in Haris. It was not automatically enabled. Open the existing connection to review its settings. (owner_registration_disabled)';
  if (code === 'stale_owner_configuration') return 'The existing Haris registration differs from this setup. Existing settings were not changed. Open the existing connection to review its settings. (stale_owner_configuration)';
  if (code === 'duplicate_owner_registration') return 'Multiple Haris registrations match this connection. Existing settings were not changed. Review your connections; no registration has been selected. (duplicate_owner_registration)';
  if (result.stage === 'authorize' || ['authorization_denied', 'authorization_required', 'authentication_required', 'permission_denied'].includes(code ?? '')) {
    return 'Connect stopped. Review delegated Azure permissions, Entra consent and project configuration before trying again.';
  }
  if (result.stage === 'save_owner_row' && ['storage_unavailable', 'owner_save_failed'].includes(code ?? '')) {
    return `Azure connection and policy stages completed, but saving to your Haris list could not be confirmed.${result.error?.outcome_unknown ? ' The connection may already appear in your list.' : ''} ${result.error?.retryable ? 'Retry Connect resends the same reviewed request.' : 'Review your connections before starting again.'} (${code})`;
  }
  return `Connect could not finish at ${operationStages.find(([stage]) => stage === result.stage)?.[1] ?? 'the current stage'}. Review existing connections and report the operation ID if you need help.`;
}

function ArmAccessNote({ identityName, principalId }: { identityName: string; principalId: string }) {
  return <MessageBar intent="info" className="mcp-access-note"><MessageBarBody>
    <div>ARM tools run as <strong>{identityName}</strong>, not as you. It needs <strong>Cost Management Reader</strong> on each subscription Haris queries, otherwise tools return RBACAccessDenied.</div>
    <div>Haris deployments grant this on their own subscription. For another subscription, an Owner or User Access Administrator can run:</div>
    <code>{`az role assignment create --assignee-object-id ${principalId} --assignee-principal-type ServicePrincipal --role "Cost Management Reader" --scope /subscriptions/<subscription-id>`}</code>
    <div>Setup does not grant roles.</div>
  </MessageBarBody></MessageBar>;
}

export function UnifiedMcpSetup({ connector, registeredServers = [], onClose, onComplete, onView }: {
  connector: McpConnector;
  registeredServers?: McpServer[];
  onClose: () => void;
  onComplete: (operation: McpConnectOperation) => Promise<void>;
  onView: (key: string | null) => void;
}) {
  const [step, setStep] = useState(0);
  const [name, setName] = useState(connector.name);
  const [identities, setIdentities] = useState<ProjectManagedIdentity[]>([]);
  const [identityId, setIdentityId] = useState('');
  const [query, setQuery] = useState('');
  const [existing, setExisting] = useState<ExistingMcpConnection[]>([]);
  const [choice, setChoice] = useState('');
  const [truncated, setTruncated] = useState(false);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [readRevision, setReadRevision] = useState(0);
  const [tools, setTools] = useState(() => [...new Set(connector.default_tools.filter(tool => connector.reviewed_tool_cap.includes(tool)))]);
  const [acknowledged, setAcknowledged] = useState(false);
  const [busy, setBusy] = useState(false);
  const [operation, setOperation] = useState<McpConnectOperation | null>(null);
  const [transportUnknown, setTransportUnknown] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [refreshError, setRefreshError] = useState(false);
  const [confirmClose, setConfirmClose] = useState(false);
  const intent = useRef<{ body: McpConnectIntent; key: string } | null>(null);
  const inFlight = useRef(false);
  const generation = useRef(0);
  const heading = useRef<HTMLHeadingElement>(null);
  const identity = identities.find(item => item.id === identityId);
  const candidates = existing.filter(item => item.preset_id === connector.id && item.endpoint === connector.endpoint
    && item.auth_type === 'ProjectManagedIdentity' && item.audience === connector.audience
    && item.project_principal_id === identity?.principal_id && item.metadata_status === 'verified' && item.status !== 'revoked');
  const selected = candidates.find(item => item.project_connection_id === choice);
  const registrations = selected ? registeredServers.filter(server => server.execution_mode === 'foundry'
    && server.url === connector.endpoint && server.project_connection_id === selected.project_connection_id) : [];
  const registered = registrations.length === 1 ? registrations[0] : null;
  const valid = !loading && !loadError && Boolean(identity) && Boolean(name.trim()) && name.trim().length <= 80
    && connector.id === 'arm' && connector.auth_methods.includes('ProjectManagedIdentity')
    && (choice === 'new' || Boolean(selected)) && registrations.length === 0;
  const frozen = intent.current !== null;
  const complete = operation?.status === 'complete';
  const ownerReview = ownerReviewCodes.includes(operation?.error?.code ?? '');
  const canRetry = !ownerReview && (operation?.error?.retryable ?? transportUnknown);

  useEffect(() => {
    const current = ++generation.current;
    setLoading(true);
    setLoadError(null);
    setIdentityId('');
    setChoice('');
    void Promise.allSettled([mcpServersApi.managedIdentities(), mcpServersApi.existingConnections()]).then(results => {
      if (current !== generation.current) return;
      const [identityResult, connectionResult] = results;
      const verified = identityResult.status === 'fulfilled' ? identityResult.value.identities.filter(item =>
        item.identity_type === 'SystemAssigned' && item.id && item.principal_id && item.tenant_id && item.resource_id) : [];
      setIdentities(verified);
      if (!verified.length) {
        setLoadError('Unable to verify the project identity. Review delegated authorization, consent and project configuration, then retry checks.');
      } else if (connectionResult.status === 'rejected') {
        setLoadError('Unable to load existing connections. Review delegated Azure read permissions, then retry checks. No new connection has been selected.');
      }
      if (verified.length === 1) {
        setIdentityId(verified[0].id);
        setQuery(`${verified[0].name} (System assigned)`);
      }
      if (connectionResult.status === 'fulfilled') {
        setExisting(connectionResult.value.existing_connections);
        setTruncated(connectionResult.value.truncated);
      }
      setLoading(false);
    });
    return () => { generation.current += 1; };
  }, [readRevision]);

  useEffect(() => {
    if (loading || loadError || frozen) return;
    const matches = existing.filter(item => item.preset_id === connector.id && item.endpoint === connector.endpoint
      && item.audience === connector.audience && item.auth_type === 'ProjectManagedIdentity'
      && item.project_principal_id === identity?.principal_id && item.metadata_status === 'verified' && item.status !== 'revoked');
    setChoice(matches.length === 1 ? matches[0].project_connection_id : matches.length === 0 && !truncated && identity ? 'new' : '');
  }, [existing, identity, loading, loadError, connector, truncated, frozen]);

  useEffect(() => { heading.current?.focus(); }, [step, complete]);

  function close() {
    if (frozen && !complete) setConfirmClose(true);
    else onClose();
  }
  async function refresh(result: McpConnectOperation, current: number) {
    try {
      await onComplete(result);
      if (current === generation.current) setRefreshError(false);
    } catch {
      if (current === generation.current) setRefreshError(true);
    }
  }
  async function connect() {
    if (inFlight.current || complete || (!intent.current && (!valid || !acknowledged || !tools.length))) return;
    if (intent.current && !canRetry) return;
    if (!intent.current) {
      intent.current = { key: crypto.randomUUID(), body: {
        preset_id: 'arm', name: name.trim(), auth_type: 'ProjectManagedIdentity',
        project_connection_id: selected?.project_connection_id ?? null,
        allowed_tools: [...new Set(tools)], expected_revision: selected?.publication_revision ?? null,
        acknowledge_unverified: true,
      } };
    }
    const current = generation.current;
    inFlight.current = true;
    setBusy(true);
    setError(null);
    setTransportUnknown(false);
    try {
      const result = await mcpServersApi.connectReviewed(intent.current.body, intent.current.key);
      if (current !== generation.current) return;
      setOperation(result);
      if (result.status !== 'complete') setError(operationFailureMessage(result));
      if (result.status === 'complete' || ownerReviewCodes.includes(result.error?.code ?? '')) await refresh(result, current);
    } catch (failure) {
      if (current !== generation.current) return;
      const result = operationError(failure);
      const unknown = !result && !(failure as AxiosError)?.response?.status;
      setOperation(result);
      setTransportUnknown(unknown);
      setError(result ? operationFailureMessage(result)
        : unknown ? 'Connect could not be confirmed. The write outcome is unknown; no rollback is confirmed. Retry Connect to resend the exact reviewed intent, or review existing connections before starting a new intent.'
        : 'Connect could not be confirmed. Request validation or network failure; no rollback is confirmed. Close setup and review existing connections before starting a new intent.');
      if (result && ownerReviewCodes.includes(result.error?.code ?? '')) await refresh(result, current);
    } finally {
      if (current === generation.current) { inFlight.current = false; setBusy(false); }
    }
  }

  const failedIndex = operationStages.findIndex(([stage]) => stage === operation?.stage);
  return <Dialog open onOpenChange={(_, data) => { if (!data.open) close(); }}>
    <DialogSurface className="mcp-setup">
      <DialogBody>
        <DialogTitle>Connect {connector.name}</DialogTitle>
        <DialogContent className="mcp-setup__content">
          <ol className="mcp-steps" aria-label="Connection setup progress">
            {['Configure', 'Test', 'Select tools', 'Connect'].map((label, index) => <li key={label} aria-current={index === step ? 'step' : undefined}>
              <span>{index < step ? <Checkmark24Regular aria-label="Complete" /> : index + 1}</span>{label}
            </li>)}
          </ol>
          <h2 tabIndex={-1} ref={heading}>{complete ? 'Added to Haris' : ['Configure connection', 'Review checks', 'Select tools', 'Review and connect'][step]}</h2>
          {loadError && <MessageBar intent="error"><MessageBarBody>{loadError}</MessageBarBody></MessageBar>}
          {loadError && <Button onClick={() => setReadRevision(value => value + 1)}>Retry checks</Button>}
          {step === 0 && <>
            <Field label="Display name" required><Input value={name} maxLength={80} disabled={frozen} onChange={(_, data) => setName(data.value)} /></Field>
            <Field label="Authentication"><Dropdown value="Managed identity" selectedOptions={['ProjectManagedIdentity']} disabled={frozen}>
              {connector.auth_methods.includes('ProjectManagedIdentity') && <Option value="ProjectManagedIdentity">Managed identity</Option>}
            </Dropdown></Field>
            <Field label="Project managed identity" required>
              <Combobox value={query} selectedOptions={identityId ? [identityId] : []} disabled={loading || Boolean(loadError) || frozen}
                placeholder="Search verified identities" onChange={event => { setQuery(event.target.value); setIdentityId(''); }}
                onOptionSelect={(_, data) => {
                  const chosen = identities.find(item => item.id === data.optionValue);
                  setIdentityId(chosen?.id ?? ''); setQuery(chosen ? `${chosen.name} (System assigned)` : '');
                }}>
                {identities.filter(item => `${item.name} ${item.principal_id} System assigned`.toLowerCase().includes(query.toLowerCase().replace(' (system assigned)', ''))).map(item =>
                  <Option key={item.id} value={item.id} text={`${item.name} (System assigned)`}>{`${item.name} (System assigned) - ${item.principal_id}`}</Option>)}
              </Combobox>
            </Field>
            <Field label="Foundry connection" required><Dropdown value={choice === 'new' ? 'Create new connection' : selected ? `${selected.name} (${selected.status})` : ''}
              placeholder={loading ? 'Loading existing connections' : 'Choose a connection'} selectedOptions={choice ? [choice] : []}
              disabled={loading || Boolean(loadError) || !identity || frozen} onOptionSelect={(_, data) => setChoice(data.optionValue ?? '')}>
              <Option value="new">Create new connection</Option>
              {candidates.map(item => <Option key={item.project_connection_id} value={item.project_connection_id}>{`${item.name} (${item.status})`}</Option>)}
            </Dropdown></Field>
            {registrations.length > 0 && <MessageBar intent="warning"><MessageBarBody>
              {registered ? <><Badge appearance="outline">{registered.enabled ? 'Already added to Haris' : 'Disabled'}</Badge>
                <div>{registered.enabled ? 'Already added to Haris' : 'Already registered in Haris, but disabled'} with {registered.allowed_tools?.length ?? 0} selected tools. Open the existing connection to review or change its settings. Existing settings will not be changed by this setup.</div>
              </> : 'Multiple Haris registrations match this Foundry connection. Review your connections before continuing; no registration has been selected or changed.'}
            </MessageBarBody></MessageBar>}
            {truncated && <MessageBar><MessageBarBody>More connections may exist. This list is incomplete; absence does not mean no matching connection exists. Retry checks after narrowing the project inventory with your administrator.</MessageBarBody></MessageBar>}
            {existing.some(item => item.status === 'revoked') && <div>Revoked connections cannot be reused. Review them in Advanced.</div>}
            {existing.some(item => item.project_principal_id !== identity?.principal_id) && <div>Connections with a different project identity are not selectable.</div>}
            <details><summary>Advanced</summary><dl><dt>Endpoint</dt><dd>{connector.endpoint}</dd><dt>Resource audience (from preset)</dt><dd>{connector.audience || 'Not applicable'}</dd><dt>Audience provenance</dt><dd>
              {connector.audience_provenance && /^https:\/\//.test(connector.audience_provenance) ? <a href={connector.audience_provenance} target="_blank" rel="noreferrer">Preset source</a> : connector.audience_provenance || 'Not provided'}
            </dd></dl></details>
          </>}
          {step === 1 && <>
            <Badge color="success" appearance="tint">{selected ? 'Configuration verified' : 'Preset validated'}</Badge>
            <div>Verified project identity: {identity?.name} (System assigned)</div>
            <div>{selected ? 'Azure connection metadata and project identity match. This check is metadata only.' : 'Server-provided preset and project identity loaded. No Foundry connection has been created or tested.'}</div>
            <Badge appearance="outline">MCP discovery: Not tested</Badge>
            <Badge appearance="outline">Cost access: Not tested</Badge>
            {connector.id === 'arm' && identity && <ArmAccessNote identityName={identity.name} principalId={identity.principal_id} />}
          </>}
          {step === 2 && <fieldset disabled={frozen}><legend>Reviewed tools ({tools.length} selected)</legend>
            {connector.reviewed_tool_cap.map(tool => <Checkbox key={tool} label={tool} checked={tools.includes(tool)} onChange={(_, data) =>
              setTools(current => data.checked ? [...new Set([...current, tool])] : current.filter(item => item !== tool))} />)}
          </fieldset>}
          {step === 3 && <>
            {!complete && <>
              <div><strong>{name.trim()}</strong> · Foundry · {identity?.name} (System assigned)</div>
              <div>{choice === 'new' ? 'Creates a Foundry connection' : `Reuses ${selected?.name}`} under your delegated identity, publishes the reviewed project policy when needed, and adds the connection to your Haris list. Existing approved policy is not republished. Standard tool-call approvals remain unchanged.</div>
              <div>Selected tools: {tools.join(', ')}</div>
              <Checkbox label="I acknowledge MCP discovery and cost access are not tested" checked={acknowledged} disabled={frozen} onChange={(_, data) => setAcknowledged(data.checked === true)} />
            </>}
            {error && <MessageBar intent="error"><MessageBarBody>{error}</MessageBarBody></MessageBar>}
            {operation && <div role="status" className="mcp-operation">
              {operationStages.map(([stage, label], index) => <div key={stage}>{label}: {complete || index < failedIndex ? 'Complete' : index === failedIndex ? ownerReview ? 'Requires review' : 'Stopped' : 'Pending'}</div>)}
              <div>Operation: {operation.operation_id}</div>
              {operation.project_connection_id && <div>Foundry connection: {operation.project_connection_id}</div>}
              {operation.error && <div>{operation.error.outcome_unknown ? operation.stage === 'save_owner_row' ? 'Haris save outcome is unknown. Completed Azure stages remain saved.' : 'Azure write outcome is unknown. Nothing has been rolled back.' : 'Completed stages remain saved; no rollback is promised.'}</div>}
            </div>}
            {complete && <>
              <Badge color="success" appearance="tint">Added to Haris</Badge>
              <div>{operation.next_request_ready ? 'Ready for your next chat request.' : 'Not yet ready for the next chat request. Review project policy and connection availability.'}</div>
              <Badge appearance="outline">{operation.discovery_status === 'verified' ? 'MCP discovery: Verified' : operation.discovery_status === 'failed' ? 'MCP discovery: Failed' : 'MCP discovery: Not tested'}</Badge>
              <Badge appearance="outline">Cost access: Not tested</Badge>
              {connector.id === 'arm' && identity && <ArmAccessNote identityName={identity.name} principalId={identity.principal_id} />}
              {refreshError && <><MessageBar intent="error"><MessageBarBody>Connected, but lists could not be refreshed. Retry refresh without reconnecting.</MessageBarBody></MessageBar>
                <Button disabled={busy} onClick={() => void refresh(operation, generation.current)}>Retry refresh</Button></>}
            </>}
            {!complete && refreshError && <MessageBar intent="warning"><MessageBarBody>Your connections could not be refreshed. Close setup and refresh your list before starting again.</MessageBarBody></MessageBar>}
            {!complete && frozen && !canRetry && <div>Retry is unavailable for this outcome. Review existing connections before starting again.</div>}
          </>}
          {confirmClose && <MessageBar intent="warning"><MessageBarBody>Leaving abandons this reviewed intent. Azure changes may already exist. Review existing connections before starting again; closing does not undo changes.
            <Button onClick={onClose}>Abandon and close</Button><Button onClick={() => setConfirmClose(false)}>Keep setup</Button>
          </MessageBarBody></MessageBar>}
        </DialogContent>
        <DialogActions fluid>
          <Button onClick={close}>Close setup</Button>
          {!frozen && registrations.length > 0 && <Button appearance="primary" onClick={() => onView(registered?.key ?? null)}>{registered ? 'View existing connection' : 'Your connections'}</Button>}
          {ownerReview && operation && <Button appearance="primary" icon={<PlugConnected24Regular />} onClick={() => onView(operation.server_key)}>{operation.server_key ? 'View existing connection' : 'Your connections'}</Button>}
          {step > 0 && !frozen && <Button onClick={() => setStep(value => value - 1)}>Back</Button>}
          {step < 3 && <Button appearance="primary" disabled={!valid || (step === 2 && !tools.length)} onClick={() => setStep(value => value + 1)}>Continue</Button>}
          {step === 3 && !complete && !ownerReview && <Button appearance="primary" disabled={busy || (!frozen && (!valid || !acknowledged || !tools.length)) || (frozen && !canRetry)} onClick={() => void connect()}>
            {busy ? 'Connecting...' : frozen ? 'Retry Connect' : 'Connect'}
          </Button>}
          {complete && <Button appearance="primary" onClick={() => onView(operation.server_key)}>View connection</Button>}
        </DialogActions>
      </DialogBody>
    </DialogSurface>
  </Dialog>;
}

const ARM = 'https://mcp.management.azure.com/';
const LEARN = 'https://learn.microsoft.com/api/mcp';
const LEARN_TOOLS = ['microsoft_docs_search', 'microsoft_docs_fetch', 'microsoft_code_sample_search'];
const initialSetup = (): ConnectionSetup => ({
  name: '', url: ARM, audience: '', auth_type: 'ProjectManagedIdentity',
  allowed_tools: ['query_costs', 'forecast_costs', 'list_dimensions'],
  headers: { 'x-mcp-toolset': 'CostManagement' },
});
const statusLabels: Record<string, string> = {
  configuration_validated: 'Configuration valid; discovery unverified. Execution remains unverified.',
  approval_required: 'Discovery requires approval; no tool approval was submitted.',
  authorization_required: 'Delegated authorization required. Review Entra consent and Azure project permissions.',
  target_mismatch: 'Connection target changed. Reimport matching metadata before approval.',
  tool_mismatch: 'Tools do not match the reviewed cap. Review the connection before approval.',
  timeout: 'Connection verification timed out. Retry Verify connection.',
  failed: 'Connection verification failed. Review delegated authorization, consent and project metadata, then retry.',
};

function validAudience(value: string) {
  try {
    const url = new URL(value);
    return value.length <= 256 && !/\s/.test(value) && /^(https|api):\/\//.test(value)
      && Boolean(url.hostname) && !url.username && !url.password && !url.search && !url.hash
      && !url.port && !value.endsWith('/.default');
  } catch { return false; }
}

export default function McpConnectionManager({ creationEnabled, onClose, onPolicyChanged }: {
  creationEnabled: boolean;
  onClose: () => void;
  onPolicyChanged: () => Promise<void>;
}) {
  const [records, setRecords] = useState<ManagedConnection[]>([]);
  const [selected, setSelected] = useState<ManagedConnection | null>(null);
  const [setup, setSetup] = useState(initialSetup);
  const [mode, setMode] = useState<'create' | 'import'>('create');
  const [tools, setTools] = useState<string[]>([]);
  const [result, setResult] = useState<McpTestResult | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(true);
  const [confirmRevoke, setConfirmRevoke] = useState(false);
  const [acknowledged, setAcknowledged] = useState(false);
  const [identities, setIdentities] = useState<ProjectManagedIdentity[]>([]);
  const [identityId, setIdentityId] = useState<string | null>(null);
  const [identityQuery, setIdentityQuery] = useState('');
  const [identityLoading, setIdentityLoading] = useState(creationEnabled);
  const [identityError, setIdentityError] = useState<string | null>(null);
  const generation = useRef(0);
  const record: ConnectionRecord | null = selected && 'url' in selected ? selected : null;
  const identity = identities.find(item => item.id === identityId);
  const identityMismatch = Boolean(record && identity && record.project_principal_id !== identity.principal_id);
  const identityReady = Boolean(identity && !identityMismatch && !identityLoading);
  const visibleIdentities = identities.filter(item => `${item.name} System assigned ${item.principal_id}`.toLowerCase().includes(identityQuery.toLowerCase()));
  const reviewed = setup.url === ARM ? REVIEWED_ARM_TOOLS : LEARN_TOOLS;
  const discovered = result?.ok === true && result.connected === true && result.status === 'discovered'
    && Array.isArray(result.tools) && result.tools.length > 0;
  const actualTools = discovered ? record?.allowed_tools.filter(tool => result.tools!.includes(tool) &&
    (record.url === ARM ? REVIEWED_ARM_TOOLS : record.url === LEARN ? LEARN_TOOLS : []).includes(tool)) || [] : [];
  const configurationValidated = result?.status === 'configuration_validated' && result.connected === false;
  const metadataVerified = configurationValidated && result.ok === false && result.metadata_verified === true
    && result.verification_scope === 'metadata';
  const publishableTools = discovered ? actualTools : configurationValidated && record
    ? record.allowed_tools.filter(tool => (record.url === ARM ? REVIEWED_ARM_TOOLS : record.url === LEARN ? LEARN_TOOLS : []).includes(tool)) : [];
  const canPublish = identityReady && (discovered || (configurationValidated && acknowledged)) && tools.length > 0
    && tools.every(tool => publishableTools.includes(tool));
  const maxNameLength = mode === 'create' ? 80 : 100;
  const validName = /^[A-Za-z0-9][A-Za-z0-9_-]*$/.test(setup.name) && setup.name.length <= maxNameLength;
  const valid = identityReady && validName
    && validAudience(setup.audience) && setup.allowed_tools.length > 0;

  useEffect(() => {
    let active = true;
    void mcpServersApi.adminConnections().then(data => {
      if (active) setRecords(data.connections);
    }).catch(() => {
      if (active) setError('Unable to load tracked connections. Review delegated authorization, consent and project configuration, then reopen setup.');
    }).finally(() => { if (active) setLoading(false); });
    return () => { active = false; generation.current += 1; };
  }, []);

  useEffect(() => {
    let active = true;
    setIdentities([]);
    setIdentityId(null);
    setIdentityQuery('');
    setIdentityError(null);
    setIdentityLoading(creationEnabled);
    if (creationEnabled) {
      void mcpServersApi.managedIdentities().then(data => {
        if (!active) return;
        const verified = data.identities.length === 1 && data.identities[0].identity_type === 'SystemAssigned'
          && data.identities[0].id === data.identities[0].principal_id ? data.identities : [];
        setIdentities(verified);
        if (verified.length) {
          setIdentityId(verified[0].id);
          setIdentityQuery(`${verified[0].name} (System assigned)`);
        } else setIdentityError('No verified project identity available. Review the pinned project system-assigned identity, then reopen setup.');
      }).catch(() => {
        if (active) setIdentityError('Unable to verify the project identity. Review delegated authorization, consent and project configuration, then reopen setup.');
      }).finally(() => { if (active) setIdentityLoading(false); });
    }
    return () => { active = false; generation.current += 1; };
  }, [creationEnabled]);

  function invalidate() {
    generation.current += 1;
    setResult(null);
    setError(null);
    setBusy(false);
    setConfirmRevoke(false);
    setAcknowledged(false);
  }
  function choose(connection: ManagedConnection | null) {
    invalidate();
    setMode('create');
    setSelected(connection);
    setTools(connection && 'allowed_tools' in connection ? connection.allowed_tools : []);
    setSetup(connection && 'url' in connection ? connection : initialSetup());
  }
  function change(changes: Partial<ConnectionSetup>) {
    invalidate();
    setSetup(current => ({ ...current, ...changes }));
  }
  function store(connection: ManagedConnection) {
    setRecords(current => [...current.filter(item => item.project_connection_id !== connection.project_connection_id), connection]);
    setSelected(connection);
    setTools('allowed_tools' in connection ? connection.allowed_tools : []);
  }
  async function run(action: 'create' | 'import' | 'test' | 'approve' | 'revoke') {
    if ((action === 'create' || action === 'import') && (action !== mode || !valid)) return;
    if (action === 'test' && !identityReady) return;
    if (busy || (action === 'approve' && (!creationEnabled || !canPublish))) return;
    const current = ++generation.current;
    setBusy(true);
    setError(null);
    setAcknowledged(false);
    if (action !== 'approve') setResult(null);
    try {
      if (action === 'create' || action === 'import') {
        const connection = await mcpServersApi.setupConnection(setup, action === 'import');
        if (generation.current === current) store(connection);
      } else if (selected) {
        if (action === 'test') {
          const response = await mcpServersApi.testConnection(selected.project_connection_id);
          if (generation.current === current) {
            setResult(response);
            if (response.status !== 'configuration_validated') {
              setTools(previous => previous.filter(tool => response.tools?.includes(tool)));
            }
          }
        } else {
          const connection = await mcpServersApi.approveConnection(selected.project_connection_id,
            action === 'revoke' ? { approved: false } : { approved: true, allowed_tools: tools });
          if (generation.current !== current) return;
          store(connection);
          setResult(null);
          setConfirmRevoke(false);
          await onPolicyChanged();
        }
      }
    } catch {
      if (generation.current === current) setError('Connection action failed. Review delegated Azure permissions, Entra consent and project configuration. No successful publication or revocation is confirmed; reload before retrying.');
    } finally {
      if (generation.current === current) setBusy(false);
    }
  }
  return (
    <Dialog open onOpenChange={(_, data) => { if (!data.open) onClose(); }}>
      <DialogSurface className="mcp-manager">
        <DialogBody>
          <DialogTitle>Manage connections</DialogTitle>
          <DialogContent className="mcp-manager__content">
            <p className="mcp-manager__intro">Set up Foundry project connections Haris can use as native MCP servers, then publish the tools users may call.</p>
            {error && <MessageBar intent="error"><MessageBarBody>{error}</MessageBarBody></MessageBar>}
            {!creationEnabled && <MessageBar intent="warning"><MessageBarBody>Connection setup unavailable: project configuration required. Azure authorizes each metadata write using your delegated identity.</MessageBarBody></MessageBar>}
            <div className="mcp-manager__picker">
            <Field label="Tracked connection">
              <Dropdown value={selected ? `${selected.project_connection_id} (${selected.status})` : ''} placeholder={loading ? 'Loading tracked connections' : 'New connection'}
                selectedOptions={selected ? [selected.project_connection_id] : []} disabled={loading}
                onOptionSelect={(_, data) => choose(records.find(item => item.project_connection_id === data.optionValue) || null)}>
                {records.map(item => <Option key={item.project_connection_id} value={item.project_connection_id}>{`${item.project_connection_id} (${item.status})`}</Option>)}
              </Dropdown>
            </Field>
            <Button icon={<Add24Regular />} onClick={() => choose(null)} disabled={!creationEnabled}>New connection</Button>
            </div>
            <section className="mcp-manager__section" aria-labelledby="mcp-manager-identity">
            <h3 id="mcp-manager-identity">Identity</h3>
            <div className="mcp-manager__row">
            <Field label="Authentication method">
              <Dropdown value="Managed identity" selectedOptions={['ProjectManagedIdentity']}
                onOptionSelect={() => invalidate()}>
                <Option value="ProjectManagedIdentity">Managed identity</Option>
              </Dropdown>
            </Field>
            <Field label="Managed identity" required validationState={identityError || identityMismatch ? 'error' : 'none'}
              validationMessage={identityError || (identityMismatch ? 'Project managed identity changed. Review and reimport this connection before publication.' : undefined)}>
              <Combobox value={identityQuery} selectedOptions={identityId ? [identityId] : []}
                placeholder={identityLoading ? 'Loading project identity' : 'Select project identity'}
                disabled={!creationEnabled || identityLoading || Boolean(identityError)}
                onChange={event => { invalidate(); setIdentityId(null); setIdentityQuery(event.target.value); }}
                onOptionSelect={(_, data) => {
                  invalidate();
                  const chosen = identities.find(item => item.id === data.optionValue);
                  setIdentityId(chosen?.id || null);
                  setIdentityQuery(chosen ? `${chosen.name} (System assigned)` : '');
                }}>
                {visibleIdentities.map(item => <Option key={item.id} value={item.id} text={`${item.name} (System assigned)`}>
                  <div style={{ minWidth: 0, overflowWrap: 'anywhere' }}><div>{item.name} (System assigned)</div><div>{item.principal_id}</div></div>
                </Option>)}
              </Combobox>
            </Field>
            </div>
            </section>
            {selected ? <>
              <section className="mcp-manager__section" aria-labelledby="mcp-manager-connection">
              <h3 id="mcp-manager-connection">{selected.project_connection_id}</h3>
              <div role="status" className={`mcp-manager__status mcp-manager__status--${selected.status}`}>Status: {selected.status}</div>
              {record ? <>
                <dl className="mcp-manager__details">
                  <dt>Endpoint</dt><dd><code>{record.url}</code></dd>
                  <dt>Identity</dt><dd>Project managed identity</dd>
                  <dt>Project principal ID</dt><dd><code>{record.project_principal_id}</code></dd>
                  <dt>Audience</dt><dd><code>{record.audience}</code></dd>
                  <dt>Reviewed cap</dt><dd><ul className="mcp-facts">{record.allowed_tools.map(tool => <li key={tool}>{tool}</li>)}</ul></dd>
                </dl>
                {selected.status !== 'revoked' && <>
                  <MessageBar intent="info"><MessageBarBody>Verify connection reads Azure metadata only. It does not verify MCP discovery or cost access and does not run a model or tools.</MessageBarBody></MessageBar>
                  <div className="mcp-manager__actions mcp-manager__actions--start"><Button icon={<PlugConnected24Regular />} disabled={busy || !creationEnabled || !identityReady} onClick={() => void run('test')}>Verify connection</Button></div>
                  {result && <MessageBar intent={discovered || metadataVerified ? 'success' : 'warning'}><MessageBarBody>
                    {discovered ? `MCP tools discovered: ${result.tools!.join(', ')}` : metadataVerified ? 'Azure metadata verified' : statusLabels[result.status || 'failed'] || statusLabels.failed}
                  </MessageBarBody></MessageBar>}
                  {result && <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
                    {!discovered && <Badge appearance="tint" color="warning">MCP connection not tested</Badge>}
                    <Badge appearance="tint" color="warning">Cost access not tested</Badge>
                  </div>}
                  {(discovered || configurationValidated) && <fieldset className="mcp-manager__tools"><legend>Tools to publish</legend>
                    {publishableTools.map(tool => <Checkbox key={tool} label={tool} checked={tools.includes(tool)} disabled={busy}
                      onChange={(_, data) => { setAcknowledged(false); setTools(current => data.checked ? [...current, tool] : current.filter(item => item !== tool)); }} />)}
                  </fieldset>}
                  {configurationValidated && <Checkbox label="Discovery and cost access are not verified" checked={acknowledged} disabled={busy}
                    onChange={(_, data) => setAcknowledged(data.checked === true)} />}
                  <MessageBar intent="warning"><MessageBarBody>Publish writes Azure policy metadata using your delegated identity before saving the Haris policy. Azure may deny the write. Publication does not verify downstream access or approve model tool execution.</MessageBarBody></MessageBar>
                </>}
              </> : null}
              {selected.status === 'revoked' && <MessageBar intent="warning"><MessageBarBody>Reimport this connection before testing or approving it again.</MessageBarBody></MessageBar>}
              {confirmRevoke && selected.status !== 'revoked' && <MessageBar intent="warning"><MessageBarBody>Revoke writes Azure policy metadata using your delegated identity before saving the Haris policy. In-flight requests are not stopped atomically. The external connection will not be deleted.</MessageBarBody></MessageBar>}
              <div className="mcp-manager__actions">
              {selected.status === 'revoked' && <Button appearance="primary" disabled={!creationEnabled} onClick={() => {
                const name = selected.project_connection_id;
                choose(null);
                setMode('import');
                setSetup(current => ({ ...current, name }));
              }}>Reimport connection</Button>}
              {selected.status !== 'revoked' && <>
                {!confirmRevoke ? <Button appearance="subtle" icon={<Delete24Regular />} disabled={busy} onClick={() => setConfirmRevoke(true)}>Revoke for users</Button> : <>
                  <Button disabled={busy} onClick={() => setConfirmRevoke(false)}>Keep connection</Button>
                  <Button disabled={busy} onClick={() => void run('revoke')}>Confirm revoke</Button>
                </>}
                {record && !confirmRevoke && <Button appearance="primary" icon={<Checkmark24Regular />} disabled={busy || !creationEnabled || !canPublish}
                  onClick={() => void run('approve')}>Publish reviewed tools</Button>}
              </>}
              </div>
              </section>
            </> : <>
              <section className="mcp-manager__section" aria-labelledby="mcp-manager-endpoint">
              <h3 id="mcp-manager-endpoint">Endpoint</h3>
              <div className="mcp-manager__row">
              <Field label="Setup mode"><Dropdown value={mode === 'create' ? 'Create new' : 'Import existing'} selectedOptions={[mode]}
                onOptionSelect={(_, data) => { invalidate(); setMode(data.optionValue === 'import' ? 'import' : 'create'); }}>
                <Option value="create">Create new</Option><Option value="import">Import existing</Option>
              </Dropdown></Field>
              <Field label="Endpoint preset"><Dropdown value={setup.url === ARM ? 'Azure Resource Manager' : 'Microsoft Learn'} selectedOptions={[setup.url]}
                onOptionSelect={(_, data) => change({ url: data.optionValue!, allowed_tools: data.optionValue === ARM ? initialSetup().allowed_tools : LEARN_TOOLS, headers: data.optionValue === ARM ? initialSetup().headers : {} })}>
                <Option value={ARM}>Azure Resource Manager</Option><Option value={LEARN}>Microsoft Learn</Option>
              </Dropdown></Field>
              </div>
              <code className="mcp-manager__url">{setup.url}</code>
              <div className="mcp-manager__row">
              <Field label="Connection name" required validationMessage={setup.name && !validName ? `Use 1-${maxNameLength} ASCII letters, digits, underscores or hyphens; start with a letter or digit.` : undefined}>
                <Input value={setup.name} maxLength={maxNameLength} onChange={(_, data) => change({ name: data.value })} />
              </Field>
              <Field label="Resource audience" required validationMessage={setup.audience && !validAudience(setup.audience) ? 'Enter an exact https:// or api:// resource URI, without credentials, query, fragment, port or /.default.' : undefined}>
                <Input value={setup.audience} placeholder="api://<resource-id> or https://…" onChange={(_, data) => change({ audience: data.value })} />
              </Field>
              </div>
              </section>
              <section className="mcp-manager__section" aria-labelledby="mcp-manager-tools">
              <h3 id="mcp-manager-tools">Tools <span className="mcp-section__count">{setup.allowed_tools.length} of {reviewed.length}</span></h3>
              <fieldset className="mcp-manager__tools"><legend>Reviewed read tools</legend>
                {reviewed.map(tool => <Checkbox key={tool} label={tool} checked={setup.allowed_tools.includes(tool)}
                  onChange={(_, data) => change({ allowed_tools: data.checked ? [...setup.allowed_tools, tool] : setup.allowed_tools.filter(item => item !== tool) })} />)}
              </fieldset>
              {setup.url === ARM && <Checkbox label="CostManagement toolset" checked={setup.headers['x-mcp-toolset'] === 'CostManagement'}
                onChange={(_, data) => change({ headers: data.checked ? { 'x-mcp-toolset': 'CostManagement' } : {} })} />}
              </section>
              <MessageBar intent="info"><MessageBarBody>Create writes a Foundry connection with Haris draft metadata. Import writes Haris draft metadata to an existing Azure connection. Both use your delegated Azure identity and require Azure write permission. Neither grants identity or RBAC access.</MessageBarBody></MessageBar>
              <div className="mcp-manager__actions">
                <Button appearance={mode === 'import' ? 'primary' : 'secondary'} disabled={busy || loading || !creationEnabled || mode !== 'import' || !valid} onClick={() => void run('import')}>Import connection</Button>
                <Button appearance={mode === 'create' ? 'primary' : 'secondary'} icon={<Add24Regular />} disabled={busy || loading || !creationEnabled || mode !== 'create' || !valid} onClick={() => void run('create')}>Create connection</Button>
              </div>
            </>}
          </DialogContent>
          <DialogActions><Button onClick={onClose}>Close setup</Button></DialogActions>
        </DialogBody>
      </DialogSurface>
    </Dialog>
  );
}