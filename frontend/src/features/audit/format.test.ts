import { describe, expect, it } from 'vitest';

import { entry } from './fixtures';
import {
  activitySearch,
  formatAt,
  groupByTurn,
  matchesOutcome,
  outcomeLabel,
  parseActivityQuery,
  patchActivity,
  shortTurn,
} from './format';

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

describe('activity query', () => {
  it('reads known filters and drops the rest', () => {
    const params = new URLSearchParams(
      'agent=project-OMNI&issue=+&turn=abc&outcome=denied&before=40&entry=x&tab=activity',
    );

    expect(parseActivityQuery(params)).toEqual({
      agent: 'project-OMNI',
      turn: 'abc',
      outcome: 'denied',
      before: 40,
    });
    expect(parseActivityQuery(new URLSearchParams('outcome=maybe&before=0'))).toEqual({});
  });

  it('writes the filters back in a stable order', () => {
    expect(activitySearch({ entry: 3, agent: 'project-OMNI' }, { tab: 'activity' })).toBe(
      '?tab=activity&agent=project-OMNI&entry=3',
    );
    expect(activitySearch({})).toBe('');
  });

  it('filters outcomes and shortens turns', () => {
    expect(matchesOutcome(entry({ outcome: 'done' }), { outcome: 'denied' })).toBe(false);
    expect(matchesOutcome(entry({ outcome: 'done' }), {})).toBe(true);
    expect(shortTurn('abcdefghijkl')).toBe('abcdefgh');
    expect(shortTurn('')).toBe('None');
  });
});

describe('patchActivity', () => {
  it('sets, trims and drops filters', () => {
    const query = { agent: 'project-OMNI', before: 9, entry: 4 };

    expect(patchActivity(query, { issue: ' OMNI-1 ', before: null, entry: null })).toEqual({
      agent: 'project-OMNI',
      issue: 'OMNI-1',
    });
    expect(patchActivity(query, { agent: '', outcome: 'failed' })).toEqual({
      outcome: 'failed',
      before: 9,
      entry: 4,
    });
  });
});
