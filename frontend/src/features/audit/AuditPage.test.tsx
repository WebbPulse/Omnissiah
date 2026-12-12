import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { createMemoryRouter, RouterProvider } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';

import AuditPage from './AuditPage';
import { AuditScreen } from './AuditScreen';
import { entry, fakeAuditApi } from './fixtures';

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  window.history.replaceState(null, '', '/');
});

const ENTRIES = [
  entry({
    seq: 5,
    at: '2026-12-10T12:00:04Z',
    tool: 'comment',
    outcome: 'denied',
    writes: true,
    detail: 'observe only',
    turn: 'bbbbbbbbbbbb',
    cause: ['e2'],
    agent_id: 'project-CAR',
    issue: 'CAR-3',
    target: 'CAR-3',
  }),
  entry({
    seq: 4,
    at: '2026-12-10T12:00:03Z',
    tool: 'set_issue_status',
    outcome: 'shadowed',
    writes: true,
    shadow: true,
  }),
  entry({ seq: 3, at: '2026-12-10T12:00:02Z', tool: 'get_issue' }),
  entry({
    seq: 2,
    at: '2026-12-10T11:00:00Z',
    tool: 'list_issues',
    turn: '',
    cause: [],
    issue: null,
    target: '',
  }),
];

/**
 * Finds the table body of one turn.
 *
 * @param name - The body's accessible name, such as `project-OMNI turn aaaaaaaaaaaa`.
 * @returns The body.
 */
function turnBody(name: string): HTMLElement {
  return screen.getByRole('rowgroup', { name });
}

describe('AuditPage', () => {
  it('reads the filters from the URL and keeps them there', async () => {
    const fetch = vi.fn((input: string) => {
      const body = input.includes('agent=project-CAR')
        ? { entries: [ENTRIES[0]], next_before: null }
        : { entries: [], next_before: null };
      return Promise.resolve(
        new Response(JSON.stringify(body), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }),
      );
    });
    vi.stubGlobal('fetch', fetch);

    const router = createMemoryRouter([{ path: '/activity', element: <AuditPage /> }], {
      initialEntries: ['/activity?agent=project-CAR'],
    });
    render(<RouterProvider router={router} />);

    expect(
      await screen.findByRole('rowgroup', { name: 'project-CAR turn bbbbbbbbbbbb' }),
    ).toBeTruthy();
    expect(fetch.mock.calls[0]?.[0]).toBe('/api/audit?agent=project-CAR&limit=100');

    fireEvent.change(screen.getByRole('textbox', { name: 'Issue' }), {
      target: { value: 'CAR-3' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Filter' }));

    expect(router.state.location.pathname + router.state.location.search).toBe(
      '/activity?agent=project-CAR&issue=CAR-3',
    );
  });
});

describe('AuditScreen', () => {
  it('groups every action by turn with outcome chips, reads and shadowed calls included', async () => {
    render(<AuditScreen api={fakeAuditApi(ENTRIES)} />);
    await screen.findByRole('table');

    const car = turnBody('project-CAR turn bbbbbbbbbbbb');
    expect(within(car).getByText('Denied')).toBeTruthy();
    expect(within(car).getByText('observe only')).toBeTruthy();
    expect(within(car).getByText(/1 action$/)).toBeTruthy();

    const omni = turnBody('project-OMNI turn aaaaaaaaaaaa');
    expect(within(omni).getByText('2 actions')).toBeTruthy();
    expect(within(omni).getByText('Shadowed')).toBeTruthy();
    expect(within(omni).getByText(/^ ?shadow$/)).toBeTruthy();
    expect(within(omni).getByRole('rowheader', { name: 'get_issue' })).toBeTruthy();
    expect(within(omni).getByText('2026-12-10 12:00:02 UTC')).toBeTruthy();

    const uncaused = turnBody('project-OMNI no recorded cause');
    expect(within(uncaused).getByRole('rowheader', { name: 'list_issues' })).toBeTruthy();
    expect(within(uncaused).queryByRole('button')).toBeNull();
  });

  it('links each turn to its agent’s row on the agents screen', async () => {
    render(<AuditScreen api={fakeAuditApi(ENTRIES)} />);
    await screen.findByRole('table');

    const link = within(turnBody('project-CAR turn bbbbbbbbbbbb')).getByRole('link', {
      name: 'project-CAR',
    });
    expect(link.getAttribute('href')).toBe('/agents#agent-project-CAR');
  });

  it('filters by agent and issue and reports the new path', async () => {
    const api = fakeAuditApi(ENTRIES);
    const onFiltersChange = vi.fn();
    render(<AuditScreen api={api} onFiltersChange={onFiltersChange} />);
    await screen.findByRole('table');

    fireEvent.change(screen.getByRole('textbox', { name: 'Agent' }), {
      target: { value: 'project-OMNI' },
    });
    fireEvent.change(screen.getByRole('textbox', { name: 'Issue' }), {
      target: { value: ' OMNI-1 ' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Filter' }));

    expect(await screen.findByRole('rowheader', { name: 'set_issue_status' })).toBeTruthy();
    expect(screen.queryByRole('rowheader', { name: 'comment' })).toBeNull();
    expect(screen.queryByRole('rowheader', { name: 'list_issues' })).toBeNull();
    expect(onFiltersChange).toHaveBeenLastCalledWith('/audit?agent=project-OMNI&issue=OMNI-1');
    expect(api.queries.at(-1)).toEqual({
      agent: 'project-OMNI',
      issue: 'OMNI-1',
      turn: '',
      before: null,
      limit: 100,
    });
  });

  it('narrows to one turn and clears back to every action', async () => {
    const api = fakeAuditApi(ENTRIES);
    render(<AuditScreen api={api} />);
    await screen.findByRole('table');

    fireEvent.click(screen.getByRole('button', { name: 'Only turn aaaaaaaaaaaa' }));

    expect(await screen.findByDisplayValue('aaaaaaaaaaaa')).toBeTruthy();
    expect(await screen.findByRole('rowheader', { name: 'get_issue' })).toBeTruthy();
    expect(screen.queryByRole('rowheader', { name: 'comment' })).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Clear' }));

    expect(await screen.findByRole('rowheader', { name: 'comment' })).toBeTruthy();
    expect(api.queries.at(-1)?.turn).toBe('');
  });

  it('pages back with the cursor, and new actions do not shift older pages', async () => {
    const api = fakeAuditApi(ENTRIES);
    render(<AuditScreen api={api} pageSize={2} />);
    await screen.findByRole('table');
    expect(screen.queryByRole('rowheader', { name: 'get_issue' })).toBeNull();

    api.entries = [entry({ seq: 6, tool: 'search_issues', turn: 'cccccccccccc' }), ...ENTRIES];
    fireEvent.click(screen.getByRole('button', { name: 'Older' }));

    expect(await screen.findByRole('rowheader', { name: 'get_issue' })).toBeTruthy();
    expect(screen.getAllByRole('rowheader', { name: 'set_issue_status' })).toHaveLength(1);
    expect(screen.queryByRole('rowheader', { name: 'search_issues' })).toBeNull();
    expect(api.queries.at(-1)?.before).toBe(4);
    expect(screen.getByRole('rowheader', { name: 'list_issues' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Older' })).toBeNull();
  });

  it('refreshes to show new actions', async () => {
    const api = fakeAuditApi(ENTRIES);
    render(<AuditScreen api={api} />);
    await screen.findByRole('table');

    api.entries = [entry({ seq: 6, tool: 'search_issues', turn: 'cccccccccccc' }), ...ENTRIES];
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));

    expect(await screen.findByRole('rowheader', { name: 'search_issues' })).toBeTruthy();
  });

  it('says when nothing matches', async () => {
    render(<AuditScreen api={fakeAuditApi([])} />);

    expect(await screen.findByText('No recorded actions match.')).toBeTruthy();
  });

  it('shows a read failure', async () => {
    const api = fakeAuditApi();
    api.failReads = 'the audit store is unreadable';
    render(<AuditScreen api={api} />);

    expect((await screen.findByRole('alert')).textContent).toContain(
      'the audit store is unreadable',
    );
  });

  it('shows a loading line before the first read', () => {
    const api = fakeAuditApi();
    api.listAudit = () => new Promise(() => undefined);
    render(<AuditScreen api={api} />);

    expect(screen.getByRole('status').textContent).toBe('Loading the audit log…');
  });
});
