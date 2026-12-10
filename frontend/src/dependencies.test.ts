import { describe, expect, it } from 'vitest';

import manifest from '../package.json';

const HOSTED_ONLY_PACKAGES = [
  '@webbpulse/auth',
  '@webbpulse/tenancy',
  '@webbpulse/billing',
  '@webbpulse/discovery',
  '@webbpulse/error-reporting',
];

describe('package manifest', () => {
  it('bundles no hosted-only WebbPulse package', () => {
    const shipped = Object.keys(manifest.dependencies);

    for (const name of HOSTED_ONLY_PACKAGES) {
      expect(shipped).not.toContain(name);
    }
  });
});
