/**
 * The agents section's slice of the local API: the agent list, today's spend,
 * and the wake, pause and resume actions. Every response is validated against
 * the generated schema's shapes before the screen sees it.
 */

import type { components } from './schema';
import { parseAuditLatest, type AuditLatest } from './audit';

/** Every schema the API's OpenAPI document declares. */
type Schemas = components['schemas'];

/** One SME as `GET /agents` lists it. */
export type Agent = Schemas['AgentView'];

/** The answer to `GET /agents`. */
export type AgentList = Schemas['AgentList'];

/** One manifest scope attached to an SME, named for display. */
export type ScopeLabel = Schemas['ScopeLabelView'];

/** One subagent an SME spawned. */
export type Subagent = Schemas['SubagentView'];

/** A chat thread a subagent's launching turn reported to. */
export type SubagentChat = Schemas['ChatLinkView'];

/** A subagent's status folded into the four states the swarm is counted by. */
export type SwarmState = Schemas['SwarmState'];

/** How large the swarm is: SMEs and subagents, subagents by state. */
export type Swarm = Schemas['SwarmView'];

/** The kill switch while it is engaged. */
export type KillSwitch = Schemas['KillSwitchView'];

/** One SME's spend today. */
export type AgentSpend = Schemas['AgentSpend'];

/** The answer to `GET /spend`. */
export type SpendSummary = Schemas['SpendSummary'];

/** The global daily cap and where it comes from. */
export type GlobalCap = Schemas['GlobalCap'];

/** The answer to a pause or resume. */
export type PauseChange = Schemas['PauseChange'];

/** The answer to a wake. */
export type WakeQueued = Schemas['WakeQueued'];

/** What an SME is doing. */
export type AgentStatus = Schemas['SmeStatus'];

/** An action the screen can take on one SME. */
export type AgentAction = 'wake' | 'pause' | 'resume';

/** The subset of `fetch` the client calls, so tests can pass a fake. */
export type FetchLike = (input: string, init: RequestInit) => Promise<Response>;

const STATUSES = [
  'dormant',
  'running',
  'paused',
  'retired',
] as const satisfies readonly AgentStatus[];
const KINDS = [
  'project',
  'initiative',
  'team',
  'workspace',
  'adhoc',
] as const satisfies readonly Agent['kind'][];
const PAUSE_ORIGINS = ['manifest', 'operator'] as const satisfies readonly NonNullable<
  Agent['paused_by']
>[];
const AUTONOMY_LEVELS = [
  'shadow',
  'observe',
  'propose',
  'act',
] as const satisfies readonly Agent['autonomy'][];
const SUBAGENT_STATUSES = [
  'queued',
  'running',
  'verifying',
  'done',
  'unverified',
  'failed',
  'stopped',
] as const satisfies readonly Subagent['status'][];
const SWARM_STATES = [
  'queued',
  'running',
  'finished',
  'failed',
] as const satisfies readonly SwarmState[];
const CAP_SOURCES = [
  'file',
  'environment',
  'unset',
] as const satisfies readonly GlobalCap['source'][];

/** Raised when the API answers with a non-success status or an unexpected body. */
export class AgentsApiError extends Error {
  /** The HTTP status, or undefined when the body did not match the contract. */
  readonly status: number | undefined;

  /**
   * Builds the error.
   *
   * @param message - What went wrong, as the operator should read it.
   * @param status - The HTTP status, if the API answered with a failure.
   */
  constructor(message: string, status?: number) {
    super(message);
    this.name = 'AgentsApiError';
    this.status = status;
  }
}

/** The agents section's endpoints. */
export interface AgentsApi {
  /** Reads `GET /agents`. */
  listAgents: () => Promise<AgentList>;
  /** Reads `GET /spend`. */
  getSpend: () => Promise<SpendSummary>;
  /** Posts `POST /agents/{agentId}/wake`. */
  wake: (agentId: string, note?: string) => Promise<WakeQueued>;
  /** Posts `POST /agents/{agentId}/pause`. */
  pause: (agentId: string) => Promise<PauseChange>;
  /** Posts `POST /agents/{agentId}/resume`. */
  resume: (agentId: string) => Promise<PauseChange>;
  /** Reads `GET /audit/latest`: each agent's most recent recorded action. */
  latestActions: () => Promise<AuditLatest>;
}

/**
 * Whether a value is a plain JSON object.
 *
 * @param value - The value to check.
 * @returns True for a non-null, non-array object.
 */
function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

/**
 * Narrows a value to one of a fixed set of string literals.
 *
 * @param choices - The literals allowed.
 * @param value - The value to check.
 * @param where - The field, for the error message.
 * @returns The matching literal.
 * @throws {@link AgentsApiError} When none matches.
 */
function oneOf<T extends string>(choices: readonly T[], value: unknown, where: string): T {
  const found = choices.find((choice) => choice === value);
  if (found === undefined) {
    throw new AgentsApiError(`${where}: expected one of ${choices.join(', ')}`);
  }
  return found;
}

/**
 * Reads an object field.
 *
 * @param value - The value to check.
 * @param where - The field, for the error message.
 * @returns The object.
 * @throws {@link AgentsApiError} When it is not an object.
 */
function record(value: unknown, where: string): Record<string, unknown> {
  if (!isRecord(value)) {
    throw new AgentsApiError(`${where}: expected an object`);
  }
  return value;
}

/**
 * Reads a string field.
 *
 * @param value - The value to check.
 * @param where - The field, for the error message.
 * @returns The string.
 * @throws {@link AgentsApiError} When it is not a string.
 */
function text(value: unknown, where: string): string {
  if (typeof value !== 'string') {
    throw new AgentsApiError(`${where}: expected a string`);
  }
  return value;
}

/**
 * Reads a nullable string field.
 *
 * @param value - The value to check.
 * @param where - The field, for the error message.
 * @returns The string or null.
 * @throws {@link AgentsApiError} When it is neither.
 */
function optionalText(value: unknown, where: string): string | null {
  return value === null ? null : text(value, where);
}

/**
 * Reads a finite number field.
 *
 * @param value - The value to check.
 * @param where - The field, for the error message.
 * @returns The number.
 * @throws {@link AgentsApiError} When it is not a finite number.
 */
function amount(value: unknown, where: string): number {
  if (typeof value !== 'number' || !Number.isFinite(value)) {
    throw new AgentsApiError(`${where}: expected a number`);
  }
  return value;
}

/**
 * Reads a nullable number field.
 *
 * @param value - The value to check.
 * @param where - The field, for the error message.
 * @returns The number or null.
 * @throws {@link AgentsApiError} When it is neither.
 */
function optionalAmount(value: unknown, where: string): number | null {
  return value === null ? null : amount(value, where);
}

/**
 * Reads a boolean field.
 *
 * @param value - The value to check.
 * @param where - The field, for the error message.
 * @returns The boolean.
 * @throws {@link AgentsApiError} When it is not a boolean.
 */
function flag(value: unknown, where: string): boolean {
  if (typeof value !== 'boolean') {
    throw new AgentsApiError(`${where}: expected a boolean`);
  }
  return value;
}

/**
 * Reads an array of strings.
 *
 * @param value - The value to check.
 * @param where - The field, for the error message.
 * @returns The strings.
 * @throws {@link AgentsApiError} When it is not an array of strings.
 */
function texts(value: unknown, where: string): string[] {
  if (!Array.isArray(value)) {
    throw new AgentsApiError(`${where}: expected an array`);
  }
  const items: readonly unknown[] = value;
  return items.map((item, index) => text(item, `${where}[${index}]`));
}

/**
 * Reads an array, validating each element.
 *
 * @param value - The value to check.
 * @param where - The field, for the error message.
 * @param parse - Validates one element.
 * @returns The elements.
 * @throws {@link AgentsApiError} When it is not an array or an element does not match.
 */
function list<T>(value: unknown, where: string, parse: (item: unknown, where: string) => T): T[] {
  if (!Array.isArray(value)) {
    throw new AgentsApiError(`${where}: expected an array`);
  }
  const items: readonly unknown[] = value;
  return items.map((item, index) => parse(item, `${where}[${index}]`));
}

/**
 * Validates one chat link of a subagent.
 *
 * @param value - One element of a subagent's chats array.
 * @param where - Its position, for the error message.
 * @returns The chat link.
 * @throws {@link AgentsApiError} When the entry does not match.
 */
function parseSubagentChat(value: unknown, where: string): SubagentChat {
  const entry = record(value, where);
  const delegation = entry['delegation_id'];
  return {
    thread_id: text(entry['thread_id'], `${where}.thread_id`),
    turn_id: text(entry['turn_id'], `${where}.turn_id`),
    delegation_id:
      delegation === undefined ? null : optionalText(delegation, `${where}.delegation_id`),
  };
}

/**
 * Validates one subagent entry.
 *
 * @param value - One element of an agent's subagents array.
 * @param where - Its position, for the error message.
 * @returns The subagent.
 * @throws {@link AgentsApiError} When the entry does not match.
 */
function parseSubagent(value: unknown, where: string): Subagent {
  const entry = record(value, where);
  return {
    name: text(entry['name'], `${where}.name`),
    repo: text(entry['repo'], `${where}.repo`),
    status: oneOf(SUBAGENT_STATUSES, entry['status'], `${where}.status`),
    state: oneOf(SWARM_STATES, entry['state'], `${where}.state`),
    branch: optionalText(entry['branch'], `${where}.branch`),
    issue: optionalText(entry['issue'], `${where}.issue`),
    pull_request: optionalAmount(entry['pull_request'], `${where}.pull_request`),
    pull_request_url: optionalText(entry['pull_request_url'], `${where}.pull_request_url`),
    error: optionalText(entry['error'], `${where}.error`),
    started_at: text(entry['started_at'], `${where}.started_at`),
    updated_at: text(entry['updated_at'], `${where}.updated_at`),
    finished_at: optionalText(entry['finished_at'], `${where}.finished_at`),
    spent_usd: amount(entry['spent_usd'], `${where}.spent_usd`),
    delegations: texts(entry['delegations'], `${where}.delegations`),
    chats: list(entry['chats'], `${where}.chats`, parseSubagentChat),
  };
}

/**
 * Validates one scope label of an agent.
 *
 * @param value - One element of an agent's scopes array.
 * @param where - Its position, for the error message.
 * @returns The scope label.
 * @throws {@link AgentsApiError} When the entry does not match.
 */
function parseScopeLabel(value: unknown, where: string): ScopeLabel {
  const entry = record(value, where);
  return {
    scope_id: text(entry['scope_id'], `${where}.scope_id`),
    name: optionalText(entry['name'], `${where}.name`),
    key: optionalText(entry['key'], `${where}.key`),
    manifest_scope_id: optionalText(entry['manifest_scope_id'], `${where}.manifest_scope_id`),
  };
}

/**
 * Validates the swarm's counts.
 *
 * @param value - The swarm object.
 * @returns The counts.
 * @throws {@link AgentsApiError} When the object does not match.
 */
function parseSwarm(value: unknown): Swarm {
  const entry = record(value, 'swarm');
  return {
    smes: amount(entry['smes'], 'swarm.smes'),
    subagents: amount(entry['subagents'], 'swarm.subagents'),
    queued: amount(entry['queued'], 'swarm.queued'),
    running: amount(entry['running'], 'swarm.running'),
    finished: amount(entry['finished'], 'swarm.finished'),
    failed: amount(entry['failed'], 'swarm.failed'),
    total: amount(entry['total'], 'swarm.total'),
  };
}

/**
 * Validates one agent entry.
 *
 * @param value - One element of the agents array.
 * @param where - Its position, for the error message.
 * @returns The agent.
 * @throws {@link AgentsApiError} When the entry does not match.
 */
function parseAgent(value: unknown, where: string): Agent {
  const entry = record(value, where);
  const pausedBy = entry['paused_by'];
  const subagents = entry['subagents'];
  const scopes = entry['scopes'];
  return {
    agent_id: text(entry['agent_id'], `${where}.agent_id`),
    name: text(entry['name'], `${where}.name`),
    kind: oneOf(KINDS, entry['kind'], `${where}.kind`),
    scope_ids: texts(entry['scope_ids'], `${where}.scope_ids`),
    scopes: scopes === undefined ? [] : list(scopes, `${where}.scopes`, parseScopeLabel),
    status: oneOf(STATUSES, entry['status'], `${where}.status`),
    paused_by: pausedBy === null ? null : oneOf(PAUSE_ORIGINS, pausedBy, `${where}.paused_by`),
    autonomy: oneOf(AUTONOMY_LEVELS, entry['autonomy'], `${where}.autonomy`),
    overridden: flag(entry['overridden'], `${where}.overridden`),
    last_wake: optionalText(entry['last_wake'], `${where}.last_wake`),
    pending_events: amount(entry['pending_events'], `${where}.pending_events`),
    not_before: optionalText(entry['not_before'], `${where}.not_before`),
    lease_holder: optionalText(entry['lease_holder'], `${where}.lease_holder`),
    lease_expires_at: optionalText(entry['lease_expires_at'], `${where}.lease_expires_at`),
    last_capped: optionalText(entry['last_capped'], `${where}.last_capped`),
    spent_today_usd: amount(entry['spent_today_usd'], `${where}.spent_today_usd`),
    subagents: subagents === undefined ? [] : list(subagents, `${where}.subagents`, parseSubagent),
  };
}

/**
 * Validates a `GET /agents` body.
 *
 * @param body - The decoded JSON body.
 * @returns The agent list.
 * @throws {@link AgentsApiError} When the body does not match.
 */
export function parseAgentList(body: unknown): AgentList {
  const value = record(body, 'agents');
  const killed = value['kill_switch'];
  let killSwitch: KillSwitch | null = null;
  if (killed !== null) {
    const state = record(killed, 'kill_switch');
    killSwitch = {
      engaged_at: text(state['engaged_at'], 'kill_switch.engaged_at'),
      reason: text(state['reason'], 'kill_switch.reason'),
    };
  }
  return {
    as_of: text(value['as_of'], 'as_of'),
    kill_switch: killSwitch,
    agents: list(value['agents'], 'agents', parseAgent),
    swarm: parseSwarm(value['swarm']),
  };
}

/**
 * Validates one agent's spend entry.
 *
 * @param value - One element of the spend agents array.
 * @param where - Its position, for the error message.
 * @returns The spend.
 * @throws {@link AgentsApiError} When the entry does not match.
 */
function parseAgentSpend(value: unknown, where: string): AgentSpend {
  const entry = record(value, where);
  return {
    agent_id: text(entry['agent_id'], `${where}.agent_id`),
    spent_usd: amount(entry['spent_usd'], `${where}.spent_usd`),
    reserved_usd: amount(entry['reserved_usd'], `${where}.reserved_usd`),
  };
}

/**
 * Validates a `GET /spend` body.
 *
 * @param body - The decoded JSON body.
 * @returns Today's spend.
 * @throws {@link AgentsApiError} When the body does not match.
 */
export function parseSpend(body: unknown): SpendSummary {
  const value = record(body, 'spend');
  const cap = record(value['cap'], 'spend.cap');
  return {
    day: text(value['day'], 'spend.day'),
    resets_at: text(value['resets_at'], 'spend.resets_at'),
    spent_usd: amount(value['spent_usd'], 'spend.spent_usd'),
    reserved_usd: amount(value['reserved_usd'], 'spend.reserved_usd'),
    cap: {
      daily_budget_usd: optionalAmount(cap['daily_budget_usd'], 'spend.cap.daily_budget_usd'),
      source: oneOf(CAP_SOURCES, cap['source'], 'spend.cap.source'),
    },
    remaining_usd: optionalAmount(value['remaining_usd'], 'spend.remaining_usd'),
    agents: list(value['agents'], 'spend.agents', parseAgentSpend),
  };
}

/**
 * Validates a pause or resume answer.
 *
 * @param body - The decoded JSON body.
 * @returns The change.
 * @throws {@link AgentsApiError} When the body does not match.
 */
export function parsePauseChange(body: unknown): PauseChange {
  const value = record(body, 'pause');
  return {
    paused: flag(value['paused'], 'pause.paused'),
    changed: texts(value['changed'], 'pause.changed'),
  };
}

/**
 * Validates a wake answer.
 *
 * @param body - The decoded JSON body.
 * @returns The queued wake.
 * @throws {@link AgentsApiError} When the body does not match.
 */
export function parseWakeQueued(body: unknown): WakeQueued {
  const value = record(body, 'wake');
  return {
    agent_id: text(value['agent_id'], 'wake.agent_id'),
    event_id: text(value['event_id'], 'wake.event_id'),
    subject: text(value['subject'], 'wake.subject'),
    occurred_at: text(value['occurred_at'], 'wake.occurred_at'),
  };
}

/**
 * Reads the one-line detail of a failure body, if it has one.
 *
 * @param body - The decoded failure body.
 * @returns The detail, or undefined.
 */
function detailOf(body: unknown): string | undefined {
  if (isRecord(body) && typeof body['detail'] === 'string') {
    return body['detail'];
  }
  return undefined;
}

/** Options for {@link createAgentsApi}. */
export interface AgentsApiOptions {
  /** The API root, such as `/api`. */
  baseUrl: string;
  /** The fetch to call. Defaults to the browser's. */
  fetch?: FetchLike;
}

/**
 * Builds a client for the agents section's endpoints. Requests carry
 * same-origin credentials, which is how the session cookie reaches the server.
 *
 * @param options - The API root and the fetch to call.
 * @returns The client.
 */
export function createAgentsApi(options: AgentsApiOptions): AgentsApi {
  const send: FetchLike = options.fetch ?? ((input, init) => globalThis.fetch(input, init));
  const root = options.baseUrl.replace(/\/+$/, '');

  /**
   * Sends a request and decodes its JSON body.
   *
   * @param method - The HTTP method.
   * @param path - The endpoint path.
   * @param payload - The JSON body to send, if any.
   * @returns The decoded body, not yet validated.
   * @throws {@link AgentsApiError} When the API answers with a failure status.
   */
  async function call(method: 'GET' | 'POST', path: string, payload?: object): Promise<unknown> {
    const init: RequestInit = {
      method,
      credentials: 'same-origin',
      headers:
        payload === undefined
          ? { Accept: 'application/json' }
          : { Accept: 'application/json', 'Content-Type': 'application/json' },
    };
    if (payload !== undefined) {
      init.body = JSON.stringify(payload);
    }
    const response = await send(`${root}${path}`, init);
    const body: unknown = await response.json().catch(() => undefined);
    if (!response.ok) {
      const detail = detailOf(body) ?? `${method} ${path} failed with HTTP ${response.status}`;
      throw new AgentsApiError(detail, response.status);
    }
    return body;
  }

  /**
   * Builds the path of one agent's action.
   *
   * @param agentId - The SME.
   * @param action - The action.
   * @returns The path.
   */
  function actionPath(agentId: string, action: AgentAction): string {
    return `/agents/${encodeURIComponent(agentId)}/${action}`;
  }

  return {
    listAgents: async () => parseAgentList(await call('GET', '/agents')),
    getSpend: async () => parseSpend(await call('GET', '/spend')),
    wake: async (agentId, note = '') =>
      parseWakeQueued(await call('POST', actionPath(agentId, 'wake'), { note })),
    pause: async (agentId) => parsePauseChange(await call('POST', actionPath(agentId, 'pause'))),
    resume: async (agentId) => parsePauseChange(await call('POST', actionPath(agentId, 'resume'))),
    latestActions: async () => parseAuditLatest(await call('GET', '/audit/latest')),
  };
}
