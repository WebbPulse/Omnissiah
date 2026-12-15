import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { useState, type ReactElement } from 'react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';

import { ChatApiError, type ChatEvent, type QueuedMessage } from '../../api/chat';
import { createApis, defaultAppConfig } from '../../data/apis';
import { ApiProvider } from '../../data/ApiProvider';
import { ShellSlotsContext, type ShellSlotsValue } from '../../shell/shellSlots';
import { jsonFetch } from '../../test/renderWithApp';
import { clearPolledQueryCache } from '../../vendor/webbpulse-api-client/src/react';
import { ChatScreen } from './ChatScreen';
import { FakeChatApi, node, thread } from './fixtures';

const PAYMENTS = { id: 'team-pay', name: 'Payments', kind: 'team' as const };
const CHECKOUT = { id: 'proj-checkout', name: 'Checkout API', kind: 'project' as const };
const AGENTS = {
  as_of: '2026-12-10T12:00:00Z',
  kill_switch: null,
  agents: [],
  swarm: { smes: 0, subagents: 0, queued: 0, running: 0, finished: 0, failed: 0, total: 0 },
};

let api: FakeChatApi;
let startThread: string | null;
let openThreadId: string | null;
let inspectorTarget: HTMLElement;

beforeEach(() => {
  clearPolledQueryCache();
  startThread = null;
  openThreadId = null;
  api = new FakeChatApi();
  inspectorTarget = document.createElement('aside');
  inspectorTarget.setAttribute('aria-label', 'Inspector');
  document.body.append(inspectorTarget);
});

afterEach(() => {
  cleanup();
  inspectorTarget.remove();
});

function Harness(): ReactElement {
  const [threadId, setThreadId] = useState<string | null>(startThread);
  const [inspectOpen, setInspectOpen] = useState(false);
  openThreadId = threadId;
  return (
    <ChatScreen
      api={api}
      assistantName="Omnissiah"
      threadId={threadId}
      onThreadChange={setThreadId}
      inspectOpen={inspectOpen}
      onInspectChange={setInspectOpen}
    />
  );
}

function show(): void {
  const apis = { ...createApis('/api', jsonFetch({ '/agents': AGENTS }).fetch), chat: api };
  const slots: ShellSlotsValue = {
    actionsTarget: null,
    inspectorTarget,
    claimInspector: () => () => undefined,
    setBreadcrumbs: () => undefined,
  };
  render(
    <ApiProvider apis={apis} config={defaultAppConfig()}>
      <ShellSlotsContext value={slots}>
        <MemoryRouter>
          <Harness />
        </MemoryRouter>
      </ShellSlotsContext>
    </ApiProvider>,
  );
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

function waiting(id: string, text: string): QueuedMessage {
  return { id, text, queued_at: '2026-12-01T10:01:00Z', state: 'queued', turn_id: null };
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

  it('offers a retry when no root agent is serving', async () => {
    api.sendFailure = new ChatApiError('Omnissiah is not running.', 503, {
      type: null,
      title: 'Not running',
      status: 503,
      detail: 'Start omnissiah up first.',
    });
    await openThread('t1');
    type('Are you up?');

    const notice = (await screen.findByText('Not running')).closest('[role="alert"]');
    expect(notice?.textContent).toContain('Start omnissiah up first.');
    expect(input().value).toBe('Are you up?');

    api.sendFailure = null;
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => {
      expect(api.callsTo('sendMessage')).toHaveLength(2);
    });
    expect(screen.queryByText('Not running')).toBeNull();
  });

  it('links a budget refusal to the budgets page', async () => {
    api.sendFailure = new ChatApiError('Turn blocked', 423, {
      type: null,
      title: 'Turn blocked',
      status: 423,
      detail: 'The daily budget for this scope is spent.',
    });
    await openThread('t1');
    type('One more thing');

    const notice = (await screen.findByText('Turn blocked')).closest('[role="alert"]');
    if (!(notice instanceof HTMLElement)) {
      throw new Error('the notice is not an alert');
    }
    const link = within(notice).getByRole('link', { name: 'Review budgets' });
    expect(link.getAttribute('href')).toBe('/budgets');
  });

  it('keeps the inspector closed until asked', async () => {
    show();
    await waitFor(() => {
      expect(api.callsTo('getTree')).toHaveLength(1);
    });
    expect(screen.queryByRole('tree')).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Show inspector' }));
    const tree = await within(inspectorTarget).findByRole('tree', { name: 'Experts' });
    expect(within(tree).getByRole('treeitem', { name: 'Omnissiah' })).toBeTruthy();
    expect(within(tree).getByRole('treeitem', { name: 'Payments' })).toBeTruthy();
    expect(within(tree).getByText('Paused')).toBeTruthy();
    expect(
      within(inspectorTarget).getByText('Omnissiah answered without asking anyone.'),
    ).toBeTruthy();

    fireEvent.click(within(inspectorTarget).getByRole('button', { name: 'Hide inspector' }));
    expect(screen.queryByRole('tree')).toBeNull();
  });

  it("shows the running turn's delegations in the inspector", async () => {
    await openThread('t1');
    await sendAndStart('t1', 'Why do refunds fail?');
    fireEvent.click(screen.getByRole('button', { name: 'Show inspector' }));
    const turn = await within(inspectorTarget).findByRole('region', { name: 'This turn' });
    expect(within(turn).getByText('Omnissiah has not asked anyone yet.')).toBeTruthy();

    emit('t1', {
      type: 'delegation.started',
      turn_id: 'turn-1',
      delegation_id: 'del-1',
      parent_delegation_id: null,
      sme: PAYMENTS,
      task: 'Find why refunds fail',
    });
    const payments = within(turn).getByRole('listitem', { name: 'Payments' });
    expect(within(payments).getByText('Working')).toBeTruthy();
    expect(within(payments).getByText('Find why refunds fail')).toBeTruthy();
  });

  it('renames a thread', async () => {
    api.threads = [thread('t1', 'Old name')];
    startThread = 't1';
    show();
    fireEvent.click(await screen.findByRole('button', { name: 'Rename Old name' }));
    const field = screen.getByLabelText('Thread title');
    fireEvent.change(field, { target: { value: 'Refund bug' } });
    fireEvent.keyDown(field, { key: 'Enter' });

    await waitFor(() => {
      expect(api.callsTo('renameThread')).toEqual([['t1', 'Refund bug']]);
    });
    expect(await screen.findByRole('heading', { name: 'Refund bug' })).toBeTruthy();
  });

  it('cancels a rename with Escape', async () => {
    api.threads = [thread('t1', 'Old name')];
    startThread = 't1';
    show();
    fireEvent.click(await screen.findByRole('button', { name: 'Rename Old name' }));
    const field = screen.getByLabelText('Thread title');
    fireEvent.change(field, { target: { value: 'Something else' } });
    fireEvent.keyDown(field, { key: 'Escape' });

    expect(screen.getByRole('heading', { name: 'Old name' })).toBeTruthy();
    expect(api.callsTo('renameThread')).toEqual([]);
  });

  it('keeps the composer open while a turn runs and shows that it is running', async () => {
    await openThread('t1');
    expect(screen.queryByRole('status', { name: 'Running' })).toBeNull();
    await sendAndStart('t1', 'Long job');

    expect(input().disabled).toBe(false);
    expect(screen.getByRole('status', { name: 'Running' })).toBeTruthy();
    const note = screen.getByRole('status', { name: 'Messages you send now are queued' });
    expect(note.textContent).toContain('queued and run next');
    fireEvent.change(input(), { target: { value: 'Also this' } });
    expect(screen.getByRole('button', { name: 'Send' })).toHaveProperty('disabled', false);

    emit('t1', { type: 'turn.completed', turn_id: 'turn-1', usage: null, cost_usd: null });
    expect(screen.queryByRole('status', { name: 'Running' })).toBeNull();
  });

  it('keeps showing the running indicator while a delegation outlives its turn', async () => {
    await openThread('t1');
    await sendAndStart('t1', 'Ask payments');
    emit(
      't1',
      {
        type: 'delegation.started',
        turn_id: 'turn-1',
        delegation_id: 'del-1',
        parent_delegation_id: null,
        sme: PAYMENTS,
        task: 'Check refunds',
      },
      { type: 'turn.completed', turn_id: 'turn-1', usage: null, cost_usd: null },
    );
    expect(screen.queryByRole('group', { name: 'Running turn' })).toBeNull();
    expect(screen.getByRole('status', { name: 'Running' })).toBeTruthy();
    expect(screen.getByRole('status', { name: 'Messages you send now are queued' })).toBeTruthy();
    expect(input().disabled).toBe(false);
  });

  it('queues a message sent while a turn runs, then delivers it as its own turn', async () => {
    await openThread('t1');
    await sendAndStart('t1', 'First job');
    api.queueSends = true;
    type('Second job');

    const queued = await screen.findByRole('group', { name: 'Queued message' });
    expect(within(queued).getByText('Second job')).toBeTruthy();
    expect(within(queued).getByText('Queued')).toBeTruthy();
    await waitFor(() => {
      expect(api.callsTo('sendMessage')).toHaveLength(2);
    });
    emit(
      't1',
      { type: 'message.queued', turn_id: null, queued_id: 'q-1', text: 'Second job' },
      { type: 'turn.completed', turn_id: 'turn-1', usage: null, cost_usd: null },
      { type: 'message.delivered', turn_id: 'turn-2', queued_id: 'q-1' },
    );

    const delivered = screen.getByRole('group', { name: 'Delivered message' });
    expect(within(delivered).getByText('Delivered')).toBeTruthy();
    expect(screen.queryByRole('group', { name: 'Queued message' })).toBeNull();
    expect(screen.getAllByText('Second job')).toHaveLength(1);

    emit('t1', { type: 'turn.started', turn_id: 'turn-2' });
    expect(screen.queryByRole('group', { name: 'Delivered message' })).toBeNull();
    expect(screen.getAllByText('Second job')).toHaveLength(1);
    expect(screen.getByRole('status', { name: 'Running' })).toBeTruthy();
  });

  it('shows the queued messages the history lists after a reload', async () => {
    api.queued.set('t1', [waiting('q-1', 'Check the logs')]);
    await openThread('t1');
    const queued = await screen.findByRole('group', { name: 'Queued message' });
    expect(within(queued).getByText('Check the logs')).toBeTruthy();
    expect(within(queued).getByText('Queued')).toBeTruthy();
    expect(screen.queryByText('What should we work on?')).toBeNull();
  });

  it('cancels a queued message', async () => {
    api.queued.set('t1', [waiting('q-1', 'Never mind')]);
    await openThread('t1');
    const queued = await screen.findByRole('group', { name: 'Queued message' });
    fireEvent.click(within(queued).getByRole('button', { name: 'Cancel' }));

    await waitFor(() => {
      expect(screen.queryByRole('group', { name: 'Queued message' })).toBeNull();
    });
    expect(api.callsTo('cancelQueued')).toEqual([['t1', 'q-1']]);
    expect(screen.queryByText('Never mind')).toBeNull();
  });

  it('keeps a queued message too late to cancel until it is delivered', async () => {
    api.queued.set('t1', [waiting('q-1', 'Ship it')]);
    api.cancelFailure = new ChatApiError('Already sending.', 409, {
      type: null,
      title: 'Conflict',
      status: 409,
      detail: 'Already sending.',
    });
    await openThread('t1');
    const queued = await screen.findByRole('group', { name: 'Queued message' });
    fireEvent.click(within(queued).getByRole('button', { name: 'Cancel' }));

    const sending = await screen.findByRole('group', { name: 'Sending message' });
    expect(within(sending).getByRole('alert').textContent).toMatch(/Too late to cancel/);
    expect(within(sending).getByText('Ship it')).toBeTruthy();
    expect(within(sending).queryByRole('button', { name: 'Cancel' })).toBeNull();

    emit('t1', { type: 'message.delivered', turn_id: 'turn-2', queued_id: 'q-1' });
    const delivered = screen.getByRole('group', { name: 'Delivered message' });
    expect(within(delivered).queryByRole('alert')).toBeNull();
    emit('t1', { type: 'turn.started', turn_id: 'turn-2' });
    expect(screen.queryByRole('group', { name: 'Delivered message' })).toBeNull();
    expect(screen.getAllByText('Ship it')).toHaveLength(1);
  });

  it('opens a new thread with Alt+N', async () => {
    await openThread('t1');
    fireEvent.keyDown(window, { key: 'n', code: 'KeyN', altKey: true });
    expect(await screen.findByRole('heading', { name: 'New conversation' })).toBeTruthy();
    expect(openThreadId).toBeNull();
  });
});
