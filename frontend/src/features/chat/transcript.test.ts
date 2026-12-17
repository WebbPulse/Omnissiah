import { describe, expect, it } from 'vitest';

import type { ChatEvent, ChatMessage } from '../../api/chat';
import {
  activeTurn,
  addPending,
  applyEvent,
  bindPending,
  countDenied,
  dropPending,
  EMPTY_TRANSCRIPT,
  fromHistory,
  groupBlocks,
  requestStop,
  summarizeDelegations,
  type Block,
  type DelegationView,
  type Transcript,
} from './transcript';

const PAYMENTS = { id: 'team-pay', name: 'Payments', kind: 'team' as const };
const CHECKOUT = { id: 'proj-checkout', name: 'Checkout API', kind: 'project' as const };

function message(overrides: Partial<ChatMessage>): ChatMessage {
  return {
    id: 'm',
    role: 'assistant',
    text: '',
    tool: null,
    delegation: null,
    delegation_id: null,
    created_at: '2026-12-01T10:00:00Z',
    turn_id: 'turn-1',
    usage: null,
    cost_usd: null,
    ...overrides,
  };
}

function play(events: readonly ChatEvent[], start: Transcript = EMPTY_TRANSCRIPT): Transcript {
  return events.reduce(
    (transcript, event, index) => applyEvent(transcript, event, 1000 + index * 100),
    start,
  );
}

function onlyTurn(transcript: Transcript) {
  expect(transcript.turns).toHaveLength(1);
  const turn = transcript.turns[0];
  if (turn === undefined) {
    throw new Error('no turn');
  }
  return turn;
}

function delegationAt(blocks: readonly Block[], index: number): DelegationView {
  const block = blocks[index];
  if (block?.kind !== 'delegation') {
    throw new Error(`block ${index} is not a delegation`);
  }
  return block.delegation;
}

describe('fromHistory', () => {
  it('groups messages into turns and nests delegations by parent', () => {
    const transcript = fromHistory([
      message({ id: 'u1', role: 'user', text: 'Ship the fix' }),
      message({
        id: 'd1',
        role: 'delegation',
        delegation: {
          delegation_id: 'del-1',
          parent_delegation_id: null,
          sme: PAYMENTS,
          task: 'Find the bug',
          result_summary: 'Found it',
          is_error: false,
          status: 'answered',
        },
      }),
      message({
        id: 'd2',
        role: 'delegation',
        delegation: {
          delegation_id: 'del-2',
          parent_delegation_id: 'del-1',
          sme: CHECKOUT,
          task: 'Patch it',
          result_summary: 'Could not patch',
          is_error: true,
          status: 'answered',
        },
      }),
      message({
        id: 't1',
        role: 'tool',
        delegation_id: 'del-2',
        tool: {
          name: 'Bash',
          input_summary: 'rm -rf /',
          decision: 'denied',
          reason: 'Destructive command',
          result_summary: null,
          is_error: false,
        },
      }),
      message({ id: 'a1', role: 'assistant', text: 'Done.', cost_usd: 0.02 }),
      message({ id: 'u2', role: 'user', text: 'Next', turn_id: 'turn-2' }),
    ]);

    expect(transcript.turns.map((turn) => turn.turn_id)).toEqual(['turn-1', 'turn-2']);
    const first = transcript.turns[0];
    expect(first?.user?.text).toBe('Ship the fix');
    expect(first?.status).toBe('completed');
    expect(first?.cost_usd).toBe(0.02);
    const outer = delegationAt(first?.blocks ?? [], 0);
    expect(outer.sme.name).toBe('Payments');
    expect(outer.status).toBe('completed');
    const inner = delegationAt(outer.blocks, 0);
    expect(inner.status).toBe('failed');
    expect(inner.blocks[0]).toMatchObject({
      kind: 'tool',
      call: { call_id: 't1', decision: 'denied', reason: 'Destructive command', finished: true },
    });
    expect(first?.blocks[1]).toMatchObject({ kind: 'text', text: 'Done.' });
  });

  it('keeps a second user message in a turn as a system note', () => {
    const turn = onlyTurn(
      fromHistory([
        message({ id: 'u1', role: 'user', text: 'Hi' }),
        message({ id: 'u2', role: 'user', text: 'Also this' }),
      ]),
    );
    expect(turn.blocks).toEqual([{ kind: 'system', id: 'u2', text: 'Also this' }]);
  });

  it('keeps a delegation whose reply is still to come running', () => {
    const turn = onlyTurn(
      fromHistory([
        message({ id: 'u1', role: 'user', text: 'Ship the fix' }),
        message({
          id: 'd1',
          role: 'delegation',
          delegation: {
            delegation_id: 'del-1',
            parent_delegation_id: null,
            sme: PAYMENTS,
            task: 'Find the bug',
            result_summary: null,
            is_error: false,
            status: 'open',
          },
        }),
      ]),
    );
    expect(turn.status).toBe('completed');
    expect(delegationAt(turn.blocks, 0).status).toBe('running');
  });
});

describe('applyEvent', () => {
  it('streams text, nested delegations and tool calls into place', () => {
    const turn = onlyTurn(
      play([
        { type: 'turn.started', turn_id: 'turn-1' },
        { type: 'message.delta', turn_id: 'turn-1', delegation_id: null, text: 'Let me ' },
        { type: 'message.delta', turn_id: 'turn-1', delegation_id: null, text: 'check.' },
        {
          type: 'delegation.started',
          turn_id: 'turn-1',
          delegation_id: 'del-1',
          parent_delegation_id: null,
          sme: PAYMENTS,
          task: 'Look at refunds',
        },
        {
          type: 'delegation.started',
          turn_id: 'turn-1',
          delegation_id: 'del-2',
          parent_delegation_id: 'del-1',
          sme: CHECKOUT,
          task: 'Read the handler',
        },
        {
          type: 'tool.call',
          turn_id: 'turn-1',
          delegation_id: 'del-2',
          call_id: 'c1',
          name: 'Read',
          input_summary: 'refunds.py',
        },
        {
          type: 'tool.decision',
          turn_id: 'turn-1',
          delegation_id: 'del-2',
          call_id: 'c1',
          decision: 'allowed',
          reason: null,
        },
        {
          type: 'tool.result',
          turn_id: 'turn-1',
          delegation_id: 'del-2',
          call_id: 'c1',
          result_summary: '120 lines',
          is_error: false,
        },
        {
          type: 'message.delta',
          turn_id: 'turn-1',
          delegation_id: 'del-2',
          text: 'The handler is fine.',
        },
        {
          type: 'delegation.completed',
          turn_id: 'turn-1',
          delegation_id: 'del-2',
          result_summary: 'Fine',
          is_error: false,
        },
      ]),
    );

    expect(turn.status).toBe('running');
    expect(turn.started_at).toBe(1000);
    expect(turn.blocks[0]).toMatchObject({ kind: 'text', text: 'Let me check.' });
    const outer = delegationAt(turn.blocks, 1);
    expect(outer.status).toBe('running');
    const inner = delegationAt(outer.blocks, 0);
    expect(inner.status).toBe('completed');
    expect(inner.result_summary).toBe('Fine');
    expect(inner.blocks[0]).toMatchObject({
      kind: 'tool',
      call: { name: 'Read', decision: 'allowed', result_summary: '120 lines', finished: true },
    });
    expect(inner.blocks[1]).toMatchObject({ kind: 'text', text: 'The handler is fine.' });
  });

  it('finishes a denied call and counts it', () => {
    const turn = onlyTurn(
      play([
        {
          type: 'delegation.started',
          turn_id: 'turn-1',
          delegation_id: 'del-1',
          parent_delegation_id: null,
          sme: PAYMENTS,
          task: 'Clean up',
        },
        {
          type: 'tool.decision',
          turn_id: 'turn-1',
          delegation_id: 'del-1',
          call_id: 'c9',
          decision: 'denied',
          reason: 'Outside the sandbox',
        },
      ]),
    );
    const delegation = delegationAt(turn.blocks, 0);
    expect(delegation.blocks[0]).toMatchObject({
      kind: 'tool',
      call: { call_id: 'c9', decision: 'denied', reason: 'Outside the sandbox', finished: true },
    });
    expect(countDenied(turn.blocks)).toBe(1);
    expect(summarizeDelegations([delegation])).toEqual({
      running: [PAYMENTS],
      finished: [],
      failed: 0,
      denied: 1,
    });
  });

  it('records usage and leaves a running delegation running when the turn completes', () => {
    const turn = onlyTurn(
      play([
        { type: 'turn.started', turn_id: 'turn-1' },
        {
          type: 'delegation.started',
          turn_id: 'turn-1',
          delegation_id: 'del-1',
          parent_delegation_id: null,
          sme: PAYMENTS,
          task: 'Work',
        },
        {
          type: 'turn.completed',
          turn_id: 'turn-1',
          usage: {
            input_tokens: 1200,
            output_tokens: 300,
            cache_read_input_tokens: null,
            cache_creation_input_tokens: null,
          },
          cost_usd: 0.05,
        },
      ]),
    );
    expect(turn.status).toBe('completed');
    expect(turn.cost_usd).toBe(0.05);
    expect(turn.usage?.input_tokens).toBe(1200);
    expect(turn.elapsed_ms).toBe(200);
    expect(delegationAt(turn.blocks, 0).status).toBe('running');
  });

  const ended: readonly ChatEvent[] = [
    {
      type: 'turn.completed',
      turn_id: 'turn-1',
      usage: null,
      cost_usd: null,
    },
    {
      type: 'turn.failed',
      turn_id: 'turn-1',
      problem: { type: null, title: 'Boom', status: null, detail: null },
    },
  ];

  it.each(ended)('keeps a running delegation and its tool calls running after $type', (end) => {
    const turn = onlyTurn(
      play([
        { type: 'turn.started', turn_id: 'turn-1' },
        {
          type: 'tool.call',
          turn_id: 'turn-1',
          delegation_id: null,
          call_id: 'root-call',
          name: 'Read',
          input_summary: 'notes.md',
        },
        {
          type: 'delegation.started',
          turn_id: 'turn-1',
          delegation_id: 'del-1',
          parent_delegation_id: null,
          sme: PAYMENTS,
          task: 'Work',
        },
        {
          type: 'tool.call',
          turn_id: 'turn-1',
          delegation_id: 'del-1',
          call_id: 'inner-call',
          name: 'Grep',
          input_summary: 'refund',
        },
        end,
      ]),
    );
    expect(turn.status).toBe(end.type === 'turn.completed' ? 'completed' : 'failed');
    expect(turn.blocks[0]).toMatchObject({ kind: 'tool', call: { finished: true } });
    const delegation = delegationAt(turn.blocks, 1);
    expect(delegation.status).toBe('running');
    expect(delegation.blocks[0]).toMatchObject({
      kind: 'tool',
      call: { call_id: 'inner-call', finished: false },
    });
  });

  it('applies a late delegation result without reopening the ended turn', () => {
    const turn = onlyTurn(
      play([
        { type: 'turn.started', turn_id: 'turn-1' },
        {
          type: 'delegation.started',
          turn_id: 'turn-1',
          delegation_id: 'del-1',
          parent_delegation_id: null,
          sme: PAYMENTS,
          task: 'Work',
        },
        { type: 'turn.completed', turn_id: 'turn-1', usage: null, cost_usd: null },
        {
          type: 'tool.result',
          turn_id: 'turn-1',
          delegation_id: 'del-1',
          call_id: 'c1',
          result_summary: 'ok',
          is_error: false,
        },
        {
          type: 'delegation.completed',
          turn_id: 'turn-1',
          delegation_id: 'del-1',
          result_summary: 'Done',
          is_error: false,
        },
      ]),
    );
    expect(turn.status).toBe('completed');
    const delegation = delegationAt(turn.blocks, 0);
    expect(delegation.status).toBe('completed');
    expect(delegation.result_summary).toBe('Done');
    expect(delegation.blocks[0]).toMatchObject({ kind: 'tool', call: { finished: true } });
  });

  it('keeps the problem of a failed turn', () => {
    const problem = { type: null, title: 'Budget exceeded', status: 402, detail: 'Over the cap' };
    const turn = onlyTurn(play([{ type: 'turn.failed', turn_id: 'turn-1', problem }]));
    expect(turn.status).toBe('failed');
    expect(turn.problem).toEqual(problem);
  });

  it('marks a turn stopped when a stop was requested', () => {
    const started = play([{ type: 'turn.started', turn_id: 'turn-1' }]);
    const turn = onlyTurn(
      play(
        [
          {
            type: 'turn.failed',
            turn_id: 'turn-1',
            problem: { type: null, title: 'Interrupted', status: null, detail: null },
          },
        ],
        requestStop(started),
      ),
    );
    expect(turn.status).toBe('stopped');
    expect(turn.problem).toBeNull();
  });
});

describe('pending turns', () => {
  it('binds a pending turn to the server id', () => {
    const pending = addPending(EMPTY_TRANSCRIPT, 'local-1', 'Hello', '2026-12-01T10:00:00Z');
    expect(activeTurn(pending)?.status).toBe('sending');
    const bound = onlyTurn(bindPending(pending, 'local-1', 'turn-1', 5000));
    expect(bound).toMatchObject({ turn_id: 'turn-1', status: 'running', started_at: 5000 });
    expect(bound.user?.text).toBe('Hello');
  });

  it('merges into a turn the stream already started', () => {
    const pending = addPending(EMPTY_TRANSCRIPT, 'local-1', 'Hello', '2026-12-01T10:00:00Z');
    const streamed = play(
      [{ type: 'message.delta', turn_id: 'turn-1', delegation_id: null, text: 'Hi' }],
      pending,
    );
    const turn = onlyTurn(bindPending(streamed, 'local-1', 'turn-1', 5000));
    expect(turn.user?.text).toBe('Hello');
    expect(turn.blocks[0]).toMatchObject({ kind: 'text', text: 'Hi' });
  });

  it('drops a refused turn', () => {
    const pending = addPending(EMPTY_TRANSCRIPT, 'local-1', 'Hello', '2026-12-01T10:00:00Z');
    expect(dropPending(pending, 'local-1').turns).toEqual([]);
    expect(activeTurn(EMPTY_TRANSCRIPT)).toBeUndefined();
  });
});

describe('groupBlocks', () => {
  it('gathers consecutive delegations only', () => {
    const delegation = (id: string): Block => ({
      kind: 'delegation',
      id,
      delegation: {
        delegation_id: id,
        sme: PAYMENTS,
        task: '',
        blocks: [],
        status: 'completed',
        result_summary: null,
      },
    });
    const grouped = groupBlocks([
      delegation('a'),
      delegation('b'),
      { kind: 'text', id: 't', text: 'between' },
      delegation('c'),
    ]);
    expect(grouped.map((block) => block.kind)).toEqual(['delegations', 'text', 'delegations']);
    const first = grouped[0];
    expect(first?.kind === 'delegations' ? first.delegations.length : 0).toBe(2);
  });
});
