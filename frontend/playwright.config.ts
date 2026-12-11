/**
 * Playwright configuration for the local UI's end-to-end suite.
 *
 * The web server is `tests/e2e_ui/serve.py`: `omnissiah ui`'s application over a seeded
 * install in a fresh directory, with the fake runtime and tracker and every real model
 * client blocked. Only Chromium runs, headless, with no retries.
 */

import { mkdtempSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import { defineConfig, devices } from '@playwright/test';

process.env.OMNISSIAH_E2E_PORT ??= '8791';
process.env.OMNISSIAH_E2E_HOME ??= mkdtempSync(join(tmpdir(), 'omnissiah-e2e-'));

const baseURL = `http://127.0.0.1:${process.env.OMNISSIAH_E2E_PORT}`;

export default defineConfig({
  tsconfig: './tsconfig.e2e.json',
  testDir: './e2e',
  testMatch: '**/*.e2e.ts',
  fullyParallel: false,
  workers: 1,
  forbidOnly: true,
  retries: 0,
  reporter: [['list'], ['html', { open: 'never' }]],
  use: {
    baseURL,
    headless: true,
    trace: 'retain-on-failure',
  },
  projects: [{ name: 'chromium', use: { ...devices['Desktop Chrome'] } }],
  webServer: {
    command: 'npm run build && cd .. && uv run --no-sync python -m tests.e2e_ui.serve',
    url: `${baseURL}/`,
    reuseExistingServer: false,
    timeout: 120_000,
    stdout: 'pipe',
  },
});
