import { describe, expect, it } from 'vitest';

import { navigationFor } from './navigation';

describe('navigationFor', () => {
  it('gives local mode the home page and the scope, budget and agent slots', () => {
    expect(navigationFor('local').map((item) => item.id)).toEqual([
      'home',
      'scopes',
      'budgets',
      'agents',
    ]);
  });

  it('gives local mode no organisation, tenant, billing or sign-in section', () => {
    const labels = navigationFor('local').map((item) => item.label.toLowerCase());

    for (const hostedOnly of ['organization', 'tenant', 'billing', 'sign in', 'account']) {
      expect(labels).not.toContain(hostedOnly);
    }
  });
});
