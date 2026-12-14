import { cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';

import {
  createMergeHaltsApi,
  MergeHaltRequestError,
  parseMergeHalts,
  type MergeHaltView,
  type MergeHaltsApi,
  type MergeHaltsView,
} from '../../api/mergeHalts';
import { clearPolledQueryCache } from '../../vendor/webbpulse-api-client/src/react';
import { renderGovernance, type RenderGovernanceResult } from '../scopes/renderGovernance';

afterEach(() => {
  cleanup();
  clearPolledQueryCache();
});

/**
 * Builds one merge halt with sensible defaults.
 *
 * @param overrides - The fields to change.
 * @returns The halt.
 */
function halt(overrides: Partial<MergeHaltView> = {}): MergeHaltView {
  return {
    repository: 'webbpulse/site',
    kind: 'unverified',
    reason: 'the rulesets could not be read',
    base_ref: 'main',
    pull_request: 42,
    issue: 'OMNI-443',
    merge_sha: null,
    clearable: true,
    ...overrides,
  };
}

/** A fake API that keeps the halts in memory and can refuse the next clear. */
class FakeMergeHaltsApi implements MergeHaltsApi {
  halts: MergeHaltView[];
  refuseNext: string | null = null;
  readonly cleared: string[] = [];

  /**
   * Builds the fake.
   *
   * @param halts - The stored halts.
   */
  constructor(halts: MergeHaltView[]) {
    this.halts = halts;
  }

  listMergeHalts = (): Promise<MergeHaltsView> => Promise.resolve({ halts: this.halts });

  clearMergeHalt = (repository: string): Promise<MergeHaltView> => {
    this.cleared.push(repository);
    if (this.refuseNext !== null) {
      const detail = this.refuseNext;
      this.refuseNext = null;
      return Promise.reject(new MergeHaltRequestError(detail, 409));
    }
    const found = this.halts.find((item) => item.repository === repository) ?? halt();
    this.halts = this.halts.filter((item) => item.repository !== repository);
    return Promise.resolve(found);
  };
}

/**
 * Renders the constraints page, with no constraints, over a fake halts API.
 *
 * @param api - The fake API.
 * @returns The render result.
 */
function renderPage(api: FakeMergeHaltsApi): RenderGovernanceResult {
  return renderGovernance('/constraints', {
    apis: { mergeHalts: api },
    routes: { '/constraints': { constraints: [], principal: 'alice', may_write: true } },
  });
}

/**
 * Waits for the merge halts table.
 *
 * @returns The table.
 */
function findTable(): Promise<HTMLElement> {
  return screen.findByRole('table', { name: 'Merge halts' });
}

describe('MergeHaltsPanel', () => {
  it('lists each halt with its repository, kind, reason and merge', async () => {
    renderPage(
      new FakeMergeHaltsApi([
        halt(),
        halt({
          repository: 'webbpulse/omnissiah',
          kind: 'bypass',
          reason: 'merged past a ruleset',
          pull_request: 7,
          issue: 'OMNI-9',
          merge_sha: 'abc123',
          clearable: false,
        }),
      ]),
    );

    const table = await findTable();
    expect(table.textContent).toContain('webbpulse/site');
    expect(table.textContent).toContain('Unverified');
    expect(table.textContent).toContain('the rulesets could not be read');
    expect(table.textContent).toContain('PR #42');
    expect(table.textContent).toContain('OMNI-443');
    expect(table.textContent).toContain('webbpulse/omnissiah');
    expect(table.textContent).toContain('Ruleset bypassed');
    expect(table.textContent).toContain('PR #7');
  });

  it('offers a clear only for a clearable halt', async () => {
    renderPage(
      new FakeMergeHaltsApi([
        halt(),
        halt({ repository: 'webbpulse/omnissiah', kind: 'bypass', clearable: false }),
      ]),
    );

    const table = await findTable();
    expect(within(table).getByRole('button', { name: 'Clear webbpulse/site' })).toBeTruthy();
    expect(within(table).queryByRole('button', { name: 'Clear webbpulse/omnissiah' })).toBeNull();
  });

  it('clears a halt and refetches the list', async () => {
    const api = new FakeMergeHaltsApi([halt()]);
    renderPage(api);

    fireEvent.click(
      within(await findTable()).getByRole('button', { name: 'Clear webbpulse/site' }),
    );

    await waitFor(() => {
      expect(api.cleared).toEqual(['webbpulse/site']);
    });
    expect(await screen.findByText('No merge halts')).toBeTruthy();
  });

  it("shows the server's refusal when a clear fails", async () => {
    const api = new FakeMergeHaltsApi([halt()]);
    api.refuseNext = 'merging in webbpulse/site stopped on a bypass';
    renderPage(api);

    fireEvent.click(
      within(await findTable()).getByRole('button', { name: 'Clear webbpulse/site' }),
    );

    expect((await screen.findByRole('alert')).textContent).toBe(
      'Could not clear webbpulse/site: merging in webbpulse/site stopped on a bypass',
    );
    expect((await findTable()).textContent).toContain('webbpulse/site');
  });

  it('shows an empty state when no repository has stopped merging', async () => {
    renderPage(new FakeMergeHaltsApi([]));

    expect(await screen.findByText('No merge halts')).toBeTruthy();
    expect(screen.getByText('SMEs may merge in every repository.')).toBeTruthy();
  });
});

describe('createMergeHaltsApi', () => {
  it('posts the clear to the owner and name path and parses the cleared halt', async () => {
    const calls: { url: string; method: string | undefined }[] = [];
    const api = createMergeHaltsApi({
      baseUrl: '/api/',
      fetch: (url, init) => {
        calls.push({ url, method: init.method });
        return Promise.resolve(Response.json(halt()));
      },
    });

    const cleared = await api.clearMergeHalt('webbpulse/site');

    expect(calls).toEqual([{ url: '/api/merge-halts/webbpulse/site/clear', method: 'POST' }]);
    expect(cleared.repository).toBe('webbpulse/site');
  });

  it("raises the server's detail with the status on a refused clear", async () => {
    const conflict = { title: 'Conflict', detail: 'not clearable here' };
    const api = createMergeHaltsApi({
      baseUrl: '/api',
      fetch: () => Promise.resolve(Response.json(conflict, { status: 409 })),
    });

    const refused = api.clearMergeHalt('webbpulse/site');

    await expect(refused).rejects.toBeInstanceOf(MergeHaltRequestError);
    await expect(refused).rejects.toMatchObject({ status: 409, message: 'not clearable here' });
  });

  it('refuses a repository that is not owner/name without calling the API', async () => {
    const calls: string[] = [];
    const api = createMergeHaltsApi({
      baseUrl: '/api',
      fetch: (url) => {
        calls.push(url);
        return Promise.resolve(Response.json(halt()));
      },
    });

    await expect(api.clearMergeHalt('webbpulse')).rejects.toMatchObject({ status: 400 });
    expect(calls).toEqual([]);
  });
});

describe('parseMergeHalts', () => {
  it('accepts a halt without a merge commit', () => {
    const parsed = parseMergeHalts({ halts: [{ ...halt(), merge_sha: undefined }] });

    expect(parsed.halts[0]?.merge_sha).toBeNull();
  });

  it('refuses an unknown kind', () => {
    expect(() => parseMergeHalts({ halts: [{ ...halt(), kind: 'other' }] })).toThrow('kind');
  });
});
