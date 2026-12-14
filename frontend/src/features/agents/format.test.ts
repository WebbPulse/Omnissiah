import { describe, expect, it } from 'vitest';

import {
  agentFromHash,
  countByState,
  describeCounts,
  formatCountdown,
  formatRelative,
  formatUsd,
  isDeferred,
  kindLabel,
  runningSubagents,
  statusLabel,
  treeKind,
  truncateMiddle,
} from './format';
import { agent, subagent } from './fixtures';

describe('formatUsd', () => {
  it('rounds to the cent', () => {
    expect(formatUsd(1.505)).toBe('$1.51');
    expect(formatUsd(0)).toBe('$0.00');
  });
});

describe('formatRelative', () => {
  const now = '2026-12-10T12:00:00Z';

  it.each([
    ['2026-12-10T11:57:00Z', '3 minutes ago'],
    ['2026-12-10T12:00:00Z', 'now'],
    ['2026-12-10T14:00:00Z', 'in 2 hours'],
    ['2026-12-08T12:00:00Z', '2 days ago'],
  ])('describes %s as %s', (at, expected) => {
    expect(formatRelative(at, now)).toBe(expected);
  });

  it('shows a dash for a missing or unreadable time', () => {
    expect(formatRelative(null, now)).toBe('—');
    expect(formatRelative('not a time', now)).toBe('—');
  });
});

describe('statusLabel', () => {
  it('capitalises a status', () => {
    expect(statusLabel('running')).toBe('Running');
  });
});

describe('kindLabel and treeKind', () => {
  it('names a kind and maps it onto the tree', () => {
    expect(kindLabel('adhoc')).toBe('Ad hoc');
    expect(treeKind('workspace')).toBe('root');
    expect(treeKind('project')).toBe('project');
  });
});

describe('formatCountdown', () => {
  const now = Date.parse('2026-12-10T12:00:00Z');

  it.each([
    ['2026-12-10T12:00:42Z', '42s left'],
    ['2026-12-10T12:04:05Z', '4m 05s left'],
    ['2026-12-10T14:03:00Z', '2h 03m left'],
    ['2026-12-10T11:59:00Z', 'Expired'],
    ['not a time', 'Unknown'],
  ])('describes a lease ending %s as %s', (at, expected) => {
    expect(formatCountdown(at, now)).toBe(expected);
  });
});

describe('agentFromHash', () => {
  it('reads the agent from an older link and ignores other fragments', () => {
    expect(agentFromHash('#agent-project-OMNI')).toBe('project-OMNI');
    expect(agentFromHash('agent-project%2DWEB')).toBe('project-WEB');
    expect(agentFromHash('#spend')).toBeNull();
    expect(agentFromHash('#agent-')).toBeNull();
    expect(agentFromHash('#%E0%A4%A')).toBeNull();
    expect(agentFromHash('')).toBeNull();
  });
});

describe('countByState', () => {
  it('counts subagents in each state', () => {
    const counts = countByState([
      subagent(),
      subagent({ name: 'b', state: 'running' }),
      subagent({ name: 'c', status: 'queued', state: 'queued' }),
      subagent({ name: 'd', status: 'unverified', state: 'failed' }),
    ]);

    expect(counts).toEqual({ queued: 1, running: 2, finished: 0, failed: 1 });
    expect(describeCounts(counts)).toBe('1 queued, 2 running, 0 finished, 1 failed');
  });
});

describe('runningSubagents', () => {
  it('counts only the subagents running now', () => {
    const spawned = agent({
      subagents: [
        subagent(),
        subagent({ name: 'queued', status: 'queued', state: 'queued' }),
        subagent({ name: 'done', status: 'done', state: 'finished' }),
      ],
    });

    expect(runningSubagents(spawned)).toBe(1);
    expect(runningSubagents(agent())).toBe(0);
  });
});

describe('isDeferred', () => {
  const now = Date.parse('2026-12-10T12:00:00Z');

  it('holds a wake whose time is still ahead', () => {
    expect(isDeferred('2026-12-10T12:05:00Z', now)).toBe(true);
  });

  it('treats a passed, missing or unreadable time as ready', () => {
    expect(isDeferred('2026-12-10T11:55:00Z', now)).toBe(false);
    expect(isDeferred(null, now)).toBe(false);
    expect(isDeferred('soon', now)).toBe(false);
  });
});

describe('truncateMiddle', () => {
  it('keeps text that fits', () => {
    expect(truncateMiddle('omni-7-fix-login', 20)).toBe('omni-7-fix-login');
  });

  it('cuts the middle of text that does not fit', () => {
    const cut = truncateMiddle('.claude/worktrees/omni-434-agent-page-polish', 21);

    expect(cut).toBe('.claude/wo…age-polish');
    expect(cut).toHaveLength(21);
  });
});
