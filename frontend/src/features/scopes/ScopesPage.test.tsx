import { cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';

import type { AutonomyLevel } from '../../api/contract';
import {
  ScopeRequestError,
  type ScopeDirective,
  type ScopeListing,
  type ScopeRow,
  type ScopesApi,
} from '../../api/scopes';
import { clearPolledQueryCache } from '../../vendor/webbpulse-api-client/src/react';
import { renderGovernance } from './renderGovernance';

afterEach(() => {
  cleanup();
  clearPolledQueryCache();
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
 * Renders the scopes list over a fake API and waits for the table.
 *
 * @param api - The fake API.
 * @param path - The path to open.
 * @returns The scopes table.
 */
async function renderList(api: FakeScopesApi, path = '/scopes'): Promise<HTMLElement> {
  renderGovernance(path, { apis: { scopes: api } });
  return screen.findByRole('table', { name: 'Scopes' });
}

/**
 * Renders one scope's page over a fake API and waits for its controls.
 *
 * @param api - The fake API.
 * @param scopeId - The scope to open.
 * @returns The page's autonomy control.
 */
async function renderDetail(api: FakeScopesApi, scopeId: string): Promise<HTMLElement> {
  renderGovernance(`/scopes/${scopeId}`, { apis: { scopes: api } });
  return screen.findByRole('group', { name: `Autonomy for ${scopeId}` });
}

/**
 * Finds the table row of one scope.
 *
 * @param scopeId - The scope.
 * @returns The row.
 */
function rowOf(scopeId: string): HTMLElement {
  const element = screen.getByRole('link', { name: scopeId }).closest('tr');
  if (element === null) {
    throw new Error(`no row for ${scopeId}`);
  }
  return element;
}

/**
 * Finds the standing directive panel once it renders.
 *
 * @returns The panel's body.
 */
async function directivePanel(): Promise<HTMLElement> {
  await screen.findByText('Standing directive');
  const element = document.querySelector<HTMLElement>('[data-slot="standing-directive"]');
  if (element === null) {
    throw new Error('no directive panel');
  }
  return element;
}

describe('ScopesPage', () => {
  it('lists every scope with its tracker, SME, autonomy and switches', async () => {
    await renderList(
      new FakeScopesApi([
        row({ scope_id: 'omnissiah', sme_status: 'running' }),
        row({
          scope_id: 'site',
          tracker: 'project WEB',
          agent_id: null,
          sme_status: null,
          autonomy: 'act',
          source: 'override',
        }),
      ]),
    );
    const omni = within(rowOf('omnissiah'));
    expect(omni.getByRole('link', { name: 'project OMNI' })).toBeTruthy();
    const agent = omni.getByRole('link', { name: 'project-OMNI' });
    expect(agent.getAttribute('href')).toBe('/agents/project-OMNI');
    expect(omni.getByText('Running')).toBeTruthy();
    const meter = omni.getByRole('meter', { name: 'Autonomy' });
    expect(meter.getAttribute('aria-valuetext')).toBe('propose');
    const enabled = omni.getByRole('switch', { name: 'Enable omnissiah' });
    expect(enabled.getAttribute('aria-checked')).toBe('true');

    const site = within(rowOf('site'));
    expect(site.getByText('No SME yet')).toBeTruthy();
    expect(site.getByTitle('The manifest sets propose')).toBeTruthy();
    expect(site.getByRole('switch', { name: 'Pause site' }).hasAttribute('disabled')).toBe(true);
    expect(screen.getByText(/The ad hoc SME answers summonses/)).toBeTruthy();
  });

  it('filters the list by the search in the URL', async () => {
    await renderList(
      new FakeScopesApi([row({ scope_id: 'omnissiah' }), row({ scope_id: 'site' })]),
      '/scopes?q=site',
    );
    expect(screen.getByRole('link', { name: 'site' })).toBeTruthy();
    expect(screen.queryByRole('link', { name: 'omnissiah' })).toBeNull();

    fireEvent.change(screen.getByRole('searchbox', { name: 'Search scopes' }), {
      target: { value: '' },
    });
    expect(await screen.findByRole('link', { name: 'omnissiah' })).toBeTruthy();
  });

  it('opts a scope out and keeps the stored state', async () => {
    const api = new FakeScopesApi([row({ scope_id: 'omnissiah' })]);
    await renderList(api);

    fireEvent.click(screen.getByRole('switch', { name: 'Enable omnissiah' }));

    await waitFor(() => {
      expect(api.writes).toEqual(['enabled omnissiah false']);
    });
    await waitFor(() => {
      expect(
        screen.getByRole('switch', { name: 'Enable omnissiah' }).getAttribute('aria-checked'),
      ).toBe('false');
    });
  });

  it('rolls a refused write back to the stored row and raises the error', async () => {
    const api = new FakeScopesApi([row({ scope_id: 'omnissiah' })]);
    api.refuseNext = 'scope is not in the manifest';
    await renderList(api);

    fireEvent.click(screen.getByRole('switch', { name: 'Enable omnissiah' }));

    expect(await screen.findByText('scope is not in the manifest')).toBeTruthy();
    expect(screen.getByText('Could not change omnissiah')).toBeTruthy();
    expect(
      screen.getByRole('switch', { name: 'Enable omnissiah' }).getAttribute('aria-checked'),
    ).toBe('true');
  });

  it('says where scopes come from when the manifest has none', async () => {
    renderGovernance('/scopes', { apis: { scopes: new FakeScopesApi([]) } });

    expect(await screen.findByText('No scopes')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Check again' })).toBeTruthy();
  });

  it('reports a listing that fails to load', async () => {
    const api = new FakeScopesApi([]);
    api.listScopes = () => Promise.reject(new ScopeRequestError('manifest is invalid', 500, []));
    renderGovernance('/scopes', { apis: { scopes: api } });

    expect(await screen.findByText('Could not load the scopes: manifest is invalid')).toBeTruthy();
    expect(screen.getByRole('button', { name: /retry|try again/i })).toBeTruthy();
  });
});

describe('ScopeDetailPage', () => {
  it('sets and resets an autonomy override', async () => {
    const api = new FakeScopesApi([row({ scope_id: 'omnissiah' })]);
    const control = within(await renderDetail(api, 'omnissiah'));

    fireEvent.click(control.getByRole('button', { name: 'Observe' }));
    await waitFor(() => {
      expect(api.writes).toEqual(['autonomy omnissiah observe']);
    });
    fireEvent.click(await screen.findByRole('button', { name: 'Reset to manifest (Propose)' }));

    await waitFor(() => {
      expect(api.writes).toEqual(['autonomy omnissiah observe', 'clear omnissiah']);
    });
    expect(await screen.findByText('Set by the manifest.')).toBeTruthy();
  });

  it('asks for confirmation before letting the SME merge', async () => {
    const api = new FakeScopesApi([row({ scope_id: 'omnissiah' })]);
    const control = within(await renderDetail(api, 'omnissiah'));

    fireEvent.click(control.getByRole('button', { name: 'Act' }));
    const confirm = await screen.findByRole('dialog', { name: 'Allow omnissiah to merge?' });
    const dialog = within(confirm);
    expect(api.writes).toEqual([]);

    fireEvent.click(dialog.getByRole('button', { name: 'Allow merging' }));
    await waitFor(() => {
      expect(api.writes).toEqual(['autonomy omnissiah act']);
    });
  });

  it('pauses the SME the scope attaches to', async () => {
    const api = new FakeScopesApi([
      row({ scope_id: 'omnissiah' }),
      row({ scope_id: 'omnissiah-docs' }),
    ]);
    await renderDetail(api, 'omnissiah');

    fireEvent.click(screen.getByRole('switch', { name: 'Pause omnissiah' }));

    await waitFor(() => {
      expect(api.writes).toEqual(['paused omnissiah true']);
    });
    await waitFor(() => {
      expect(
        screen.getByRole('switch', { name: 'Pause omnissiah' }).getAttribute('aria-checked'),
      ).toBe('true');
    });
  });

  it('says when the manifest has no such scope', async () => {
    renderGovernance('/scopes/missing', {
      apis: { scopes: new FakeScopesApi([row({ scope_id: 'omnissiah' })]) },
    });

    expect(await screen.findByText('The manifest has no scope called missing.')).toBeTruthy();
    const links = screen.getAllByRole('link', { name: 'All scopes' });
    expect(links.map((link) => link.getAttribute('href'))).toEqual(['/scopes', '/scopes']);
  });

  it('shows a followed tracker directive with its source and edit link', async () => {
    await renderDetail(new FakeScopesApi([row({ scope_id: 'omnissiah' })]), 'omnissiah');
    const panel = within(await directivePanel());

    expect((await panel.findByText('Ship the Scopes screen first.')).tagName).toBe('BLOCKQUOTE');
    expect(panel.getByText('From Linear (project OMNI)')).toBeTruthy();
    const link = panel.getByRole('link', { name: 'Edit in Linear' });
    expect(link.getAttribute('href')).toBe('https://linear.app/acme/project/omni');
    expect(link.getAttribute('target')).toBe('_blank');
    expect(panel.queryByRole('note')).toBeNull();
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
    await renderDetail(api, 'omnissiah');
    const panel = within(await directivePanel());

    expect(await panel.findByText('From the manifest description')).toBeTruthy();
    expect(panel.getByText('The orchestrator itself.')).toBeTruthy();
    expect(panel.getByRole('note').textContent).toContain(
      "Not followed: the directive's last author is not a human member of the workspace. " +
        'Standupless does not say who last edited it.',
    );
    expect(panel.getByText('Merge everything.')).toBeTruthy();
    expect(panel.getByRole('link', { name: 'Edit in Standupless' }).getAttribute('href')).toBe(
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
    await renderDetail(api, 'launch');
    const panel = within(await directivePanel());

    expect(await panel.findByText('No directive')).toBeTruthy();
    expect(panel.queryByRole('link')).toBeNull();
    expect(panel.getByText(/to the description of initiative INIT-1 in Linear/)).toBeTruthy();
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
    await renderDetail(api, 'omnissiah');
    const panel = within(await directivePanel());

    expect((await panel.findByRole('alert')).textContent).toContain(
      'Could not read Linear: no Linear token in the keychain or the environment.',
    );
    expect(panel.getByText('The orchestrator itself.')).toBeTruthy();
  });

  it('reports a directive request the server refuses', async () => {
    const api = new FakeScopesApi([row({ scope_id: 'omnissiah' })]);
    api.getDirective = () => Promise.reject(new ScopeRequestError('scope not found', 404, []));
    await renderDetail(api, 'omnissiah');
    const panel = within(await directivePanel());

    expect(await panel.findByText('Could not read the directive: scope not found')).toBeTruthy();
  });
});
