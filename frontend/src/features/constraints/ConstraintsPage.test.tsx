import { cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeAll, describe, expect, it } from 'vitest';

import {
  ConstraintRequestError,
  parseConstraints,
  type ConstraintView,
  type ConstraintsApi,
  type ConstraintsView,
  type NewConstraint,
} from '../../api/constraints';
import { clearPolledQueryCache } from '../../vendor/webbpulse-api-client/src/react';
import { renderGovernance, type RenderGovernanceResult } from '../scopes/renderGovernance';

beforeAll(() => {
  Element.prototype.hasPointerCapture = () => false;
  Element.prototype.releasePointerCapture = () => undefined;
  Element.prototype.scrollIntoView = () => undefined;
});

afterEach(() => {
  cleanup();
  clearPolledQueryCache();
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

/**
 * Renders the page at a path over a fake API.
 *
 * @param api - The fake API.
 * @param path - The starting path.
 * @returns The render result.
 */
function renderPage(api: FakeConstraintsApi, path = '/constraints'): RenderGovernanceResult {
  return renderGovernance(path, {
    apis: { constraints: api },
    routes: { '/merge-halts': { halts: [] } },
  });
}

/**
 * Waits for the constraints table.
 *
 * @returns The table.
 */
function findTable(): Promise<HTMLElement> {
  return screen.findByRole('table', { name: 'Constraints' });
}

describe('ConstraintsPage', () => {
  it('lists the active constraints with what they constrain and who recorded them', async () => {
    renderPage(new FakeConstraintsApi(view()));

    const table = await findTable();
    expect(table.textContent).toContain('Freeze on webbpulse/omnissiah main until lifted');
    expect(table.textContent).toContain('release week');
    expect(table.textContent).toContain('workspace-acme');
    expect(within(table).getByText('Active')).toBeTruthy();
  });

  it('keeps lifted constraints on their own tab', async () => {
    const api = new FakeConstraintsApi(
      view({ constraints: [freeze({ active: false, lifted_by: 'alice' })] }),
    );
    const { router } = renderPage(api);

    expect(await screen.findByText('No constraints')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Show all constraints' }));
    await waitFor(() => {
      expect(router.state.location.search).toBe('?state=all');
    });
    expect(within(await findTable()).getByText('Lifted by alice')).toBeTruthy();
  });

  it('opens the lifted tab from the query string', async () => {
    renderPage(
      new FakeConstraintsApi(
        view({ constraints: [freeze(), freeze({ id: 'c2', active: false, reason: 'old' })] }),
      ),
      '/constraints?state=lifted',
    );

    const table = await findTable();
    expect(table.textContent).toContain('old');
    expect(table.textContent).not.toContain('release week');
    const tab = screen.getByRole('tab', { name: /^Lifted or expired/ });
    expect(tab.getAttribute('aria-selected')).toBe('true');
  });

  it('lifts a constraint only after confirming', async () => {
    const api = new FakeConstraintsApi(view());
    renderPage(api);

    fireEvent.click(within(await findTable()).getByRole('button', { name: 'Lift c1' }));
    const dialog = screen.getByRole('dialog', { name: 'Lift c1?' });
    expect(api.lifted).toEqual([]);
    fireEvent.click(within(dialog).getByRole('button', { name: 'Lift constraint' }));

    await waitFor(() => {
      expect(api.lifted).toEqual(['c1']);
    });
    expect(await screen.findByText('No constraints')).toBeTruthy();
  });

  it("keeps the lift dialog open with the server's refusal", async () => {
    const api = new FakeConstraintsApi(view());
    api.refuseNext = 'alice may not change constraints';
    renderPage(api);

    fireEvent.click(within(await findTable()).getByRole('button', { name: 'Lift c1' }));
    const dialog = screen.getByRole('dialog', { name: 'Lift c1?' });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Lift constraint' }));

    expect((await within(dialog).findByRole('alert')).textContent).toBe(
      'alice may not change constraints',
    );
  });

  it('records a release freeze from the new constraint dialog', async () => {
    const api = new FakeConstraintsApi(view({ constraints: [] }));
    const { router } = renderPage(api, '/constraints/new');

    const dialog = within(await screen.findByRole('dialog', { name: 'New constraint' }));
    fireEvent.change(dialog.getByRole('textbox', { name: 'Repository' }), {
      target: { value: 'webbpulse/site' },
    });
    fireEvent.change(dialog.getByRole('textbox', { name: 'Reason' }), {
      target: { value: 'launch' },
    });
    fireEvent.click(dialog.getByRole('button', { name: 'Add constraint' }));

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
    await waitFor(() => {
      expect(router.state.location.pathname).toBe('/constraints');
    });
    expect(
      await screen.findByText('Freeze on every branch of webbpulse/site until lifted'),
    ).toBeTruthy();
  });

  it('records a same-release tie from the new constraint dialog', async () => {
    const user = userEvent.setup();
    const api = new FakeConstraintsApi(view({ constraints: [] }));
    renderPage(api, '/constraints/new');

    const dialog = within(await screen.findByRole('dialog', { name: 'New constraint' }));
    dialog.getByRole('combobox', { name: 'Kind' }).focus();
    await user.keyboard('{Enter}');
    await user.keyboard('{ArrowDown}');
    await user.keyboard('{Enter}');
    fireEvent.change(await dialog.findByRole('textbox', { name: 'Pull requests' }), {
      target: { value: 'a/b#1, a/c#2' },
    });
    fireEvent.change(dialog.getByRole('textbox', { name: 'Reason' }), {
      target: { value: 'ship together' },
    });
    fireEvent.click(dialog.getByRole('button', { name: 'Add constraint' }));

    await waitFor(() => {
      expect(api.added).toEqual([
        { kind: 'same_release', reason: 'ship together', members: ['a/b#1', 'a/c#2'] },
      ]);
    });
  });

  it("keeps the new constraint dialog open with the server's refusal", async () => {
    const api = new FakeConstraintsApi(view({ constraints: [] }));
    api.refuseNext = 'a constraint on webbpulse/site already holds';
    renderPage(api, '/constraints/new');

    const dialog = within(await screen.findByRole('dialog', { name: 'New constraint' }));
    fireEvent.change(dialog.getByRole('textbox', { name: 'Repository' }), {
      target: { value: 'webbpulse/site' },
    });
    fireEvent.change(dialog.getByRole('textbox', { name: 'Reason' }), {
      target: { value: 'launch' },
    });
    fireEvent.click(dialog.getByRole('button', { name: 'Add constraint' }));

    expect((await dialog.findByRole('alert')).textContent).toBe(
      'a constraint on webbpulse/site already holds',
    );
    expect(screen.getByRole('dialog', { name: 'New constraint' })).toBeTruthy();
  });

  it('opens the new constraint dialog from the header', async () => {
    const { router } = renderPage(new FakeConstraintsApi(view()));

    await findTable();
    fireEvent.click(screen.getByRole('link', { name: 'New constraint' }));

    expect(await screen.findByRole('dialog', { name: 'New constraint' })).toBeTruthy();
    expect(router.state.location.pathname).toBe('/constraints/new');
  });

  it('offers no writes to a person who may not change constraints', async () => {
    renderPage(new FakeConstraintsApi(view({ may_write: false })), '/constraints/new');

    expect(await screen.findByText(/You are alice\./)).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Lift c1' })).toBeNull();
    expect(screen.queryByRole('link', { name: 'New constraint' })).toBeNull();
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('reports a load failure with a retry', async () => {
    const api = new FakeConstraintsApi(view());
    api.getConstraints = () => Promise.reject(new Error('offline'));
    renderPage(api);

    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toContain('Could not load the constraints: offline');
    expect(within(alert).getByRole('button', { name: 'Retry' })).toBeTruthy();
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
