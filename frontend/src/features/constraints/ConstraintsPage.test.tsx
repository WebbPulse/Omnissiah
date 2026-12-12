import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';

import ConstraintsPage from './ConstraintsPage';
import {
  ConstraintRequestError,
  parseConstraints,
  type ConstraintView,
  type ConstraintsApi,
  type ConstraintsView,
  type NewConstraint,
} from '../../api/constraints';

afterEach(() => {
  cleanup();
});

/**
 * Builds one constraint with sensible defaults.
 *
 * @param overrides - The fields to change.
 * @returns The constraint.
 */
function freeze(overrides: Partial<ConstraintView> = {}): ConstraintView {
  return {
    id: 'c1',
    kind: 'release_freeze',
    repo: 'webbpulse/omnissiah',
    branch: 'main',
    until: null,
    members: [],
    detail: null,
    reason: 'release week',
    created_by: 'workspace-acme',
    created_at: '2026-12-10T09:00:00Z',
    lifted_by: null,
    lifted_at: null,
    active: true,
    ...overrides,
  };
}

/** A fake API that keeps the constraints in memory and can refuse the next write. */
class FakeConstraintsApi implements ConstraintsApi {
  view: ConstraintsView;
  refuseNext: string | null = null;
  readonly added: NewConstraint[] = [];
  readonly lifted: string[] = [];

  /**
   * Builds the fake.
   *
   * @param view - The stored constraints.
   */
  constructor(view: ConstraintsView) {
    this.view = view;
  }

  getConstraints = (): Promise<ConstraintsView> => Promise.resolve(this.view);

  addConstraint = (constraint: NewConstraint): Promise<void> => {
    this.added.push(constraint);
    const refused = this.refusal();
    if (refused !== null) {
      return refused;
    }
    const created = freeze({
      id: `c${String(this.view.constraints.length + 1)}`,
      kind: constraint.kind,
      repo: constraint.repo ?? null,
      branch: constraint.branch ?? null,
      members: constraint.members,
      reason: constraint.reason,
      created_by: this.view.principal,
    });
    this.view = { ...this.view, constraints: [...this.view.constraints, created] };
    return Promise.resolve();
  };

  liftConstraint = (constraintId: string): Promise<void> => {
    this.lifted.push(constraintId);
    const refused = this.refusal();
    if (refused !== null) {
      return refused;
    }
    this.view = {
      ...this.view,
      constraints: this.view.constraints.map((item) =>
        item.id === constraintId ? { ...item, active: false, lifted_by: 'alice' } : item,
      ),
    };
    return Promise.resolve();
  };

  /**
   * Refuses the write when asked to.
   *
   * @returns A rejected promise, or null to let the write through.
   */
  private refusal(): Promise<void> | null {
    if (this.refuseNext === null) {
      return null;
    }
    const detail = this.refuseNext;
    this.refuseNext = null;
    return Promise.reject(new ConstraintRequestError(detail, 403));
  }
}

/**
 * Builds the constraints view with sensible defaults.
 *
 * @param overrides - The fields to change.
 * @returns The view.
 */
function view(overrides: Partial<ConstraintsView> = {}): ConstraintsView {
  return { constraints: [freeze()], principal: 'alice', may_write: true, ...overrides };
}

describe('ConstraintsPage', () => {
  it('lists the active constraints with what they constrain and who recorded them', async () => {
    render(<ConstraintsPage mode="local" api={new FakeConstraintsApi(view())} />);

    const table = await screen.findByRole('table', { name: 'Recorded constraints' });
    expect(table.textContent).toContain('Freeze on webbpulse/omnissiah main until lifted');
    expect(table.textContent).toContain('release week');
    expect(table.textContent).toContain('workspace-acme at 2026-12-10 09:00 UTC');
  });

  it('hides lifted constraints until asked to show them', async () => {
    const api = new FakeConstraintsApi(
      view({ constraints: [freeze({ active: false, lifted_by: 'alice' })] }),
    );
    render(<ConstraintsPage mode="local" api={api} />);

    expect(await screen.findByText('No constraints hold now.')).toBeTruthy();
    fireEvent.click(screen.getByRole('checkbox', { name: 'Show lifted and expired constraints' }));
    expect(screen.getByRole('table', { name: 'Recorded constraints' })).toBeTruthy();
    expect(screen.getByText('Inactive')).toBeTruthy();
  });

  it('lifts a constraint and reloads the list', async () => {
    const api = new FakeConstraintsApi(view());
    render(<ConstraintsPage mode="local" api={api} />);

    fireEvent.click(await screen.findByRole('button', { name: 'Lift c1' }));

    expect(await screen.findByText('No constraints hold now.')).toBeTruthy();
    expect(api.lifted).toEqual(['c1']);
  });

  it('records a release freeze from the form', async () => {
    const api = new FakeConstraintsApi(view({ constraints: [] }));
    render(<ConstraintsPage mode="local" api={api} />);

    fireEvent.change(await screen.findByRole('textbox', { name: 'Repository' }), {
      target: { value: 'webbpulse/site' },
    });
    fireEvent.change(screen.getByRole('textbox', { name: 'Reason' }), {
      target: { value: 'launch' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Add constraint' }));

    await waitFor(() => {
      expect(api.added).toEqual([
        {
          kind: 'release_freeze',
          reason: 'launch',
          repo: 'webbpulse/site',
          branch: null,
          until: null,
          members: [],
        },
      ]);
    });
    expect(
      await screen.findByText('Freeze on every branch of webbpulse/site until lifted'),
    ).toBeTruthy();
  });

  it('records a same-release tie from the form', async () => {
    const api = new FakeConstraintsApi(view({ constraints: [] }));
    render(<ConstraintsPage mode="local" api={api} />);

    fireEvent.change(await screen.findByRole('combobox', { name: 'Kind' }), {
      target: { value: 'same_release' },
    });
    fireEvent.change(screen.getByRole('textbox', { name: 'Pull requests' }), {
      target: { value: 'a/b#1, a/c#2' },
    });
    fireEvent.change(screen.getByRole('textbox', { name: 'Reason' }), {
      target: { value: 'ship together' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Add constraint' }));

    await waitFor(() => {
      expect(api.added).toEqual([
        { kind: 'same_release', reason: 'ship together', members: ['a/b#1', 'a/c#2'] },
      ]);
    });
  });

  it("shows the server's refusal", async () => {
    const api = new FakeConstraintsApi(view());
    api.refuseNext = 'alice may not change constraints';
    render(<ConstraintsPage mode="local" api={api} />);

    fireEvent.click(await screen.findByRole('button', { name: 'Lift c1' }));

    expect((await screen.findByRole('alert')).textContent).toBe('alice may not change constraints');
  });

  it('offers no writes to a person who may not change constraints', async () => {
    render(
      <ConstraintsPage mode="local" api={new FakeConstraintsApi(view({ may_write: false }))} />,
    );

    expect(await screen.findByText(/You are alice\./)).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Lift c1' })).toBeNull();
    expect(screen.queryByRole('form', { name: 'Add a constraint' })).toBeNull();
  });

  it('reports a load failure', async () => {
    const api = new FakeConstraintsApi(view());
    api.getConstraints = () => Promise.reject(new Error('offline'));
    render(<ConstraintsPage mode="local" api={api} />);

    expect((await screen.findByRole('alert')).textContent).toBe(
      'Could not load the constraints: offline',
    );
  });
});

describe('parseConstraints', () => {
  it('accepts a body with optional members missing', () => {
    const parsed = parseConstraints({
      constraints: [
        {
          id: 'c1',
          kind: 'same_release',
          members: ['a/b#1', 'a/b#2'],
          reason: 'together',
          created_by: 'workspace-acme',
          created_at: '2026-12-10T09:00:00Z',
          active: true,
        },
      ],
      principal: 'alice',
      may_write: false,
    });

    expect(parsed.constraints[0]?.repo).toBeNull();
    expect(parsed.may_write).toBe(false);
  });

  it('refuses an unknown kind', () => {
    expect(() =>
      parseConstraints({
        constraints: [{ id: 'c1', kind: 'other' }],
        principal: 'alice',
        may_write: true,
      }),
    ).toThrow('kind');
  });
});
