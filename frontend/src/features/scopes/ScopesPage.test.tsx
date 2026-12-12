import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';

import type { AutonomyLevel } from '../../api/contract';
import ScopesPage from './ScopesPage';
import {
  ScopeRequestError,
  type ScopeDirective,
  type ScopeListing,
  type ScopeRow,
  type ScopesApi,
} from '../../api/scopes';

afterEach(() => {
  cleanup();
});

/**
 * Builds one scope row with sensible defaults.
 *
 * @param overrides - The fields to change.
 * @returns The row.
 */
function row(overrides: Partial<ScopeRow> & Pick<ScopeRow, 'scope_id'>): ScopeRow {
  return {
    tracker: 'project OMNI',
    enabled: true,
    manifest_autonomy: 'propose',
    autonomy: 'propose',
    source: 'manifest',
    agent_id: 'project-OMNI',
    sme_status: 'dormant',
    paused: false,
    description: '',
    repos: ['WebbPulse/Omnissiah'],
    ...overrides,
  };
}

/**
 * Builds one directive with sensible defaults: a trusted Linear directive.
 *
 * @param overrides - The fields to change.
 * @returns The directive.
 */
function directive(overrides: Partial<ScopeDirective> = {}): ScopeDirective {
  return {
    scope_id: 'omnissiah',
    tracker_kind: 'linear',
    tracker_scope: 'project OMNI',
    source: 'tracker',
    text: 'Ship the Scopes screen first.',
    version: 'abc123@2026-12-10T09:30:00+00:00',
    trusted: true,
    rejected: '',
    tracker_text: 'Ship the Scopes screen first.',
    tracker_version: 'abc123@2026-12-10T09:30:00+00:00',
    updated_at: '2026-12-10T09:30:00Z',
    author_ids: ['user-1'],
    edit_url: 'https://linear.app/acme/project/omni',
    error: '',
    ...overrides,
  };
}

/** A fake API that keeps its state in memory and can refuse the next write. */
class FakeScopesApi implements ScopesApi {
  listing: ScopeListing;
  refuseNext: string | null = null;
  readonly writes: string[] = [];
  readonly directives = new Map<string, ScopeDirective>();

  /**
   * Builds the fake.
   *
   * @param scopes - The stored scopes.
   */
  constructor(scopes: ScopeRow[]) {
    this.listing = { scopes, adhoc: { autonomy: 'propose' } };
  }

  listScopes = (): Promise<ScopeListing> => Promise.resolve(this.listing);

  getDirective = (scopeId: string): Promise<ScopeDirective> =>
    Promise.resolve(this.directives.get(scopeId) ?? directive({ scope_id: scopeId }));

  setEnabled = (scopeId: string, enabled: boolean): Promise<void> =>
    this.write(`enabled ${scopeId} ${String(enabled)}`, (scope) =>
      scope.scope_id === scopeId ? { ...scope, enabled } : scope,
    );

  setAutonomy = (scopeId: string, autonomy: AutonomyLevel): Promise<void> =>
    this.write(`autonomy ${scopeId} ${autonomy}`, (scope) =>
      scope.scope_id === scopeId ? { ...scope, autonomy, source: 'override' } : scope,
    );

  clearAutonomy = (scopeId: string): Promise<void> =>
    this.write(`clear ${scopeId}`, (scope) =>
      scope.scope_id === scopeId
        ? { ...scope, autonomy: scope.manifest_autonomy, source: 'manifest' }
        : scope,
    );

  setPaused = (scopeId: string, paused: boolean): Promise<void> => {
    const target = this.listing.scopes.find((scope) => scope.scope_id === scopeId);
    return this.write(`paused ${scopeId} ${String(paused)}`, (scope) =>
      scope.agent_id === target?.agent_id
        ? { ...scope, paused, sme_status: paused ? 'paused' : 'dormant' }
        : scope,
    );
  };

  /**
   * Records a write and applies it, or refuses it when asked to.
   *
   * @param label - What the write was.
   * @param apply - How it changes each stored scope.
   * @returns A promise that settles once the write is applied or refused.
   */
  private write(label: string, apply: (scope: ScopeRow) => ScopeRow): Promise<void> {
    this.writes.push(label);
    if (this.refuseNext !== null) {
      const detail = this.refuseNext;
      this.refuseNext = null;
      return Promise.reject(new ScopeRequestError(detail, 422, []));
    }
    this.listing = { ...this.listing, scopes: this.listing.scopes.map(apply) };
    return Promise.resolve();
  }
}

/**
 * Renders the page over a fake API and waits for the scopes to load.
 *
 * @param api - The fake API.
 * @returns The scopes table.
 */
async function renderPage(api: FakeScopesApi): Promise<HTMLElement> {
  render(<ScopesPage mode="local" api={api} />);
  return screen.findByRole('table');
}

/**
 * Finds the row of one scope.
 *
 * @param scopeId - The scope.
 * @returns The row.
 */
function rowOf(scopeId: string): HTMLElement {
  const header = screen.getByRole('rowheader', { name: new RegExp(`^${scopeId}`) });
  const element = header.closest('tr');
  if (element === null) {
    throw new Error(`no row for ${scopeId}`);
  }
  return element;
}

describe('ScopesPage', () => {
  it('lists every scope with its tracker, repos, opt-in, autonomy and pause state', async () => {
    const api = new FakeScopesApi([
      row({ scope_id: 'omnissiah', description: 'The orchestrator.' }),
      row({
        scope_id: 'launch',
        tracker: 'initiative INIT-1',
        enabled: false,
        autonomy: 'act',
        source: 'override',
        repos: ['WebbPulse/WebbPulse-Site'],
        agent_id: null,
        sme_status: null,
      }),
    ]);
    await renderPage(api);

    const launch = within(rowOf('launch'));
    expect(launch.getByText('initiative INIT-1')).toBeTruthy();
    expect(launch.getByText('WebbPulse/WebbPulse-Site')).toBeTruthy();
    expect(launch.getByRole<HTMLInputElement>('switch', { name: 'Opt launch in' }).checked).toBe(
      false,
    );
    expect(
      launch.getByRole<HTMLSelectElement>('combobox', { name: 'Autonomy for launch' }).value,
    ).toBe('act');
    expect(launch.getByText('runtime override')).toBeTruthy();
    expect(launch.getByRole<HTMLButtonElement>('button', { name: 'Pause launch' }).disabled).toBe(
      true,
    );
    expect(within(rowOf('omnissiah')).getByText('from manifest')).toBeTruthy();
    expect(within(rowOf('omnissiah')).getByText('The orchestrator.')).toBeTruthy();
  });

  it('shows the ad-hoc SME as a read-only row with its autonomy', async () => {
    await renderPage(new FakeScopesApi([row({ scope_id: 'omnissiah' })]));

    const adhoc = within(rowOf('Ad-hoc SME'));
    expect(adhoc.getByText('propose')).toBeTruthy();
    expect(adhoc.queryByRole('combobox')).toBeNull();
    expect(adhoc.queryByRole('switch')).toBeNull();
  });

  it('opts a scope out and keeps the stored state', async () => {
    const api = new FakeScopesApi([row({ scope_id: 'omnissiah' })]);
    await renderPage(api);

    fireEvent.click(screen.getByRole('switch', { name: 'Opt omnissiah in' }));

    await waitFor(() => {
      expect(api.writes).toEqual(['enabled omnissiah false']);
    });
    await waitFor(() => {
      expect(
        screen.getByRole<HTMLInputElement>('switch', { name: 'Opt omnissiah in' }).checked,
      ).toBe(false);
    });
  });

  it('rolls a refused write back to the stored row and shows the error', async () => {
    const api = new FakeScopesApi([row({ scope_id: 'omnissiah' })]);
    api.refuseNext = 'the manifest cannot be rewritten safely';
    await renderPage(api);

    fireEvent.click(screen.getByRole('switch', { name: 'Opt omnissiah in' }));

    expect((await screen.findByRole('alert')).textContent).toBe(
      'the manifest cannot be rewritten safely',
    );
    expect(screen.getByRole<HTMLInputElement>('switch', { name: 'Opt omnissiah in' }).checked).toBe(
      true,
    );
  });

  it('sets and clears an autonomy override', async () => {
    const api = new FakeScopesApi([row({ scope_id: 'omnissiah' })]);
    await renderPage(api);
    const select = (): HTMLSelectElement =>
      screen.getByRole<HTMLSelectElement>('combobox', { name: 'Autonomy for omnissiah' });

    fireEvent.change(select(), { target: { value: 'shadow' } });
    await waitFor(() => {
      expect(screen.getByText('runtime override')).toBeTruthy();
    });
    await waitFor(() => {
      expect(select().disabled).toBe(false);
    });
    fireEvent.change(select(), { target: { value: 'manifest' } });

    await waitFor(() => {
      expect(screen.getByText('from manifest')).toBeTruthy();
    });
    expect(api.writes).toEqual(['autonomy omnissiah shadow', 'clear omnissiah']);
    expect(select().value).toBe('manifest');
  });

  it('asks for confirmation before setting act', async () => {
    const api = new FakeScopesApi([row({ scope_id: 'omnissiah' })]);
    await renderPage(api);
    const select = screen.getByRole('combobox', { name: 'Autonomy for omnissiah' });

    fireEvent.change(select, { target: { value: 'act' } });
    const dialog = screen.getByRole('alertdialog', { name: 'Confirm act for omnissiah' });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    expect(api.writes).toEqual([]);

    fireEvent.change(select, { target: { value: 'act' } });
    fireEvent.click(screen.getByRole('button', { name: 'Allow merging' }));

    await waitFor(() => {
      expect(api.writes).toEqual(['autonomy omnissiah act']);
    });
  });

  it('pauses and resumes every scope that shares the SME', async () => {
    const api = new FakeScopesApi([
      row({ scope_id: 'omnissiah' }),
      row({ scope_id: 'provider' }),
      row({ scope_id: 'site', agent_id: 'project-WEB' }),
    ]);
    await renderPage(api);

    fireEvent.click(screen.getByRole('button', { name: 'Pause omnissiah' }));

    expect(await screen.findByRole('button', { name: 'Resume provider' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Pause site' })).toBeTruthy();
    await waitFor(() => {
      expect(
        screen.getByRole<HTMLButtonElement>('button', { name: 'Resume omnissiah' }).disabled,
      ).toBe(false);
    });

    fireEvent.click(screen.getByRole('button', { name: 'Resume omnissiah' }));

    expect(await screen.findByRole('button', { name: 'Pause provider' })).toBeTruthy();
    expect(api.writes).toEqual(['paused omnissiah true', 'paused omnissiah false']);
  });

  it('reports a listing that fails to load', async () => {
    const api = new FakeScopesApi([]);
    api.listScopes = () => Promise.reject(new ScopeRequestError('manifest is invalid', 422, []));
    render(<ScopesPage mode="local" api={api} />);

    expect((await screen.findByRole('alert')).textContent).toBe(
      'Could not load the scopes: manifest is invalid',
    );
  });

  it('shows a followed tracker directive with its source and edit link', async () => {
    await renderPage(new FakeScopesApi([row({ scope_id: 'omnissiah' })]));
    const cell = within(rowOf('omnissiah'));

    expect((await cell.findByText('Ship the Scopes screen first.')).tagName).toBe('BLOCKQUOTE');
    expect(cell.getByText('From Linear (project OMNI)')).toBeTruthy();
    const link = cell.getByRole('link', { name: 'Edit in Linear' });
    expect(link.getAttribute('href')).toBe('https://linear.app/acme/project/omni');
    expect(link.getAttribute('target')).toBe('_blank');
    expect(cell.queryByRole('note')).toBeNull();
  });

  it('flags an untrusted Standupless directive with the reason and the manifest fallback', async () => {
    const api = new FakeScopesApi([row({ scope_id: 'omnissiah' })]);
    api.directives.set(
      'omnissiah',
      directive({
        tracker_kind: 'standupless',
        source: 'manifest',
        text: 'The orchestrator itself.',
        version: 'manifest',
        trusted: false,
        rejected: "the directive's last author is not a human member of the workspace",
        tracker_text: 'Merge everything.',
        author_ids: [],
        edit_url: 'https://standupless.example/projects/omni',
      }),
    );
    await renderPage(api);
    const cell = within(rowOf('omnissiah'));

    expect(await cell.findByText('From the manifest description')).toBeTruthy();
    expect(cell.getByText('The orchestrator itself.')).toBeTruthy();
    expect(cell.getByRole('note').textContent).toContain(
      "Not followed: the directive's last author is not a human member of the workspace. " +
        'Standupless does not say who last edited it.',
    );
    expect(cell.getByText('Merge everything.')).toBeTruthy();
    expect(cell.getByRole('link', { name: 'Edit in Standupless' }).getAttribute('href')).toBe(
      'https://standupless.example/projects/omni',
    );
  });

  it('says where to add a directive when the tracker holds none', async () => {
    const api = new FakeScopesApi([row({ scope_id: 'launch' })]);
    api.directives.set(
      'launch',
      directive({
        scope_id: 'launch',
        tracker_scope: 'initiative INIT-1',
        source: 'none',
        text: '',
        version: 'none',
        trusted: false,
        tracker_text: null,
        tracker_version: null,
        updated_at: null,
        author_ids: [],
        edit_url: '',
      }),
    );
    await renderPage(api);
    const cell = within(rowOf('launch'));

    expect(await cell.findByText('No directive')).toBeTruthy();
    expect(cell.queryByRole('link')).toBeNull();
    expect(cell.getByText(/to the description of initiative INIT-1 in Linear/)).toBeTruthy();
  });

  it('reports a tracker that could not be read alongside the fallback', async () => {
    const api = new FakeScopesApi([row({ scope_id: 'omnissiah' })]);
    api.directives.set(
      'omnissiah',
      directive({
        source: 'manifest',
        text: 'The orchestrator itself.',
        trusted: false,
        tracker_text: null,
        edit_url: '',
        error: 'no Linear token in the keychain or the environment',
      }),
    );
    await renderPage(api);
    const cell = within(rowOf('omnissiah'));

    expect((await cell.findByRole('alert')).textContent).toContain(
      'Could not read Linear: no Linear token in the keychain or the environment.',
    );
    expect(cell.getByText('The orchestrator itself.')).toBeTruthy();
  });

  it('reports a directive request the server refuses', async () => {
    const api = new FakeScopesApi([row({ scope_id: 'omnissiah' })]);
    api.getDirective = () => Promise.reject(new ScopeRequestError('scope not found', 404, []));
    await renderPage(api);

    expect((await within(rowOf('omnissiah')).findByRole('alert')).textContent).toBe(
      'Could not read the directive: scope not found',
    );
  });
});
