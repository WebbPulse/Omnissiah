import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { useState, type ReactElement } from 'react';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';

import { ChatApiError, type ChatEvent } from '../../api/chat';
import { ChatScreen } from './ChatScreen';
import { FakeChatApi, node, thread } from './fixtures';

const PAYMENTS = { id: 'team-pay', name: 'Payments', kind: 'team' as const };
const CHECKOUT = { id: 'proj-checkout', name: 'Checkout API', kind: 'project' as const };

let api: FakeChatApi;
let startThread: string | null;
let openThreadId: string | null;

beforeEach(() => {
  startThread = null;
  openThreadId = null;
  api = new FakeChatApi();
});

afterEach(() => {
  cleanup();
});

function Harness(): ReactElement {
  const [threadId, setThreadId] = useState<string | null>(startThread);
  openThreadId = threadId;
  return (
    <ChatScreen
      api={api}
      assistantName="Omnissiah"
      treePollMs={60_000}
      threadId={threadId}
      onThreadChange={setThreadId}
    />
  );
}

function show(): void {
  render(<Harness />);
}

function input(): HTMLTextAreaElement {
  const field = screen.getByLabelText('Message');
  if (!(field instanceof HTMLTextAreaElement)) {
    throw new Error('the composer is not a textarea');
  }
  return field;
}

function type(text: string): void {
  fireEvent.change(input(), { target: { value: text } });
  fireEvent.keyDown(input(), { key: 'Enter' });
}

function emit(threadId: string, ...events: ChatEvent[]): void {
  act(() => {
    for (const event of events) {
      api.emit(threadId, event);
    }
  });
}

async function openThread(id: string): Promise<void> {
  api.threads = [thread(id, 'Refunds')];
  startThread = id;
  show();
  await screen.findByRole('heading', { name: 'Refunds' });
  await waitFor(() => {
    expect(api.callsTo('listMessages')).toHaveLength(1);
  });
  act(() => {
    api.status(id, 'open');
  });
}

async function sendAndStart(threadId: string, text: string): Promise<void> {
  type(text);
  await waitFor(() => {
    expect(api.callsTo('sendMessage')).toEqual([[threadId, text]]);
  });
  emit(threadId, { type: 'turn.started', turn_id: 'turn-1' });
}

describe('ChatScreen', () => {
  it('starts a thread from the first message and sends it', async () => {
    show();
    expect(await screen.findByText('What should we work on?')).toBeTruthy();
    type('Fix the refund bug');

    await waitFor(() => {
      expect(api.callsTo('createThread')).toEqual([['Fix the refund bug']]);
    });
    await screen.findByRole('heading', { name: 'Fix the refund bug' });
    act(() => {
      api.status('t-new-1', 'open');
    });
    await waitFor(() => {
      expect(api.callsTo('sendMessage')).toEqual([['t-new-1', 'Fix the refund bug']]);
    });
    expect(openThreadId).toBe('t-new-1');
    expect(input().value).toBe('');
  });

  it('shows delegations as one quiet line that expands into the nested work', async () => {
    await openThread('t1');
    await sendAndStart('t1', 'Why do refunds fail?');
    emit(
      't1',
      { type: 'message.delta', turn_id: 'turn-1', delegation_id: null, text: 'Checking.' },
      {
        type: 'delegation.started',
        turn_id: 'turn-1',
        delegation_id: 'del-1',
        parent_delegation_id: null,
        sme: PAYMENTS,
        task: 'Find why refunds fail',
      },
    );
    const line = screen.getByRole('button', { name: /Asking Payments…/ });
    expect(line.getAttribute('aria-expanded')).toBe('false');

    emit(
      't1',
      {
        type: 'delegation.started',
        turn_id: 'turn-1',
        delegation_id: 'del-2',
        parent_delegation_id: 'del-1',
        sme: CHECKOUT,
        task: 'Read the refund handler',
      },
      {
        type: 'tool.call',
        turn_id: 'turn-1',
        delegation_id: 'del-2',
        call_id: 'c1',
        name: 'Bash',
        input_summary: 'git push --force',
      },
      {
        type: 'tool.decision',
        turn_id: 'turn-1',
        delegation_id: 'del-2',
        call_id: 'c1',
        decision: 'denied',
        reason: 'Force pushes are not allowed',
      },
      {
        type: 'delegation.completed',
        turn_id: 'turn-1',
        delegation_id: 'del-2',
        result_summary: 'Handler looks fine',
        is_error: false,
      },
      {
        type: 'delegation.completed',
        turn_id: 'turn-1',
        delegation_id: 'del-1',
        result_summary: 'A missing **idempotency key**',
        is_error: false,
      },
    );

    const done = screen.getByRole('button', { name: /Consulted Payments/ });
    expect(done.textContent).toContain('call denied by policy');
    expect(screen.queryByText('Find why refunds fail')).toBeNull();

    fireEvent.click(done);
    expect(done.getAttribute('aria-expanded')).toBe('true');
    const payments = screen.getByRole('region', { name: 'Payments' });
    expect(within(payments).getByText('Find why refunds fail')).toBeTruthy();
    expect(within(payments).getByText('idempotency key').tagName).toBe('STRONG');

    fireEvent.click(within(payments).getByRole('button', { name: /Consulted Checkout API/ }));
    const checkout = screen.getByRole('region', { name: 'Checkout API' });
    expect(within(checkout).getByRole('note').textContent).toContain(
      'Force pushes are not allowed',
    );
    expect(within(checkout).getByText('Denied by policy')).toBeTruthy();
  });

  it('streams the text and tools of a running delegation before its answer', async () => {
    await openThread('t1');
    await sendAndStart('t1', 'Can we ship refunds?');
    emit('t1', {
      type: 'delegation.started',
      turn_id: 'turn-1',
      delegation_id: 'ask-pay',
      parent_delegation_id: null,
      sme: PAYMENTS,
      task: 'Is the refund fix merged?',
    });
    fireEvent.click(screen.getByRole('button', { name: /Asking Payments…/ }));
    const payments = screen.getByRole('region', { name: 'Payments' });
    expect(within(payments).getByText('Is the refund fix merged?')).toBeTruthy();
    expect(within(payments).getByLabelText('Payments is working')).toBeTruthy();

    emit(
      't1',
      { type: 'message.delta', turn_id: 'turn-1', delegation_id: 'ask-pay', text: 'Checking ' },
      { type: 'message.delta', turn_id: 'turn-1', delegation_id: 'ask-pay', text: 'the PR.' },
      {
        type: 'tool.call',
        turn_id: 'turn-1',
        delegation_id: 'ask-pay',
        call_id: 'c1',
        name: 'Grep',
        input_summary: 'refund',
      },
    );
    expect(within(payments).getByText('Checking the PR.')).toBeTruthy();
    expect(within(payments).getByLabelText('Running Grep')).toBeTruthy();
    expect(within(payments).queryByText('Result')).toBeNull();

    emit(
      't1',
      {
        type: 'tool.result',
        turn_id: 'turn-1',
        delegation_id: 'ask-pay',
        call_id: 'c1',
        result_summary: '2 matches',
        is_error: false,
      },
      {
        type: 'delegation.completed',
        turn_id: 'turn-1',
        delegation_id: 'ask-pay',
        result_summary: 'Merged on Tuesday.',
        is_error: false,
      },
    );
    expect(screen.getByRole('button', { name: /Consulted Payments/ })).toBeTruthy();
    expect(within(payments).queryByLabelText('Running Grep')).toBeNull();
    expect(within(payments).getByText('Result')).toBeTruthy();
    expect(within(payments).getByText('Merged on Tuesday.')).toBeTruthy();
  });

  it('shows cost and usage once a turn completes', async () => {
    await openThread('t1');
    await sendAndStart('t1', 'Hello');
    emit(
      't1',
      { type: 'message.delta', turn_id: 'turn-1', delegation_id: null, text: 'Hi there.' },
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
    );
    const usage = screen.getByLabelText('Turn usage');
    expect(usage.textContent).toMatch(/^\$0\.0500 · 1\.2k in · 300 out · /);
    expect(api.callsTo('listThreads').length).toBeGreaterThan(1);
  });

  it('stops the running turn from the button and from Escape', async () => {
    await openThread('t1');
    await sendAndStart('t1', 'Long job');

    fireEvent.click(screen.getByRole('button', { name: /Stop/ }));
    expect(api.callsTo('stopTurn')).toEqual([['t1']]);
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(api.callsTo('stopTurn')).toHaveLength(2);

    emit('t1', {
      type: 'turn.failed',
      turn_id: 'turn-1',
      problem: { type: null, title: 'Interrupted', status: null, detail: null },
    });
    expect(screen.getByText('Stopped')).toBeTruthy();
    expect(screen.queryByRole('button', { name: /Stop/ })).toBeNull();
  });

  it('shows the problem detail of a failed turn', async () => {
    await openThread('t1');
    await sendAndStart('t1', 'Spend a lot');
    emit('t1', {
      type: 'turn.failed',
      turn_id: 'turn-1',
      problem: {
        type: null,
        title: 'Budget exceeded',
        status: 402,
        detail: 'The daily cap of $5.00 was reached.',
      },
    });
    const failure = screen.getByText('Budget exceeded').closest('[role="alert"]');
    expect(failure?.textContent).toContain('The daily cap of $5.00 was reached.');
  });

  it('restores the draft and explains a refused message', async () => {
    api.sendFailure = new ChatApiError('Omnissiah is paused.', 423, {
      type: null,
      title: 'Paused',
      status: 423,
      detail: 'Omnissiah is paused.',
    });
    await openThread('t1');
    type('Are you there?');

    const notice = await screen.findByText('Paused');
    expect(notice.closest('[role="alert"]')?.textContent).toContain('Omnissiah is paused.');
    expect(input().value).toBe('Are you there?');
    await waitFor(() => {
      expect(api.callsTo('getTree').length).toBeGreaterThan(1);
    });
  });

  it('locks the composer while Omnissiah is paused', async () => {
    api.tree = node('root', 'hub', 'root', [], { state: 'paused', state_reason: 'Budget reached' });
    show();
    const status = await screen.findByText(/Omnissiah is paused, so it cannot take new messages/);
    expect(status.textContent).toContain('Reason: Budget reached');
    expect(input().disabled).toBe(true);
    expect(document.body.textContent).not.toMatch(/\bhub\b|\broot\b/i);
  });

  it('keeps the expert tree hidden until asked', async () => {
    show();
    await waitFor(() => {
      expect(api.callsTo('getTree')).toHaveLength(1);
    });
    expect(screen.queryByRole('tree')).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Show experts' }));
    const panel = screen.getByRole('complementary', { name: 'Who Omnissiah can consult' });
    expect(within(panel).getByRole('treeitem', { name: 'Payments' })).toBeTruthy();
    expect(within(panel).getByText('Paused')).toBeTruthy();

    fireEvent.click(within(panel).getByRole('button', { name: 'Hide experts' }));
    expect(screen.queryByRole('tree')).toBeNull();
  });

  it('renames a thread', async () => {
    api.threads = [thread('t1', 'Old name')];
    show();
    fireEvent.click(await screen.findByRole('button', { name: 'Rename Old name' }));
    const field = screen.getByLabelText('Thread title');
    fireEvent.change(field, { target: { value: 'Refund bug' } });
    fireEvent.submit(field);

    await waitFor(() => {
      expect(api.callsTo('renameThread')).toEqual([['t1', 'Refund bug']]);
    });
    expect(await screen.findByText('Refund bug')).toBeTruthy();
  });

  it('opens a new thread with Alt+N', async () => {
    await openThread('t1');
    fireEvent.keyDown(window, { key: 'n', code: 'KeyN', altKey: true });
    expect(await screen.findByRole('heading', { name: 'New thread' })).toBeTruthy();
    expect(openThreadId).toBeNull();
  });
});
