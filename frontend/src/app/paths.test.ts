import { describe, expect, it } from 'vitest';

import { paths, withQuery } from './paths';

describe('withQuery', () => {
  it('drops empty and false values', () => {
    expect(withQuery('/x', { a: '1', b: '', c: null, d: undefined, e: false, f: true })).toBe(
      '/x?a=1&f=1',
    );
  });

  it('leaves a bare path alone', () => {
    expect(withQuery('/x', {})).toBe('/x');
  });
});

describe('paths', () => {
  it('builds chat paths', () => {
    expect(paths.chat()).toBe('/chat');
    expect(paths.chat(null)).toBe('/chat');
    expect(paths.chat('a b')).toBe('/chat/a%20b');
    expect(paths.chat('t1', { turn: 'u2', inspect: true })).toBe('/chat/t1?turn=u2&inspect=1');
  });

  it('leaves default views out of the agents query', () => {
    expect(paths.agents({ view: 'tree' })).toBe('/agents');
    expect(paths.agents({ view: 'table', q: 'car' })).toBe('/agents?view=table&q=car');
    expect(paths.agent('project-CAR', 'overview')).toBe('/agents/project-CAR');
    expect(paths.agent('project-CAR', 'activity')).toBe('/agents/project-CAR?tab=activity');
    expect(paths.subagent('project-CAR', 'WebbPulse/CarModPicker', 'fix-login')).toBe(
      '/agents/project-CAR#subagent-WebbPulse%2FCarModPicker%2Ffix-login',
    );
  });

  it('trims activity filters', () => {
    expect(paths.activity({ agent: ' project-CAR ', issue: '' })).toBe(
      '/activity?agent=project-CAR',
    );
  });

  it('encodes scope ids', () => {
    expect(paths.scope('a/b')).toBe('/scopes/a%2Fb');
  });
});
