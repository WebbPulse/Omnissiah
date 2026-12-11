import { ConfigError } from './vendor/webbpulse-config/src';
import { describe, expect, it } from 'vitest';

import { loadOmnissiahConfig } from './config';

describe('loadOmnissiahConfig', () => {
  it('defaults to local mode with the API on the same origin', () => {
    const config = loadOmnissiahConfig({ MODE: 'production', PROD: true, DEV: false });

    expect(config.mode).toBe('local');
    expect(config.apiBaseUrl).toBe('/api');
    expect(config.appName).toBe('Omnissiah');
  });

  it('accepts the hosted mode', () => {
    const config = loadOmnissiahConfig({ MODE: 'production', VITE_OMNISSIAH_MODE: 'hosted' });

    expect(config.mode).toBe('hosted');
  });

  it('rejects an unknown mode', () => {
    expect(() => loadOmnissiahConfig({ VITE_OMNISSIAH_MODE: 'cloud' })).toThrow(ConfigError);
  });
});
