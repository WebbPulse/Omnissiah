/**
 * The chat slice of the local API: threads with Omnissiah, their history, the
 * live event stream of each turn, and the read-only SME tree. Every response is
 * validated here, so the screens only ever see the shapes declared below.
 */

/** The kind of a node in the SME tree. */
export type SmeKind = 'root' | 'team' | 'initiative' | 'project' | 'area';

/** Whether an SME can take turns. */
export type SmeState = 'active' | 'paused' | 'killed';

/** One SME in the tree `GET /chat/tree` returns. */
export interface SmeNode {
  id: string;
  name: string;
  kind: SmeKind;
  state: SmeState;
  state_reason: string | null;
  agent_id: string | null;
  children: readonly SmeNode[];
}

/** The SME a delegation went to. */
export interface SmeRef {
  id: string;
  name: string;
  kind: SmeKind;
}

/** One conversation with Omnissiah. */
export interface ChatThread {
  id: string;
  title: string;
  created_at: string;
  updated_at: string;
  last_message_preview: string | null;
}

/** The policy's answer to a tool call. */
export type ToolDecision = 'allowed' | 'denied';

/** A tool call as the history records it. */
export interface ToolRecord {
  name: string;
  input_summary: string;
  decision: ToolDecision;
  reason: string | null;
  result_summary: string | null;
  is_error: boolean;
}

/** Whether a stored delegation's reply is still to come (`open`) or arrived (`answered`). */
export type DelegationStatus = 'open' | 'answered';

/** A delegation as the history records it. */
export interface DelegationRecord {
  delegation_id: string;
  parent_delegation_id: string | null;
  sme: SmeRef;
  task: string;
  result_summary: string | null;
  is_error: boolean;
  /** Null for a delegation refused before it was sent. */
  status: DelegationStatus | null;
}

/** Who wrote a history item. */
export type ChatRole = 'user' | 'assistant' | 'tool' | 'system' | 'delegation';

/** Token counts for one turn. */
export interface TurnUsage {
  input_tokens: number | null;
  output_tokens: number | null;
  cache_read_input_tokens: number | null;
  cache_creation_input_tokens: number | null;
}

/** An RFC 9457 problem detail. */
export interface Problem {
  type: string | null;
  title: string;
  status: number | null;
  detail: string | null;
}

/** One item of `GET /chat/threads/{id}/messages`. */
export interface ChatMessage {
  id: string;
  role: ChatRole;
  text: string;
  tool: ToolRecord | null;
  delegation: DelegationRecord | null;
  delegation_id: string | null;
  created_at: string;
  turn_id: string;
  usage: TurnUsage | null;
  cost_usd: number | null;
}

/**
 * The answer to `POST /chat/threads/{id}/messages`: a turn started at once, or
 * a message queued behind the thread's running turn.
 */
export type TurnAccepted =
  | { state: 'delivered'; turn_id: string; queued_id: string | null }
  | { state: 'queued'; turn_id: string | null; queued_id: string };

/** Where a queued message stands. */
export type QueueState = 'queued' | 'sending' | 'delivered' | 'cancelled';

/** A message posted while a turn ran, waiting to run as a later turn of its own. */
export interface QueuedMessage {
  id: string;
  text: string;
  queued_at: string;
  state: QueueState;
  /** The turn it started, once delivered. */
  turn_id: string | null;
}

/** The body of `GET /chat/threads/{id}/messages`. */
export interface MessageList {
  /** The history, oldest first. */
  messages: readonly ChatMessage[];
  /** The messages still waiting, in the order they will run. */
  queued: readonly QueuedMessage[];
}

/** One event of `GET /chat/threads/{id}/events`. */
export type ChatEvent =
  | { type: 'message.queued'; turn_id: null; queued_id: string; text: string }
  | { type: 'message.delivered'; turn_id: string; queued_id: string }
  | { type: 'message.cancelled'; turn_id: null; queued_id: string }
  | { type: 'turn.started'; turn_id: string }
  | { type: 'message.delta'; turn_id: string; delegation_id: string | null; text: string }
  | {
      type: 'tool.call';
      turn_id: string;
      delegation_id: string | null;
      call_id: string;
      name: string;
      input_summary: string;
    }
  | {
      type: 'tool.decision';
      turn_id: string;
      delegation_id: string | null;
      call_id: string;
      decision: ToolDecision;
      reason: string | null;
    }
  | {
      type: 'tool.result';
      turn_id: string;
      delegation_id: string | null;
      call_id: string;
      result_summary: string;
      is_error: boolean;
    }
  | {
      type: 'delegation.started';
      turn_id: string;
      delegation_id: string;
      parent_delegation_id: string | null;
      sme: SmeRef;
      task: string;
    }
  | {
      type: 'delegation.completed';
      turn_id: string;
      delegation_id: string;
      result_summary: string;
      is_error: boolean;
    }
  | { type: 'turn.completed'; turn_id: string; usage: TurnUsage | null; cost_usd: number | null }
  | { type: 'turn.failed'; turn_id: string; problem: Problem };

/** The name of every event the stream sends, keepalives aside. */
export const CHAT_EVENT_NAMES = [
  'message.queued',
  'message.delivered',
  'message.cancelled',
  'turn.started',
  'message.delta',
  'tool.call',
  'tool.decision',
  'tool.result',
  'delegation.started',
  'delegation.completed',
  'turn.completed',
  'turn.failed',
] as const satisfies readonly ChatEvent['type'][];

/** Where a thread's event stream stands. */
export type StreamStatus = 'connecting' | 'open' | 'reconnecting';

/** What a stream subscriber is told. */
export interface StreamListener {
  /** Called with each event, in order. */
  onEvent: (event: ChatEvent) => void;
  /** Called whenever the connection changes state. */
  onStatus: (status: StreamStatus) => void;
}

/** A live subscription to one thread's events. */
export interface StreamSubscription {
  /** Closes the stream for good. */
  close: () => void;
  /** The id of the last event received, which a reconnect resumes after. */
  lastEventId: () => string | null;
}

/** The subset of `EventSource` the client uses, so tests can pass a fake. */
export interface EventSourceLike {
  readonly readyState: number;
  addEventListener(type: string, listener: (event: MessageEvent) => void): void;
  close(): void;
}

/** Opens an event stream at a URL. */
export type EventSourceFactory = (url: string) => EventSourceLike;

/** The subset of `fetch` the client calls, so tests can pass a fake. */
export type FetchLike = (input: string, init: RequestInit) => Promise<Response>;

/** Options for {@link createChatApi}. */
export interface ChatApiOptions {
  /** The API root, such as `/api`. */
  baseUrl: string;
  /** The fetch to call. Defaults to the browser's. */
  fetch?: FetchLike;
  /** Opens an event stream. Defaults to the browser's `EventSource`. */
  eventSource?: EventSourceFactory;
  /** Schedules a reconnect. Defaults to `setTimeout`. */
  schedule?: (callback: () => void, delayMs: number) => () => void;
}

/** The chat endpoints, one member per operation. */
export interface ChatApi {
  /** Reads `GET /chat/tree`. */
  getTree: () => Promise<SmeNode>;
  /** Reads `GET /chat/threads`, newest first. */
  listThreads: () => Promise<readonly ChatThread[]>;
  /** Posts `POST /chat/threads`. */
  createThread: (title?: string) => Promise<ChatThread>;
  /** Sends `PATCH /chat/threads/{id}`. */
  renameThread: (threadId: string, title: string) => Promise<ChatThread>;
  /** Reads `GET /chat/threads/{id}/messages`: the history and the messages still queued. */
  listMessages: (threadId: string) => Promise<MessageList>;
  /** Posts `POST /chat/threads/{id}/messages`, which starts a turn or queues the message. */
  sendMessage: (threadId: string, text: string) => Promise<TurnAccepted>;
  /** Sends `DELETE /chat/threads/{id}/queue/{queued_id}`. */
  cancelQueued: (threadId: string, queuedId: string) => Promise<QueuedMessage>;
  /** Posts `POST /chat/threads/{id}/stop`. */
  stopTurn: (threadId: string) => Promise<void>;
  /** Subscribes to `GET /chat/threads/{id}/events`. */
  subscribe: (
    threadId: string,
    listener: StreamListener,
    options?: { lastEventId?: string | null },
  ) => StreamSubscription;
}

/** Raised when the API refuses a request or answers outside the contract. */
export class ChatApiError extends Error {
  /** The HTTP status, or undefined when the body did not match the contract. */
  readonly status: number | undefined;
  /** The server's problem detail, when it sent one. */
  readonly problem: Problem | null;

  /**
   * Builds the error.
   *
   * @param message - What went wrong, as a person should read it.
   * @param status - The HTTP status, if the API answered with a failure.
   * @param problem - The problem detail the server sent, if any.
   */
  constructor(message: string, status?: number, problem: Problem | null = null) {
    super(message);
    this.name = 'ChatApiError';
    this.status = status;
    this.problem = problem;
  }
}

const SME_KINDS = [
  'root',
  'team',
  'initiative',
  'project',
  'area',
] as const satisfies readonly SmeKind[];
const SME_STATES = ['active', 'paused', 'killed'] as const satisfies readonly SmeState[];
const DECISIONS = ['allowed', 'denied'] as const satisfies readonly ToolDecision[];
const DELEGATION_STATUSES = ['open', 'answered'] as const satisfies readonly DelegationStatus[];
const ROLES = [
  'user',
  'assistant',
  'tool',
  'system',
  'delegation',
] as const satisfies readonly ChatRole[];
const QUEUE_STATES = [
  'queued',
  'sending',
  'delivered',
  'cancelled',
] as const satisfies readonly QueueState[];
const ACCEPTED_STATES = ['delivered', 'queued'] as const satisfies readonly TurnAccepted['state'][];

const EVENT_SOURCE_CLOSED = 2;
const RECONNECT_BASE_MS = 500;
const RECONNECT_MAX_MS = 15_000;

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
 * Reads an object.
 *
 * @param value - The value to check.
 * @param where - The field, for the error message.
 * @returns The object.
 * @throws {@link ChatApiError} When it is not an object.
 */
function record(value: unknown, where: string): Record<string, unknown> {
  if (!isRecord(value)) {
    throw new ChatApiError(`${where}: expected an object`);
  }
  return value;
}

/**
 * Reads a string.
 *
 * @param value - The value to check.
 * @param where - The field, for the error message.
 * @returns The string.
 * @throws {@link ChatApiError} When it is not a string.
 */
function text(value: unknown, where: string): string {
  if (typeof value !== 'string') {
    throw new ChatApiError(`${where}: expected a string`);
  }
  return value;
}

/**
 * Reads a string that may be missing or null.
 *
 * @param value - The value to check.
 * @param where - The field, for the error message.
 * @returns The string, or null.
 * @throws {@link ChatApiError} When it is present and not a string.
 */
function optionalText(value: unknown, where: string): string | null {
  return value === undefined || value === null ? null : text(value, where);
}

/**
 * Reads a number that may be missing or null.
 *
 * @param value - The value to check.
 * @param where - The field, for the error message.
 * @returns The number, or null.
 * @throws {@link ChatApiError} When it is present and not a finite number.
 */
function optionalNumber(value: unknown, where: string): number | null {
  if (value === undefined || value === null) {
    return null;
  }
  if (typeof value !== 'number' || !Number.isFinite(value)) {
    throw new ChatApiError(`${where}: expected a number`);
  }
  return value;
}

/**
 * Reads a boolean that defaults to false when missing.
 *
 * @param value - The value to check.
 * @param where - The field, for the error message.
 * @returns The boolean.
 * @throws {@link ChatApiError} When it is present and not a boolean.
 */
function flag(value: unknown, where: string): boolean {
  if (value === undefined || value === null) {
    return false;
  }
  if (typeof value !== 'boolean') {
    throw new ChatApiError(`${where}: expected a boolean`);
  }
  return value;
}

/**
 * Narrows a value to one of a fixed set of string literals.
 *
 * @param choices - The literals allowed.
 * @param value - The value to check.
 * @param where - The field, for the error message.
 * @returns The matching literal.
 * @throws {@link ChatApiError} When none matches.
 */
function oneOf<T extends string>(choices: readonly T[], value: unknown, where: string): T {
  const found = choices.find((choice) => choice === value);
  if (found === undefined) {
    throw new ChatApiError(`${where}: expected one of ${choices.join(', ')}`);
  }
  return found;
}

/**
 * Reads a list that is either a bare array or wrapped as `{key: [...]}`.
 *
 * @param body - The decoded body.
 * @param key - The wrapping member's name.
 * @returns The list's items.
 * @throws {@link ChatApiError} When the body is neither.
 */
function listOf(body: unknown, key: string): readonly unknown[] {
  if (Array.isArray(body)) {
    return body;
  }
  if (isRecord(body)) {
    const wrapped = body[key];
    if (Array.isArray(wrapped)) {
      return wrapped;
    }
  }
  throw new ChatApiError(`${key}: expected a list`);
}

/**
 * Validates an SME reference.
 *
 * @param value - The decoded value.
 * @param where - Where it sits, for the error message.
 * @returns The reference.
 */
export function parseSmeRef(value: unknown, where = 'sme'): SmeRef {
  const body = record(value, where);
  return {
    id: text(body['id'], `${where}.id`),
    name: text(body['name'], `${where}.name`),
    kind: oneOf(SME_KINDS, body['kind'], `${where}.kind`),
  };
}

/**
 * Validates a `GET /chat/tree` body: the root node, bare or as `{root: ...}`.
 *
 * @param value - The decoded body.
 * @param where - Where the node sits, for the error message.
 * @returns The node and its descendants.
 */
export function parseTree(value: unknown, where = 'tree'): SmeNode {
  const outer = record(value, where);
  const body = isRecord(outer['root']) && outer['id'] === undefined ? outer['root'] : outer;
  const node = record(body, where);
  const children = node['children'] === undefined ? [] : listOf(node['children'], 'children');
  return {
    ...parseSmeRef(node, where),
    state: oneOf(SME_STATES, node['state'], `${where}.state`),
    state_reason: optionalText(node['state_reason'], `${where}.state_reason`),
    agent_id: optionalText(node['agent_id'], `${where}.agent_id`),
    children: children.map((child, index) => parseTree(child, `${where}.children[${index}]`)),
  };
}

/**
 * Validates one thread.
 *
 * @param value - The decoded value.
 * @param where - Where it sits, for the error message.
 * @returns The thread.
 */
export function parseThread(value: unknown, where = 'thread'): ChatThread {
  const body = record(value, where);
  return {
    id: text(body['id'], `${where}.id`),
    title: text(body['title'], `${where}.title`),
    created_at: text(body['created_at'], `${where}.created_at`),
    updated_at: text(body['updated_at'], `${where}.updated_at`),
    last_message_preview: optionalText(
      body['last_message_preview'],
      `${where}.last_message_preview`,
    ),
  };
}

/**
 * Validates a usage object, keeping the counts the UI shows.
 *
 * @param value - The decoded value.
 * @param where - Where it sits, for the error message.
 * @returns The usage, or null when absent.
 */
export function parseUsage(value: unknown, where = 'usage'): TurnUsage | null {
  if (value === undefined || value === null) {
    return null;
  }
  const body = record(value, where);
  return {
    input_tokens: optionalNumber(body['input_tokens'], `${where}.input_tokens`),
    output_tokens: optionalNumber(body['output_tokens'], `${where}.output_tokens`),
    cache_read_input_tokens: optionalNumber(
      body['cache_read_input_tokens'],
      `${where}.cache_read_input_tokens`,
    ),
    cache_creation_input_tokens: optionalNumber(
      body['cache_creation_input_tokens'],
      `${where}.cache_creation_input_tokens`,
    ),
  };
}

/**
 * Validates a problem detail, falling back to a generic title.
 *
 * @param value - The decoded value.
 * @param fallbackStatus - The HTTP status to use when the body names none.
 * @returns The problem.
 */
export function parseProblem(value: unknown, fallbackStatus: number | null = null): Problem {
  const body = isRecord(value) ? value : {};
  const title = typeof body['title'] === 'string' ? body['title'] : 'Something went wrong';
  return {
    type: typeof body['type'] === 'string' ? body['type'] : null,
    title,
    status: typeof body['status'] === 'number' ? body['status'] : fallbackStatus,
    detail: typeof body['detail'] === 'string' ? body['detail'] : null,
  };
}

/**
 * Validates a tool record.
 *
 * @param value - The decoded value.
 * @param where - Where it sits, for the error message.
 * @returns The tool record, or null when absent.
 */
function parseToolRecord(value: unknown, where: string): ToolRecord | null {
  if (value === undefined || value === null) {
    return null;
  }
  const body = record(value, where);
  return {
    name: text(body['name'], `${where}.name`),
    input_summary: optionalText(body['input_summary'], `${where}.input_summary`) ?? '',
    decision: oneOf(DECISIONS, body['decision'], `${where}.decision`),
    reason: optionalText(body['reason'], `${where}.reason`),
    result_summary: optionalText(body['result_summary'], `${where}.result_summary`),
    is_error: flag(body['is_error'], `${where}.is_error`),
  };
}

/**
 * Validates a delegation record.
 *
 * @param value - The decoded value.
 * @param where - Where it sits, for the error message.
 * @returns The delegation record, or null when absent.
 */
function parseDelegationRecord(value: unknown, where: string): DelegationRecord | null {
  if (value === undefined || value === null) {
    return null;
  }
  const body = record(value, where);
  return {
    delegation_id: text(body['delegation_id'], `${where}.delegation_id`),
    parent_delegation_id: optionalText(
      body['parent_delegation_id'],
      `${where}.parent_delegation_id`,
    ),
    sme: parseSmeRef(body['sme'], `${where}.sme`),
    task: text(body['task'], `${where}.task`),
    result_summary: optionalText(body['result_summary'], `${where}.result_summary`),
    is_error: flag(body['is_error'], `${where}.is_error`),
    status:
      body['status'] === undefined || body['status'] === null
        ? null
        : oneOf(DELEGATION_STATUSES, body['status'], `${where}.status`),
  };
}

/**
 * Validates one history item.
 *
 * @param value - The decoded value.
 * @param where - Where it sits, for the error message.
 * @returns The message.
 */
export function parseMessage(value: unknown, where = 'message'): ChatMessage {
  const body = record(value, where);
  return {
    id: text(body['id'], `${where}.id`),
    role: oneOf(ROLES, body['role'], `${where}.role`),
    text: optionalText(body['text'], `${where}.text`) ?? '',
    tool: parseToolRecord(body['tool'], `${where}.tool`),
    delegation: parseDelegationRecord(body['delegation'], `${where}.delegation`),
    delegation_id: optionalText(body['delegation_id'], `${where}.delegation_id`),
    created_at: text(body['created_at'], `${where}.created_at`),
    turn_id: text(body['turn_id'], `${where}.turn_id`),
    usage: parseUsage(body['usage'], `${where}.usage`),
    cost_usd: optionalNumber(body['cost_usd'], `${where}.cost_usd`),
  };
}

/**
 * Validates one queued message.
 *
 * @param value - The decoded value.
 * @param where - Where it sits, for the error message.
 * @returns The queued message.
 */
export function parseQueuedMessage(value: unknown, where = 'queued'): QueuedMessage {
  const body = record(value, where);
  return {
    id: text(body['id'], `${where}.id`),
    text: text(body['text'], `${where}.text`),
    queued_at: text(body['queued_at'], `${where}.queued_at`),
    state: oneOf(QUEUE_STATES, body['state'], `${where}.state`),
    turn_id: optionalText(body['turn_id'], `${where}.turn_id`),
  };
}

/**
 * Validates a `GET /chat/threads/{id}/messages` body. A bare array is the
 * history alone, with nothing queued.
 *
 * @param value - The decoded body.
 * @returns The history and the queued messages.
 * @throws {@link ChatApiError} When `queued` is present and not a list.
 */
export function parseMessageList(value: unknown): MessageList {
  const messages = listOf(value, 'messages').map((entry, index) =>
    parseMessage(entry, `messages[${index}]`),
  );
  const waiting = isRecord(value) ? value['queued'] : undefined;
  const queued: readonly unknown[] =
    waiting === undefined || waiting === null ? [] : listOf(waiting, 'queued');
  return {
    messages,
    queued: queued.map((entry, index) => parseQueuedMessage(entry, `queued[${index}]`)),
  };
}

/**
 * Validates a `POST /chat/threads/{id}/messages` answer.
 *
 * @param value - The decoded body.
 * @returns The accepted turn or queued message.
 * @throws {@link ChatApiError} When the state is unknown or the id it needs is missing.
 */
export function parseTurnAccepted(value: unknown): TurnAccepted {
  const body = record(value, 'turn');
  const state = oneOf(ACCEPTED_STATES, body['state'], 'turn.state');
  if (state === 'delivered') {
    return {
      state,
      turn_id: text(body['turn_id'], 'turn.turn_id'),
      queued_id: optionalText(body['queued_id'], 'turn.queued_id'),
    };
  }
  return {
    state,
    turn_id: optionalText(body['turn_id'], 'turn.turn_id'),
    queued_id: text(body['queued_id'], 'turn.queued_id'),
  };
}

/**
 * Reads the turn id of an event that belongs to no turn yet, which must be null.
 *
 * @param value - The value to check.
 * @param where - The field, for the error message.
 * @returns Null.
 * @throws {@link ChatApiError} When it names a turn.
 */
function noTurn(value: unknown, where: string): null {
  if (value !== undefined && value !== null) {
    throw new ChatApiError(`${where}: expected null`);
  }
  return null;
}

/**
 * Validates one stream event from its name and data line.
 *
 * @param name - The SSE event name.
 * @param data - The event's data, as JSON text.
 * @returns The event.
 * @throws {@link ChatApiError} When the name is unknown or the data does not match.
 */
export function parseChatEvent(name: string, data: string): ChatEvent {
  let decoded: unknown;
  try {
    decoded = JSON.parse(data);
  } catch {
    throw new ChatApiError(`${name}: the data is not JSON`);
  }
  const body = record(decoded, name);
  if (name === 'message.queued') {
    return {
      type: name,
      turn_id: noTurn(body['turn_id'], `${name}.turn_id`),
      queued_id: text(body['queued_id'], `${name}.queued_id`),
      text: text(body['text'], `${name}.text`),
    };
  }
  if (name === 'message.cancelled') {
    return {
      type: name,
      turn_id: noTurn(body['turn_id'], `${name}.turn_id`),
      queued_id: text(body['queued_id'], `${name}.queued_id`),
    };
  }
  const turn_id = text(body['turn_id'], `${name}.turn_id`);
  const delegation_id = optionalText(body['delegation_id'], `${name}.delegation_id`);
  switch (name) {
    case 'message.delivered':
      return { type: name, turn_id, queued_id: text(body['queued_id'], `${name}.queued_id`) };
    case 'turn.started':
      return { type: name, turn_id };
    case 'message.delta':
      return { type: name, turn_id, delegation_id, text: text(body['text'], `${name}.text`) };
    case 'tool.call':
      return {
        type: name,
        turn_id,
        delegation_id,
        call_id: text(body['call_id'], `${name}.call_id`),
        name: text(body['name'], `${name}.name`),
        input_summary: optionalText(body['input_summary'], `${name}.input_summary`) ?? '',
      };
    case 'tool.decision':
      return {
        type: name,
        turn_id,
        delegation_id,
        call_id: text(body['call_id'], `${name}.call_id`),
        decision: oneOf(DECISIONS, body['decision'], `${name}.decision`),
        reason: optionalText(body['reason'], `${name}.reason`),
      };
    case 'tool.result':
      return {
        type: name,
        turn_id,
        delegation_id,
        call_id: text(body['call_id'], `${name}.call_id`),
        result_summary: optionalText(body['result_summary'], `${name}.result_summary`) ?? '',
        is_error: flag(body['is_error'], `${name}.is_error`),
      };
    case 'delegation.started':
      return {
        type: name,
        turn_id,
        delegation_id: text(body['delegation_id'], `${name}.delegation_id`),
        parent_delegation_id: optionalText(
          body['parent_delegation_id'],
          `${name}.parent_delegation_id`,
        ),
        sme: parseSmeRef(body['sme'], `${name}.sme`),
        task: optionalText(body['task'], `${name}.task`) ?? '',
      };
    case 'delegation.completed':
      return {
        type: name,
        turn_id,
        delegation_id: text(body['delegation_id'], `${name}.delegation_id`),
        result_summary: optionalText(body['result_summary'], `${name}.result_summary`) ?? '',
        is_error: flag(body['is_error'], `${name}.is_error`),
      };
    case 'turn.completed':
      return {
        type: name,
        turn_id,
        usage: parseUsage(body['usage'], `${name}.usage`),
        cost_usd: optionalNumber(body['cost_usd'], `${name}.cost_usd`),
      };
    case 'turn.failed':
      return { type: name, turn_id, problem: parseProblem(body['problem']) };
    default:
      throw new ChatApiError(`${name}: not a chat event`);
  }
}

/**
 * Builds the error for a refused request from its problem+json body.
 *
 * @param response - The non-success response.
 * @returns The error, carrying the problem detail when the body held one.
 */
async function refusal(response: Response): Promise<ChatApiError> {
  const body: unknown = await response.json().catch(() => null);
  const problem = parseProblem(body, response.status);
  const message = problem.detail ?? (isRecord(body) ? problem.title : null);
  return new ChatApiError(
    message ?? `The request failed with HTTP ${response.status}.`,
    response.status,
    problem,
  );
}

/**
 * Opens a browser `EventSource`, or a stream that never connects where there is none.
 *
 * @param url - The stream's URL.
 * @returns The stream.
 */
function browserEventSource(url: string): EventSourceLike {
  if (typeof EventSource === 'undefined') {
    return { readyState: 0, addEventListener: () => undefined, close: () => undefined };
  }
  return new EventSource(url);
}

/**
 * Schedules a callback with `setTimeout`.
 *
 * @param callback - What to run.
 * @param delayMs - How long to wait.
 * @returns A function that cancels it.
 */
function timeoutSchedule(callback: () => void, delayMs: number): () => void {
  const handle = setTimeout(callback, delayMs);
  return () => {
    clearTimeout(handle);
  };
}

/**
 * Builds the chat client. Requests carry same-origin credentials, which is how
 * the `omnissiah ui` session cookie reaches the server.
 *
 * @param options - The API root and the transports to use.
 * @returns The client.
 */
export function createChatApi(options: ChatApiOptions): ChatApi {
  const send: FetchLike = options.fetch ?? ((input, init) => globalThis.fetch(input, init));
  const openStream = options.eventSource ?? browserEventSource;
  const schedule = options.schedule ?? timeoutSchedule;
  const root = `${options.baseUrl.replace(/\/+$/, '')}/chat`;

  const request = async (method: string, path: string, body?: unknown): Promise<unknown> => {
    let response: Response;
    try {
      response = await send(`${root}${path}`, {
        method,
        credentials: 'same-origin',
        headers:
          body === undefined
            ? { Accept: 'application/json' }
            : { Accept: 'application/json', 'Content-Type': 'application/json' },
        ...(body === undefined ? {} : { body: JSON.stringify(body) }),
      });
    } catch {
      throw new ChatApiError('Could not reach Omnissiah. Is `omnissiah ui` still running?');
    }
    if (!response.ok) {
      throw await refusal(response);
    }
    if (response.status === 204) {
      return null;
    }
    const decoded: unknown = await response.json().catch(() => null);
    return decoded;
  };

  const threadPath = (threadId: string): string => `/threads/${encodeURIComponent(threadId)}`;

  const subscribe: ChatApi['subscribe'] = (threadId, listener, subscribeOptions) => {
    let lastEventId = subscribeOptions?.lastEventId ?? null;
    let closed = false;
    let attempt = 0;
    let source: EventSourceLike | null = null;
    let cancelRetry: (() => void) | null = null;

    const connect = (): void => {
      const resume =
        lastEventId === null ? '' : `?last_event_id=${encodeURIComponent(lastEventId)}`;
      const stream = openStream(`${root}${threadPath(threadId)}/events${resume}`);
      source = stream;
      stream.addEventListener('open', () => {
        attempt = 0;
        listener.onStatus('open');
      });
      stream.addEventListener('error', () => {
        if (closed || source !== stream) {
          return;
        }
        listener.onStatus('reconnecting');
        if (stream.readyState !== EVENT_SOURCE_CLOSED && lastEventId === null) {
          return;
        }
        stream.close();
        const delay = Math.min(RECONNECT_BASE_MS * 2 ** attempt, RECONNECT_MAX_MS);
        attempt += 1;
        cancelRetry = schedule(() => {
          cancelRetry = null;
          if (!closed) {
            connect();
          }
        }, delay);
      });
      for (const name of CHAT_EVENT_NAMES) {
        stream.addEventListener(name, (event) => {
          if (closed || source !== stream) {
            return;
          }
          if (event.lastEventId !== '') {
            lastEventId = event.lastEventId;
          }
          let parsed: ChatEvent;
          try {
            parsed = parseChatEvent(name, typeof event.data === 'string' ? event.data : '');
          } catch {
            return;
          }
          listener.onEvent(parsed);
        });
      }
    };

    listener.onStatus('connecting');
    connect();
    return {
      close: () => {
        closed = true;
        cancelRetry?.();
        source?.close();
      },
      lastEventId: () => lastEventId,
    };
  };

  return {
    getTree: async () => parseTree(await request('GET', '/tree')),
    listThreads: async () =>
      listOf(await request('GET', '/threads'), 'threads').map((entry, index) =>
        parseThread(entry, `threads[${index}]`),
      ),
    createThread: async (title) =>
      parseThread(await request('POST', '/threads', title === undefined ? {} : { title })),
    renameThread: async (threadId, title) =>
      parseThread(await request('PATCH', threadPath(threadId), { title })),
    listMessages: async (threadId) =>
      parseMessageList(await request('GET', `${threadPath(threadId)}/messages`)),
    sendMessage: async (threadId, message) =>
      parseTurnAccepted(
        await request('POST', `${threadPath(threadId)}/messages`, { text: message }),
      ),
    cancelQueued: async (threadId, queuedId) =>
      parseQueuedMessage(
        await request('DELETE', `${threadPath(threadId)}/queue/${encodeURIComponent(queuedId)}`),
      ),
    stopTurn: async (threadId) => {
      await request('POST', `${threadPath(threadId)}/stop`);
    },
    subscribe,
  };
}
