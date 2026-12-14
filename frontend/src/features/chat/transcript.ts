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
  SmeRef,
  ToolDecision,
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

/** The whole conversation. */
export interface Transcript {
  turns: readonly TurnView[];
}

/** A conversation with nothing in it. */
export const EMPTY_TRANSCRIPT: Transcript = { turns: [] };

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
    return { turns: [...transcript.turns, change(newTurn(turnId, 'running'))] };
  }
  const existing = transcript.turns[index];
  if (existing === undefined) {
    return transcript;
  }
  const turns = [...transcript.turns];
  turns[index] = change(existing);
  return { turns };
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
 * Builds the conversation from the stored history, grouping items by turn.
 *
 * @param messages - The history, in order.
 * @returns The conversation, every turn finished.
 */
export function fromHistory(messages: readonly ChatMessage[]): Transcript {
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
 * delegation outlives its turn, and its late events never reopen it.
 *
 * @param event - The event.
 * @returns True when the event sets the turn running.
 */
function revivesTurn(event: ChatEvent): boolean {
  switch (event.type) {
    case 'turn.started':
      return true;
    case 'message.delta':
    case 'tool.call':
    case 'tool.decision':
    case 'tool.result':
      return event.delegation_id === null;
    case 'delegation.started':
    case 'delegation.completed':
    case 'turn.completed':
    case 'turn.failed':
      return false;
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
  return { turns: [...transcript.turns, turn] };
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
      turns: transcript.turns
        .filter((turn) => turn.turn_id !== pendingId)
        .map((turn) =>
          turn.turn_id === turnId ? { ...turn, user: turn.user ?? pending.user } : turn,
        ),
    };
  }
  return {
    turns: transcript.turns.map((turn) =>
      turn.turn_id === pendingId
        ? { ...turn, turn_id: turnId, status: 'running', started_at: now }
        : turn,
    ),
  };
}

/**
 * Drops a pending turn the server refused.
 *
 * @param transcript - The conversation.
 * @param pendingId - The local id.
 * @returns The new conversation.
 */
export function dropPending(transcript: Transcript, pendingId: string): Transcript {
  return { turns: transcript.turns.filter((turn) => turn.turn_id !== pendingId) };
}

/**
 * Marks the running turn as asked to stop.
 *
 * @param transcript - The conversation.
 * @returns The new conversation.
 */
export function requestStop(transcript: Transcript): Transcript {
  return {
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
