/**
 * Runtime configuration for the Omnissiah UI: the shared WebbPulse app config
 * plus the build mode, which decides which parts of the UI exist at all.
 */

import {
  ConfigReader,
  loadAppConfig,
  type AppConfig,
  type ViteEnv,
} from './vendor/webbpulse-config/src';

/** The modes one codebase builds for: the local install now, hosted later. */
export const UI_MODES = ['local', 'hosted'] as const;

/** One of {@link UI_MODES}. */
export type UiMode = (typeof UI_MODES)[number];

/** The validated configuration the UI holds for its lifetime. */
export interface OmnissiahConfig extends AppConfig {
  /** Which deployment the bundle was built for. */
  mode: UiMode;
}

/**
 * Reads and validates the UI configuration from a Vite environment bag.
 *
 * The mode comes from `VITE_OMNISSIAH_MODE` and defaults to `local`. The API
 * defaults to `/api` on the same origin, which is where `omnissiah ui` serves it.
 *
 * @param env - The Vite environment bag, normally `import.meta.env`.
 * @returns The validated configuration.
 * @throws {@link ConfigError} When any variable is missing or malformed.
 */
export function loadOmnissiahConfig(env: ViteEnv): OmnissiahConfig {
  const reader = new ConfigReader(env);
  const mode = reader.oneOf('VITE_OMNISSIAH_MODE', UI_MODES, 'local');
  reader.assertValid();
  const app = loadAppConfig(env, { defaultApiBaseUrl: '/api', defaultAppName: 'Omnissiah' });
  return { ...app, mode };
}
