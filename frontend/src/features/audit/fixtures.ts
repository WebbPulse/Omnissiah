/**
 * Test fixtures for the audit screen: sample actions and a fake API.
 */

import type { AuditApi, AuditEntry, AuditQuery } from '../../api/audit';
import { AuditApiError } from '../../api/audit';

/**
 * Builds a recorded action with sensible defaults.
 *
 * @param overrides - Fields to change.
 * @returns The action.
 */
export function entry(overrides: Partial<AuditEntry> = {}): AuditEntry {
  return {
    seq: 1,
    at: '2026-12-10T12:00:00Z',
    agent_id: 'project-OMNI',
    tool: 'get_issue',
    outcome: 'done',
    target: 'OMNI-1',
    detail: '',
    writes: false,
    shadow: false,
    issue: 'OMNI-1',
    cause: ['e1'],
    turn: 'aaaaaaaaaaaa',
    ...overrides,
  };
}

/** A fake API whose state the test can inspect and change. */
export interface FakeAuditApi extends AuditApi {
  /** Every recorded action, newest first. */
  entries: AuditEntry[];
  /** The page requests received, in order. */
  queries: AuditQuery[];
  /** When set, every read fails with this message. */
  failReads: string | null;
}

/**
 * Builds a fake API that filters and pages its in-memory actions like the server.
 *
 * @param entries - The actions, newest first.
 * @returns The fake.
 */
export function fakeAuditApi(entries: AuditEntry[] = [entry()]): FakeAuditApi {
  const fake: FakeAuditApi = {
    entries,
    queries: [],
    failReads: null,
    listAudit: (query) => {
      fake.queries.push(query);
      if (fake.failReads !== null) {
        return Promise.reject(new AuditApiError(fake.failReads, 500));
      }
      const matching = fake.entries.filter(
        (item) =>
          (query.agent === '' || item.agent_id === query.agent) &&
          (query.issue === '' || item.issue === query.issue) &&
          (query.turn === '' || item.turn === query.turn) &&
          (query.before === null || item.seq < query.before),
      );
      const page = matching.slice(0, query.limit);
      const last = page.at(-1);
      return Promise.resolve({
        entries: page,
        next_before: matching.length > query.limit && last !== undefined ? last.seq : null,
      });
    },
    latestAudit: () => {
      const latest = new Map<string, AuditEntry>();
      for (const item of fake.entries) {
        if (!latest.has(item.agent_id)) {
          latest.set(item.agent_id, item);
        }
      }
      return Promise.resolve({ entries: [...latest.values()] });
    },
  };
  return fake;
}
