import { describe, expect, it } from 'vitest';

import { entry } from './fixtures';
import { formatAt, groupByTurn, outcomeLabel } from './format';
import { agentFromHash, agentHref, auditHref, filtersFromSearch } from './links';

describe('groupByTurn', () => {
  it('keeps consecutive actions of one agent’s turn together', () => {
    const entries = [
      entry({ seq: 4, turn: 't2' }),
      entry({ seq: 3, turn: 't2' }),
      entry({ seq: 2, turn: 't2', agent_id: 'project-CAR' }),
      entry({ seq: 1, turn: 't1' }),
    ];

    expect(
      groupByTurn(entries).map((group) => [group.agentId, group.turn, group.entries.length]),
    ).toEqual([
      ['project-OMNI', 't2', 2],
      ['project-CAR', 't2', 1],
      ['project-OMNI', 't1', 1],
    ]);
  });
});

describe('format', () => {
  it('labels outcomes and formats times in UTC', () => {
    expect(outcomeLabel('shadowed')).toBe('Shadowed');
    expect(formatAt('2026-12-10T12:00:01+00:00')).toBe('2026-12-10 12:00:01 UTC');
    expect(formatAt('not a time')).toBe('not a time');
  });
});

describe('links', () => {
  it('round-trips the filters through a URL', () => {
    const href = auditHref({ agent: 'project-OMNI', issue: '', turn: 'abc' });

    expect(href).toBe('/audit?agent=project-OMNI&turn=abc');
    expect(filtersFromSearch(href.slice('/audit'.length))).toEqual({
      agent: 'project-OMNI',
      issue: '',
      turn: 'abc',
    });
    expect(auditHref({})).toBe('/audit');
  });

  it('links to an agent’s row and reads it back from the fragment', () => {
    const href = agentHref('project-OMNI');

    expect(href).toBe('/agents#agent-project-OMNI');
    expect(agentFromHash(href.slice('/agents'.length))).toBe('project-OMNI');
    expect(agentFromHash('#spend')).toBeNull();
    expect(agentFromHash('')).toBeNull();
  });
});
