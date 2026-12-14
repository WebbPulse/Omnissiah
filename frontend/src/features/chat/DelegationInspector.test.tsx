import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import type { ReactElement } from 'react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';

import type { Agent } from '../../api/agents';
import type { ChatEvent, SmeNode } from '../../api/chat';
import { paths } from '../../app/paths';
import { DelegationInspector } from './DelegationInspector';
import { TREE } from './fixtures';
import { applyEvent, EMPTY_TRANSCRIPT, type TurnView } from './transcript';

const PAYMENTS = { id: 'team-pay', name: 'Payments', kind: 'team' as const };
const CHECKOUT = { id: 'proj-checkout', name: 'Checkout API', kind: 'project' as const };

const CHECKOUT_AGENT: Agent = {
  agent_id: 'project-CHK',
  name: 'Checkout API',
  kind: 'project',
  scope_ids: ['proj-checkout'],
  scopes: [],
  status: 'dormant',
  paused_by: null,
  autonomy: 'act',
  overridden: false,
  last_wake: null,
  pending_events: 0,
  not_before: null,
  lease_holder: null,
  lease_expires_at: null,
  last_capped: null,
  spent_today_usd: 0,
  subagents: [],
};

afterEach(() => {
  cleanup();
});

function turnFrom(...events: ChatEvent[]): TurnView {
  let transcript = EMPTY_TRANSCRIPT;
  for (const event of events) {
    transcript = applyEvent(transcript, event, 0);
  }
  const turn = transcript.turns.at(0);
  if (turn === undefined) {
    throw new Error('the events made no turn');
  }
  return turn;
}

interface ShowOptions {
  turn?: TurnView | null;
  tree?: SmeNode | null;
  treeError?: string | null;
  agents?: readonly Agent[];
  onClose?: () => void;
}

function Inspector({
  turn = null,
  tree = TREE,
  treeError = null,
  agents = [CHECKOUT_AGENT],
  onClose = () => undefined,
}: ShowOptions): ReactElement {
  return (
    <MemoryRouter>
      <DelegationInspector
        turn={turn}
        tree={tree}
        treeError={treeError}
        agents={agents}
        assistantName="Omnissiah"
        onClose={onClose}
      />
    </MemoryRouter>
  );
}

const STARTED: ChatEvent = { type: 'turn.started', turn_id: 'turn-1' };

const ASK_PAYMENTS: ChatEvent = {
  type: 'delegation.started',
  turn_id: 'turn-1',
  delegation_id: 'del-1',
  parent_delegation_id: null,
  sme: PAYMENTS,
  task: 'Find why refunds fail',
};

const ASK_CHECKOUT: ChatEvent = {
  type: 'delegation.started',
  turn_id: 'turn-1',
  delegation_id: 'del-2',
  parent_delegation_id: 'del-1',
  sme: CHECKOUT,
  task: 'Read the refund handler',
};

describe('DelegationInspector', () => {
  it('nests the turn delegations under the root as they happened', () => {
    const turn = turnFrom(STARTED, ASK_PAYMENTS, ASK_CHECKOUT, {
      type: 'delegation.completed',
      turn_id: 'turn-1',
      delegation_id: 'del-2',
      result_summary: 'Handler looks fine',
      is_error: true,
    });
    render(<Inspector turn={turn} />);

    const section = screen.getByRole('region', { name: 'This turn' });
    const payments = within(section).getByRole('listitem', { name: 'Payments' });
    expect(within(payments).getByText('Find why refunds fail')).toBeTruthy();
    const checkout = within(payments).getByRole('listitem', { name: 'Checkout API' });
    expect(within(checkout).getByText('Failed')).toBeTruthy();
    expect(within(checkout).getByText('Read the refund handler')).toBeTruthy();
  });

  it('links a delegation to the agent serving its scope', () => {
    render(<Inspector turn={turnFrom(STARTED, ASK_PAYMENTS, ASK_CHECKOUT)} />);
    const section = screen.getByRole('region', { name: 'This turn' });
    const checkout = within(section).getByRole('listitem', { name: 'Checkout API' });
    const link = within(checkout).getByRole('link', { name: 'Checkout API' });
    expect(link.getAttribute('href')).toBe(paths.agent('project-CHK'));
    expect(within(section).queryByRole('link', { name: 'Payments' })).toBeNull();
  });

  it('says when the turn has not delegated', () => {
    render(<Inspector turn={turnFrom(STARTED)} />);
    expect(screen.getByText('Omnissiah has not asked anyone yet.')).toBeTruthy();
  });

  it('shows the expert tree with states and agent links', () => {
    render(<Inspector />);
    const tree = screen.getByRole('tree', { name: 'Experts' });
    expect(within(tree).getByRole('treeitem', { name: 'Omnissiah' })).toBeTruthy();
    const web = within(tree).getByRole('treeitem', { name: 'Web' });
    expect(within(web).getByText('Paused').getAttribute('title')).toBe('Budget reached');
    const link = within(tree).getByRole('link', { name: 'Checkout API' });
    expect(link.getAttribute('href')).toBe(paths.agent('project-CHK'));
  });

  it('collapses and expands a branch', () => {
    render(<Inspector />);
    const payments = screen.getByRole('treeitem', { name: 'Payments' });
    expect(payments.getAttribute('aria-expanded')).toBe('true');
    expect(screen.getByRole('treeitem', { name: 'Checkout API' })).toBeTruthy();

    fireEvent.click(within(payments).getByRole('button', { name: 'Collapse Payments' }));
    expect(payments.getAttribute('aria-expanded')).toBe('false');
    expect(screen.queryByRole('treeitem', { name: 'Checkout API' })).toBeNull();

    fireEvent.click(within(payments).getByRole('button', { name: 'Expand Payments' }));
    expect(screen.getByRole('treeitem', { name: 'Checkout API' })).toBeTruthy();
  });

  it('reports a tree that could not be read', () => {
    render(<Inspector tree={null} treeError="The tree is unavailable." />);
    expect(screen.getByRole('alert').textContent).toBe('The tree is unavailable.');
    expect(screen.queryByRole('tree')).toBeNull();
  });

  it('closes', () => {
    const onClose = vi.fn();
    render(<Inspector onClose={onClose} />);
    fireEvent.click(screen.getByRole('button', { name: 'Hide inspector' }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});
