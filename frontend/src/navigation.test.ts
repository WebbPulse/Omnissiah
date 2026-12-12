import { describe, expect, it } from 'vitest';

import { NAV_ITEMS, navigationFor, sectionAt } from './navigation';

describe('navigationFor', () => {
  it('gives local mode the chat landing page and the scope, budget and agent slots', () => {
    expect(navigationFor('local').map((item) => item.id)).toEqual([
      'chat',
      'scopes',
      'budgets',
      'agents',
      'audit',
      'constraints',
    ]);
  });

  it('gives local mode no organisation, tenant, billing or sign-in section', () => {
    const labels = navigationFor('local').map((item) => item.label.toLowerCase());

    for (const hostedOnly of ['organization', 'tenant', 'billing', 'sign in', 'account']) {
      expect(labels).not.toContain(hostedOnly);
    }
  });
});

describe('sectionAt', () => {
  it('finds the section a path belongs to, ignoring a trailing slash', () => {
    expect(sectionAt(NAV_ITEMS, '/budgets').id).toBe('budgets');
    expect(sectionAt(NAV_ITEMS, '/agents/').id).toBe('agents');
    expect(sectionAt(NAV_ITEMS, '/').id).toBe('chat');
  });

  it('marks only the chat section as filling the viewport', () => {
    expect(NAV_ITEMS.filter((item) => item.fill === true).map((item) => item.id)).toEqual(['chat']);
  });

  it('falls back to the first section for an unknown path', () => {
    expect(sectionAt(NAV_ITEMS, '/unknown').id).toBe('chat');
  });

  it('refuses an empty section list', () => {
    expect(() => sectionAt([], '/')).toThrow('There are no sections');
  });
});
