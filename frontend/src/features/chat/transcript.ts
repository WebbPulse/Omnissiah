/**
 * The conversation as the screen draws it: turns built from the stored history
 * and kept current by stream events, with delegations nested as trees. Every
 * function here is pure, so the reducer is easy to test.
 */

import type {
  ChatEvent,
  ChatMessage,
  DelegationRecord,
  Problem,
  QueuedMessage,
  SmeRef,
  ToolDecision,
  TurnAccepted,
  TurnUsage,
} from '../../api/chat';

/** A tool call as it unfolds: called, decided, then finished. */
export interface ToolCallView {
  call_id: string;
  name: string;
  input_summary: string;
  decision: ToolDecision | 'pending';
  reason: string | null;
  result_summary: string | null;
  is_error: boolean;
  finished: boolean;
}

/** Work handed to a child SME, with everything it did nested inside. */
export interface DelegationView {
  delegation_id: string;
  sme: SmeRef;
  task: string;
  blocks: readonly Block[];
  status: 'running' | 'completed' | 'failed';
  result_summary: string | null;
}

/** One piece of a turn, in the order it happened. */
export type Block =
  | { kind: 'text'; id: string; text: string }
  | { kind: 'tool'; id: string; call: ToolCallView }
  | { kind: 'system'; id: string; text: string }
  | { kind: 'delegation'; id: string; delegation: DelegationView };

/** Where a turn stands. */
export type TurnStatus = 'sending' | 'running' | 'completed' | 'failed' | 'stopped';

/** One exchange: what the person asked and everything Omnissiah did in reply. */
export interface TurnView {
  turn_id: string;
  user: { text: string; created_at: string } | null;
  blocks: readonly Block[];
  status: TurnStatus;
  stop_requested: boolean;
  usage: TurnUsage | null;
  cost_usd: number | null;
  problem: Problem | null;
  started_at: number | null;
  elapsed_ms: number | null;
}

/**
 * A message sent while the thread was busy, waiting to run as a turn of its
 * own. It shows as `queued` until the server delivers it, `delivered` until
 * its turn starts, and then becomes that turn's user message.
 */
export interface QueuedView {
  /** The server's queued id, or a local id while `local` is true. */
  id: string;
  /** Whether the server has yet to name it. */
  local: boolean;
  text: string;
  queued_at: string;
  state: 'queued' | 'sending' | 'delivered';
  /** The turn it started, once delivered. */
  turn_id: string | null;
  /** Whether a cancel is in flight. */
  cancelling: boolean;
  /** Why the last cancel failed, or null. */
  error: string | null;
}

/** The whole conversation. */
export interface Transcript {
  turns: readonly TurnView[];
  /** Messages waiting behind the running turn, in the order they will run. */
  queued: readonly QueuedView[];
}

/** A conversation with nothing in it. */
export const EMPTY_TRANSCRIPT: Transcript = { turns: [], queued: [] };

/**
 * Builds an empty turn.
 *
 * @param turnId - The turn's id.
 * @param status - Where it stands.
 * @returns The turn.
 */
function newTurn(turnId: string, status: TurnStatus): TurnView {
  return {
    turn_id: turnId,
    user: null,
    blocks: [],
    status,
    stop_requested: false,
    usage: null,
    cost_usd: null,
    problem: null,
    started_at: null,
    elapsed_ms: null,
  };
}

/**
 * Applies a change to the block list a delegation id points at, anywhere in a tree.
 *
 * @param blocks - The blocks to search.
 * @param delegationId - The delegation, or null for the top level.
 * @param change - What to do to the matching list.
 * @returns The new blocks, and whether the delegation was found.
 */
function inContainer(
  blocks: readonly Block[],
  delegationId: string | null,
  change: (blocks: readonly Block[]) => readonly Block[],
): { blocks: readonly Block[]; found: boolean } {
  if (delegationId === null) {
    return { blocks: change(blocks), found: true };
  }
  let found = false;
  const next = blocks.map((block): Block => {
    if (found || block.kind !== 'delegation') {
      return block;
    }
    if (block.delegation.delegation_id === delegationId) {
      found = true;
      return {
        ...block,
        delegation: { ...block.delegation, blocks: change(block.delegation.blocks) },
      };
    }
    const inner = inContainer(block.delegation.blocks, delegationId, change);
    if (!inner.found) {
      return block;
    }
    found = true;
    return { ...block, delegation: { ...block.delegation, blocks: inner.blocks } };
  });
  return found ? { blocks: next, found } : { blocks, found };
}

/**
 * Applies a change inside a delegation, or at the top level when it is not found.
 *
 * @param blocks - The turn's blocks.
 * @param delegationId - The delegation the change belongs to.
 * @param change - What to do to its blocks.
 * @returns The new blocks.
 */
function withinDelegation(
  blocks: readonly Block[],
  delegationId: string | null,
  change: (blocks: readonly Block[]) => readonly Block[],
): readonly Block[] {
  const result = inContainer(blocks, delegationId, change);
  return result.found ? result.blocks : change(blocks);
}

/**
 * Applies a change to the delegation with an id, wherever it sits.
 *
 * @param blocks - The blocks to search.
 * @param delegationId - The delegation.
 * @param change - What to do to it.
 * @returns The new blocks; unchanged when it is not found.
 */
function updateDelegation(
  blocks: readonly Block[],
  delegationId: string,
  change: (delegation: DelegationView) => DelegationView,
): readonly Block[] {
  return blocks.map((block): Block => {
    if (block.kind !== 'delegation') {
      return block;
    }
    if (block.delegation.delegation_id === delegationId) {
      return { ...block, delegation: change(block.delegation) };
    }
    return {
      ...block,
      delegation: {
        ...block.delegation,
        blocks: updateDelegation(block.delegation.blocks, delegationId, change),
      },
    };
  });
}

/**
 * Whether a tool call with an id exists anywhere in a tree.
 *
 * @param blocks - The blocks to search.
 * @param callId - The call.
 * @returns True when it is found.
 */
function hasCall(blocks: readonly Block[], callId: string): boolean {
  return blocks.some(
    (block) =>
      (block.kind === 'tool' && block.call.call_id === callId) ||
      (block.kind === 'delegation' && hasCall(block.delegation.blocks, callId)),
  );
}

/**
 * Applies a change to the tool call with an id, wherever it sits.
 *
 * @param blocks - The blocks to search.
 * @param callId - The call.
 * @param change - What to do to it.
 * @returns The new blocks.
 */
function updateCall(
  blocks: readonly Block[],
  callId: string,
  change: (call: ToolCallView) => ToolCallView,
): readonly Block[] {
  return blocks.map((block): Block => {
    if (block.kind === 'tool' && block.call.call_id === callId) {
      return { ...block, call: change(block.call) };
    }
    if (block.kind === 'delegation') {
      return {
        ...block,
        delegation: {
          ...block.delegation,
          blocks: updateCall(block.delegation.blocks, callId, change),
        },
      };
    }
    return block;
  });
}

/**
 * Builds an empty tool call.
 *
 * @param callId - The call's id.
 * @param name - The tool's name.
 * @param inputSummary - A summary of its input.
 * @returns The call.
 */
function newCall(callId: string, name: string, inputSummary: string): ToolCallView {
  return {
    call_id: callId,
    name,
    input_summary: inputSummary,
    decision: 'pending',
    reason: null,
    result_summary: null,
    is_error: false,
    finished: false,
  };
}

/**
 * Makes sure a tool call exists, adding it inside its delegation when it does not.
 *
 * @param blocks - The turn's blocks.
 * @param delegationId - The delegation the call belongs to.
 * @param callId - The call.
 * @returns The blocks, with the call present.
 */
function ensureCall(
  blocks: readonly Block[],
  delegationId: string | null,
  callId: string,
): readonly Block[] {
  if (hasCall(blocks, callId)) {
    return blocks;
  }
  return withinDelegation(blocks, delegationId, (list) => [
    ...list,
    { kind: 'tool', id: `tool:${callId}`, call: newCall(callId, 'tool', '') },
  ]);
}

/**
 * Appends streamed text, extending the last text block when there is one.
 *
 * @param blocks - The blocks to add to.
 * @param id - The id for a new text block.
 * @param delta - The text to add.
 * @returns The new blocks.
 */
function appendText(blocks: readonly Block[], id: string, delta: string): readonly Block[] {
  const last = blocks[blocks.length - 1];
  if (last?.kind === 'text') {
    return [...blocks.slice(0, -1), { ...last, text: last.text + delta }];
  }
  return [...blocks, { kind: 'text', id, text: delta }];
}

/**
 * Counts every block in a tree, for unique ids.
 *
 * @param blocks - The blocks.
 * @returns How many there are, nested ones included.
 */
function countBlocks(blocks: readonly Block[]): number {
  return blocks.reduce(
    (total, block) =>
      total + 1 + (block.kind === 'delegation' ? countBlocks(block.delegation.blocks) : 0),
    0,
  );
}

/**
 * Replaces the turn with an id, or appends a new one.
 *
 * @param transcript - The conversation.
 * @param turnId - The turn.
 * @param change - What to do to it.
 * @returns The new conversation.
 */
function upsertTurn(
  transcript: Transcript,
  turnId: string,
  change: (turn: TurnView) => TurnView,
): Transcript {
  const index = transcript.turns.findIndex((turn) => turn.turn_id === turnId);
  if (index === -1) {
    return { ...transcript, turns: [...transcript.turns, change(newTurn(turnId, 'running'))] };
  }
  const existing = transcript.turns[index];
  if (existing === undefined) {
    return transcript;
  }
  const turns = [...transcript.turns];
  turns[index] = change(existing);
  return { ...transcript, turns };
}

/**
 * Where a stored delegation stands: running while its reply is still to come.
 *
 * @param record - The delegation as the history records it.
 * @returns Its status.
 */
function delegationStatus(record: DelegationRecord): DelegationView['status'] {
  if (record.status === 'open') {
    return 'running';
  }
  return record.is_error ? 'failed' : 'completed';
}

/**
 * Builds the conversation from the stored history, grouping items by turn, with
 * the messages still waiting after it.
 *
 * @param messages - The history, in order.
 * @param queued - The messages still queued, in run order.
 * @returns The conversation, every turn finished.
 */
export function fromHistory(
  messages: readonly ChatMessage[],
  queued: readonly QueuedMessage[] = [],
): Transcript {
  const turns = turnsFromHistory(messages);
  const known = new Set(turns.turns.map((turn) => turn.turn_id));
  const waiting = queued.flatMap((item): QueuedView[] => {
    if (
      item.state === 'cancelled' ||
      (item.state === 'delivered' && item.turn_id !== null && known.has(item.turn_id))
    ) {
      return [];
    }
    return [
      {
        id: item.id,
        local: false,
        text: item.text,
        queued_at: item.queued_at,
        state: item.state,
        turn_id: item.turn_id,
        cancelling: false,
        error: null,
      },
    ];
  });
  return { ...turns, queued: waiting };
}

/**
 * Groups the stored history into turns.
 *
 * @param messages - The history, in order.
 * @returns The conversation, every turn finished and nothing queued.
 */
function turnsFromHistory(messages: readonly ChatMessage[]): Transcript {
  let transcript = EMPTY_TRANSCRIPT;
  for (const message of messages) {
    transcript = upsertTurn(transcript, message.turn_id, (found) => {
      const turn = found.status === 'running' ? { ...found, status: 'completed' as const } : found;
      const usage = message.usage ?? turn.usage;
      const cost_usd = message.cost_usd ?? turn.cost_usd;
      const base = { ...turn, usage, cost_usd };
      switch (message.role) {
        case 'user':
          return turn.user === null
            ? { ...base, user: { text: message.text, created_at: message.created_at } }
            : {
                ...base,
                blocks: [...turn.blocks, { kind: 'system', id: message.id, text: message.text }],
              };
        case 'assistant':
          return {
            ...base,
            blocks: withinDelegation(turn.blocks, message.delegation_id, (list) => [
              ...list,
              { kind: 'text', id: message.id, text: message.text },
            ]),
          };
        case 'tool': {
          const tool = message.tool;
          if (tool === null) {
            return base;
          }
          const call: ToolCallView = {
            call_id: message.id,
            name: tool.name,
            input_summary: tool.input_summary,
            decision: tool.decision,
            reason: tool.reason,
            result_summary: tool.result_summary,
            is_error: tool.is_error,
            finished: true,
          };
          return {
            ...base,
            blocks: withinDelegation(turn.blocks, message.delegation_id, (list) => [
              ...list,
              { kind: 'tool', id: message.id, call },
            ]),
          };
        }
        case 'delegation': {
          const record = message.delegation;
          if (record === null) {
            return base;
          }
          const delegation: DelegationView = {
            delegation_id: record.delegation_id,
            sme: record.sme,
            task: record.task,
            blocks: [],
            status: delegationStatus(record),
            result_summary: record.result_summary,
          };
          return {
            ...base,
            blocks: withinDelegation(turn.blocks, record.parent_delegation_id, (list) => [
              ...list,
              { kind: 'delegation', id: message.id, delegation },
            ]),
          };
        }
        case 'system':
          return {
            ...base,
            blocks: [...turn.blocks, { kind: 'system', id: message.id, text: message.text }],
          };
      }
    });
  }
  return transcript;
}

/**
 * Marks the unfinished tool calls of an ended turn as ended. Delegations run
 * asynchronously and usually outlive the turn that made them, so a running
 * delegation is left running with everything inside it untouched.
 *
 * @param blocks - The blocks.
 * @returns The blocks, nothing left running outside a running delegation.
 */
function settle(blocks: readonly Block[]): readonly Block[] {
  return blocks.map((block): Block => {
    if (block.kind === 'tool' && !block.call.finished) {
      return { ...block, call: { ...block.call, finished: true } };
    }
    if (block.kind === 'delegation' && block.delegation.status !== 'running') {
      return {
        ...block,
        delegation: { ...block.delegation, blocks: settle(block.delegation.blocks) },
      };
    }
    return block;
  });
}

/**
 * Whether an event shows the turn itself at work, so a turn that looked ended
 * is running again. Delegation events and work inside a delegation do not: a
 * delegation outlives its turn, and its late events never reopen it. Queue
 * events concern a message waiting for a turn, never a turn at work.
 *
 * @param event - The event.
 * @returns True when the event sets the turn running.
 */
export function revivesTurn(event: ChatEvent): boolean {
  switch (event.type) {
    case 'turn.started':
      return true;
    case 'message.delta':
    case 'tool.call':
    case 'tool.decision':
    case 'tool.result':
      return event.delegation_id === null;
    case 'message.queued':
    case 'message.delivered':
    case 'message.cancelled':
    case 'delegation.started':
    case 'delegation.completed':
    case 'turn.completed':
    case 'turn.failed':
      return false;
  }
}

/** An event about a message waiting for a turn. */
type QueueEvent = Extract<
  ChatEvent,
  { type: 'message.queued' | 'message.delivered' | 'message.cancelled' }
>;

/** An event about a turn at work. */
type TurnEvent = Exclude<ChatEvent, QueueEvent>;

/**
 * Builds a queued message the server has named.
 *
 * @param id - The queued id.
 * @param text - What it says.
 * @param queuedAt - When it was posted.
 * @returns The queued message.
 */
function newQueued(id: string, text: string, queuedAt: string): QueuedView {
  return {
    id,
    local: false,
    text,
    queued_at: queuedAt,
    state: 'queued',
    turn_id: null,
    cancelling: false,
    error: null,
  };
}

/**
 * Removes a queued message.
 *
 * @param transcript - The conversation.
 * @param id - The queued message's id.
 * @returns The new conversation; the same one when it is not there.
 */
function withoutQueued(transcript: Transcript, id: string): Transcript {
  if (!transcript.queued.some((item) => item.id === id)) {
    return transcript;
  }
  return { ...transcript, queued: transcript.queued.filter((item) => item.id !== id) };
}

/**
 * Changes a queued message.
 *
 * @param transcript - The conversation.
 * @param id - The queued message's id.
 * @param change - What to do to it.
 * @returns The new conversation; the same one when it is not there.
 */
function updateQueued(
  transcript: Transcript,
  id: string,
  change: (item: QueuedView) => QueuedView,
): Transcript {
  if (!transcript.queued.some((item) => item.id === id)) {
    return transcript;
  }
  return {
    ...transcript,
    queued: transcript.queued.map((item) => (item.id === id ? change(item) : item)),
  };
}

/**
 * Hands a delivered message to the turn it started, once that turn is on the
 * page: it becomes the turn's user message and leaves the queue, so it never
 * shows twice.
 *
 * @param transcript - The conversation.
 * @param turnId - The turn.
 * @returns The new conversation.
 */
function absorbDelivered(transcript: Transcript, turnId: string): Transcript {
  const item = transcript.queued.find(
    (entry) => entry.state === 'delivered' && entry.turn_id === turnId,
  );
  if (item === undefined || !transcript.turns.some((turn) => turn.turn_id === turnId)) {
    return transcript;
  }
  return {
    turns: transcript.turns.map((turn) =>
      turn.turn_id === turnId && turn.user === null
        ? { ...turn, user: { text: item.text, created_at: item.queued_at } }
        : turn,
    ),
    queued: transcript.queued.filter((entry) => entry !== item),
  };
}

/**
 * Applies an event about a queued message.
 *
 * @param transcript - The conversation.
 * @param event - The event.
 * @param now - The time it arrived, in milliseconds.
 * @returns The new conversation.
 */
function applyQueueEvent(transcript: Transcript, event: QueueEvent, now: number): Transcript {
  switch (event.type) {
    case 'message.queued': {
      if (transcript.queued.some((item) => item.id === event.queued_id)) {
        return transcript;
      }
      const local = transcript.queued.find((item) => item.local && item.text === event.text);
      if (local !== undefined) {
        return updateQueued(transcript, local.id, (item) => ({
          ...item,
          id: event.queued_id,
          local: false,
        }));
      }
      const sending = transcript.turns.find(
        (turn) => turn.status === 'sending' && turn.user?.text === event.text,
      );
      const queuedAt = sending?.user?.created_at ?? new Date(now).toISOString();
      return {
        turns: transcript.turns.filter((turn) => turn !== sending),
        queued: [...transcript.queued, newQueued(event.queued_id, event.text, queuedAt)],
      };
    }
    case 'message.delivered':
      return absorbDelivered(
        updateQueued(transcript, event.queued_id, (item) => ({
          ...item,
          state: 'delivered',
          turn_id: event.turn_id,
          cancelling: false,
          error: null,
        })),
        event.turn_id,
      );
    case 'message.cancelled':
      return withoutQueued(transcript, event.queued_id);
  }
}

/**
 * Applies one stream event to the conversation.
 *
 * @param transcript - The conversation.
 * @param event - The event.
 * @param now - The time it arrived, in milliseconds.
 * @returns The new conversation.
 */
export function applyEvent(transcript: Transcript, event: ChatEvent, now: number): Transcript {
  switch (event.type) {
    case 'message.queued':
    case 'message.delivered':
    case 'message.cancelled':
      return applyQueueEvent(transcript, event, now);
    default:
      return absorbDelivered(applyTurnEvent(transcript, event, now), event.turn_id);
  }
}

/**
 * Applies one event about a turn at work.
 *
 * @param transcript - The conversation.
 * @param event - The event.
 * @param now - The time it arrived, in milliseconds.
 * @returns The new conversation.
 */
function applyTurnEvent(transcript: Transcript, event: TurnEvent, now: number): Transcript {
  return upsertTurn(transcript, event.turn_id, (turn) => {
    const live: TurnView =
      turn.status === 'running' || !revivesTurn(event)
        ? turn
        : { ...turn, status: 'running', problem: null };
    switch (event.type) {
      case 'turn.started':
        return { ...live, started_at: live.started_at ?? now };
      case 'message.delta':
        return {
          ...live,
          blocks: withinDelegation(live.blocks, event.delegation_id, (list) =>
            appendText(list, `${event.turn_id}:${countBlocks(live.blocks)}`, event.text),
          ),
        };
      case 'tool.call': {
        const blocks = hasCall(live.blocks, event.call_id)
          ? updateCall(live.blocks, event.call_id, (call) => ({
              ...call,
              name: event.name,
              input_summary: event.input_summary,
            }))
          : withinDelegation(live.blocks, event.delegation_id, (list) => [
              ...list,
              {
                kind: 'tool',
                id: `tool:${event.call_id}`,
                call: newCall(event.call_id, event.name, event.input_summary),
              },
            ]);
        return { ...live, blocks };
      }
      case 'tool.decision':
        return {
          ...live,
          blocks: updateCall(
            ensureCall(live.blocks, event.delegation_id, event.call_id),
            event.call_id,
            (call) => ({
              ...call,
              decision: event.decision,
              reason: event.reason,
              finished: call.finished || event.decision === 'denied',
            }),
          ),
        };
      case 'tool.result':
        return {
          ...live,
          blocks: updateCall(
            ensureCall(live.blocks, event.delegation_id, event.call_id),
            event.call_id,
            (call) => ({
              ...call,
              result_summary: event.result_summary,
              is_error: event.is_error,
              finished: true,
            }),
          ),
        };
      case 'delegation.started': {
        const delegation: DelegationView = {
          delegation_id: event.delegation_id,
          sme: event.sme,
          task: event.task,
          blocks: [],
          status: 'running',
          result_summary: null,
        };
        return {
          ...live,
          blocks: withinDelegation(live.blocks, event.parent_delegation_id, (list) => [
            ...list,
            { kind: 'delegation', id: `delegation:${event.delegation_id}`, delegation },
          ]),
        };
      }
      case 'delegation.completed':
        return {
          ...live,
          blocks: updateDelegation(live.blocks, event.delegation_id, (delegation) => ({
            ...delegation,
            status: event.is_error ? 'failed' : 'completed',
            result_summary: event.result_summary,
          })),
        };
      case 'turn.completed':
        return {
          ...live,
          blocks: settle(live.blocks),
          status: live.stop_requested ? 'stopped' : 'completed',
          usage: event.usage,
          cost_usd: event.cost_usd,
          elapsed_ms: live.started_at === null ? null : now - live.started_at,
        };
      case 'turn.failed':
        return {
          ...live,
          blocks: settle(live.blocks),
          status: live.stop_requested ? 'stopped' : 'failed',
          problem: live.stop_requested ? null : event.problem,
          elapsed_ms: live.started_at === null ? null : now - live.started_at,
        };
    }
  });
}

/**
 * Adds the person's message as a turn waiting for the server to accept it.
 *
 * @param transcript - The conversation.
 * @param pendingId - A local id for the turn until the server names it.
 * @param text - What the person wrote.
 * @param createdAt - When they sent it.
 * @returns The new conversation.
 */
export function addPending(
  transcript: Transcript,
  pendingId: string,
  text: string,
  createdAt: string,
): Transcript {
  const turn: TurnView = {
    ...newTurn(pendingId, 'sending'),
    user: { text, created_at: createdAt },
  };
  return { ...transcript, turns: [...transcript.turns, turn] };
}

/**
 * Adds the person's message to the queue, sent while the thread was busy and
 * waiting for the server to accept it.
 *
 * @param transcript - The conversation.
 * @param pendingId - A local id for the message until the server names it.
 * @param text - What the person wrote.
 * @param createdAt - When they sent it.
 * @returns The new conversation.
 */
export function addQueuedPending(
  transcript: Transcript,
  pendingId: string,
  text: string,
  createdAt: string,
): Transcript {
  return {
    ...transcript,
    queued: [...transcript.queued, { ...newQueued(pendingId, text, createdAt), local: true }],
  };
}

/**
 * Starts a turn for a message, or gives an already started turn its message.
 *
 * @param transcript - The conversation.
 * @param turnId - The turn.
 * @param user - The person's message.
 * @param now - The current time, in milliseconds.
 * @returns The new conversation.
 */
function startTurn(
  transcript: Transcript,
  turnId: string,
  user: NonNullable<TurnView['user']>,
  now: number,
): Transcript {
  if (transcript.turns.some((turn) => turn.turn_id === turnId)) {
    return {
      ...transcript,
      turns: transcript.turns.map((turn) =>
        turn.turn_id === turnId ? { ...turn, user: turn.user ?? user } : turn,
      ),
    };
  }
  return {
    ...transcript,
    turns: [...transcript.turns, { ...newTurn(turnId, 'running'), user, started_at: now }],
  };
}

/**
 * Applies the server's answer to a sent message: a pending turn or pending
 * queued message becomes the turn it started, or the message it queued.
 *
 * @param transcript - The conversation.
 * @param pendingId - The local id.
 * @param accepted - The server's answer.
 * @param now - The current time, in milliseconds.
 * @returns The new conversation.
 */
export function acceptPending(
  transcript: Transcript,
  pendingId: string,
  accepted: TurnAccepted,
  now: number,
): Transcript {
  const entry = transcript.queued.find((item) => item.id === pendingId);
  const turn = transcript.turns.find((item) => item.turn_id === pendingId);
  if (accepted.state === 'delivered') {
    if (entry === undefined) {
      return bindPending(transcript, pendingId, accepted.turn_id, now);
    }
    return startTurn(
      withoutQueued(transcript, pendingId),
      accepted.turn_id,
      { text: entry.text, created_at: entry.queued_at },
      now,
    );
  }
  const user = entry === undefined ? turn?.user : { text: entry.text, created_at: entry.queued_at };
  if (user === undefined || user === null) {
    return transcript;
  }
  const rest: Transcript = {
    turns: transcript.turns.filter((item) => item.turn_id !== pendingId),
    queued: transcript.queued.filter((item) => item.id !== pendingId),
  };
  if (rest.queued.some((item) => item.id === accepted.queued_id)) {
    return rest;
  }
  return {
    ...rest,
    queued: [...rest.queued, newQueued(accepted.queued_id, user.text, user.created_at)],
  };
}

/**
 * Gives a pending turn the id the server assigned, merging it into a turn the
 * stream already started under that id.
 *
 * @param transcript - The conversation.
 * @param pendingId - The local id.
 * @param turnId - The server's id.
 * @param now - The current time, in milliseconds.
 * @returns The new conversation.
 */
export function bindPending(
  transcript: Transcript,
  pendingId: string,
  turnId: string,
  now: number,
): Transcript {
  const pending = transcript.turns.find((turn) => turn.turn_id === pendingId);
  if (pending === undefined) {
    return transcript;
  }
  const started = transcript.turns.find((turn) => turn.turn_id === turnId);
  if (started !== undefined) {
    return {
      ...transcript,
      turns: transcript.turns
        .filter((turn) => turn.turn_id !== pendingId)
        .map((turn) =>
          turn.turn_id === turnId ? { ...turn, user: turn.user ?? pending.user } : turn,
        ),
    };
  }
  return {
    ...transcript,
    turns: transcript.turns.map((turn) =>
      turn.turn_id === pendingId
        ? { ...turn, turn_id: turnId, status: 'running', started_at: now }
        : turn,
    ),
  };
}

/**
 * Drops a pending turn or pending queued message the server refused.
 *
 * @param transcript - The conversation.
 * @param pendingId - The local id.
 * @returns The new conversation.
 */
export function dropPending(transcript: Transcript, pendingId: string): Transcript {
  return {
    turns: transcript.turns.filter((turn) => turn.turn_id !== pendingId),
    queued: transcript.queued.filter((item) => item.id !== pendingId),
  };
}

/**
 * Marks a queued message as being cancelled.
 *
 * @param transcript - The conversation.
 * @param queuedId - The queued message.
 * @returns The new conversation.
 */
export function startCancel(transcript: Transcript, queuedId: string): Transcript {
  return updateQueued(transcript, queuedId, (item) => ({ ...item, cancelling: true, error: null }));
}

/**
 * Removes a queued message the server cancelled.
 *
 * @param transcript - The conversation.
 * @param queuedId - The queued message.
 * @returns The new conversation.
 */
export function finishCancel(transcript: Transcript, queuedId: string): Transcript {
  return withoutQueued(transcript, queuedId);
}

/**
 * Keeps a queued message the server would not cancel, with the reason shown
 * beside it until its delivery arrives.
 *
 * @param transcript - The conversation.
 * @param queuedId - The queued message.
 * @param error - Why the cancel failed.
 * @param tooLate - Whether the server said it is already on its way, so it can no longer be cancelled.
 * @returns The new conversation.
 */
export function failCancel(
  transcript: Transcript,
  queuedId: string,
  error: string,
  tooLate = false,
): Transcript {
  return updateQueued(transcript, queuedId, (item) => ({
    ...item,
    state: tooLate && item.state === 'queued' ? 'sending' : item.state,
    cancelling: false,
    error,
  }));
}

/**
 * Marks the running turn as asked to stop.
 *
 * @param transcript - The conversation.
 * @returns The new conversation.
 */
export function requestStop(transcript: Transcript): Transcript {
  return {
    ...transcript,
    turns: transcript.turns.map((turn) =>
      turn.status === 'running' ? { ...turn, stop_requested: true } : turn,
    ),
  };
}

/**
 * The turn still in flight, if any.
 *
 * @param transcript - The conversation.
 * @returns The sending or running turn, or undefined.
 */
export function activeTurn(transcript: Transcript): TurnView | undefined {
  return transcript.turns.find((turn) => turn.status === 'running' || turn.status === 'sending');
}

/**
 * Whether a delegation is still at work anywhere in a tree.
 *
 * @param blocks - The blocks.
 * @returns True when one is running.
 */
function hasRunningDelegation(blocks: readonly Block[]): boolean {
  return blocks.some(
    (block) =>
      block.kind === 'delegation' &&
      (block.delegation.status === 'running' || hasRunningDelegation(block.delegation.blocks)),
  );
}

/**
 * Whether the thread is at work: a turn in flight or a delegation still running.
 *
 * @param transcript - The conversation.
 * @returns True while either is under way.
 */
export function isWorking(transcript: Transcript): boolean {
  return (
    activeTurn(transcript) !== undefined ||
    transcript.turns.some((turn) => hasRunningDelegation(turn.blocks))
  );
}

/**
 * Whether a message sent now waits in the queue: a turn is in flight, or
 * messages are already waiting ahead of it.
 *
 * @param transcript - The conversation.
 * @returns True when a new message would be queued.
 */
export function sendsQueue(transcript: Transcript): boolean {
  return activeTurn(transcript) !== undefined || transcript.queued.length > 0;
}

/** What a run of sibling delegations adds up to, for its one-line summary. */
export interface DelegationSummary {
  running: readonly SmeRef[];
  finished: readonly SmeRef[];
  failed: number;
  denied: number;
}

/**
 * Counts the denied tool calls anywhere in a tree.
 *
 * @param blocks - The blocks.
 * @returns How many the policy denied.
 */
export function countDenied(blocks: readonly Block[]): number {
  return blocks.reduce((total, block) => {
    if (block.kind === 'tool') {
      return total + (block.call.decision === 'denied' ? 1 : 0);
    }
    if (block.kind === 'delegation') {
      return total + countDenied(block.delegation.blocks);
    }
    return total;
  }, 0);
}

/**
 * Summarises a run of sibling delegations.
 *
 * @param delegations - The delegations, in order.
 * @returns Who is still working, who finished, and what went wrong.
 */
export function summarizeDelegations(delegations: readonly DelegationView[]): DelegationSummary {
  return {
    running: delegations.filter((item) => item.status === 'running').map((item) => item.sme),
    finished: delegations.filter((item) => item.status !== 'running').map((item) => item.sme),
    failed: delegations.filter((item) => item.status === 'failed').length,
    denied: delegations.reduce((total, item) => total + countDenied(item.blocks), 0),
  };
}

/** Blocks as drawn: consecutive delegations gathered into one group. */
export type DisplayBlock =
  | Exclude<Block, { kind: 'delegation' }>
  | { kind: 'delegations'; id: string; delegations: readonly DelegationView[] };

/**
 * Gathers consecutive delegations into groups, leaving other blocks alone.
 *
 * @param blocks - The blocks, in order.
 * @returns The blocks to draw.
 */
export function groupBlocks(blocks: readonly Block[]): readonly DisplayBlock[] {
  const out: DisplayBlock[] = [];
  for (const block of blocks) {
    if (block.kind !== 'delegation') {
      out.push(block);
      continue;
    }
    const last = out[out.length - 1];
    if (last?.kind === 'delegations') {
      out[out.length - 1] = { ...last, delegations: [...last.delegations, block.delegation] };
    } else {
      out.push({ kind: 'delegations', id: block.id, delegations: [block.delegation] });
    }
  }
  return out;
}
