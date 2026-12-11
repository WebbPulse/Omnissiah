/**
 * Shared harness for the local UI suite: the seeded install, the CLI, the session and
 * the guard that keeps every page on 127.0.0.1.
 */

import { execFileSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { join, resolve } from 'node:path';

import { test as base, expect, type Page, type TestInfo } from '@playwright/test';

/**
 * Reads an environment variable the Playwright config sets.
 *
 * @param name - The variable.
 * @returns Its value.
 * @throws Error when it is unset.
 */
function required(name: string): string {
  const value = process.env[name];
  if (value === undefined || value === '') {
    throw new Error(`${name} is unset; run the suite through playwright.config.ts`);
  }
  return value;
}

/** The directory holding the seeded install. */
export const home = required('OMNISSIAH_E2E_HOME');

/** The port the fixture server listens on. */
export const port = required('OMNISSIAH_E2E_PORT');

/** The server's origin. */
export const origin = `http://127.0.0.1:${port}`;

/** The seeded config file. */
export const configPath = join(home, 'config.toml');

/** The repository root, where `uv` runs the CLI. */
const repoRoot = resolve(import.meta.dirname, '..', '..');

/** What served the run, as `tests/e2e_ui/serve.py` writes it to `evidence.json`. */
export interface Evidence {
  runtime: string;
  runtime_turns: number;
  turn_cost_micro_usd: number;
  open_hold_micro_usd: number;
  model_guard: boolean;
  tracker: string;
  directive_reads: string[];
}

/**
 * Reads the evidence file.
 *
 * @returns What served the run so far.
 * @throws Error when the file does not hold the evidence.
 */
export function evidence(): Evidence {
  const parsed: unknown = JSON.parse(readFileSync(join(home, 'evidence.json'), 'utf8'));
  if (!isEvidence(parsed)) {
    throw new Error('evidence.json does not hold the fixture evidence');
  }
  return parsed;
}

/**
 * Checks that a parsed value has the evidence file's shape.
 *
 * @param value - The parsed JSON.
 * @returns Whether it is evidence.
 */
function isEvidence(value: unknown): value is Evidence {
  return (
    typeof value === 'object' &&
    value !== null &&
    'runtime' in value &&
    typeof value.runtime === 'string' &&
    'runtime_turns' in value &&
    typeof value.runtime_turns === 'number' &&
    'turn_cost_micro_usd' in value &&
    typeof value.turn_cost_micro_usd === 'number' &&
    'open_hold_micro_usd' in value &&
    typeof value.open_hold_micro_usd === 'number' &&
    'model_guard' in value &&
    typeof value.model_guard === 'boolean' &&
    'tracker' in value &&
    typeof value.tracker === 'string' &&
    'directive_reads' in value &&
    Array.isArray(value.directive_reads) &&
    value.directive_reads.every((read) => typeof read === 'string')
  );
}

/**
 * Reads the seeded config file.
 *
 * @returns Its text.
 */
export function configText(): string {
  return readFileSync(configPath, 'utf8');
}

/**
 * Runs the `omnissiah` CLI against the seeded install, as an operator would.
 *
 * @param args - The command and its arguments, before `--config`.
 * @returns What it printed.
 */
export function cli(...args: string[]): string {
  const env = Object.fromEntries(
    Object.entries(process.env).filter(([name]) => !name.startsWith('OMNISSIAH_')),
  );
  return execFileSync('uv', ['run', '--no-sync', 'omnissiah', ...args, '--config', configPath], {
    cwd: repoRoot,
    env,
    encoding: 'utf8',
  });
}

/**
 * Finds a scope's row in `omnissiah scopes`.
 *
 * @param scopeId - The scope.
 * @returns The row's columns: scope, enabled, autonomy, source, paused and SME.
 * @throws Error when the scope is not listed.
 */
export function scopeRow(scopeId: string): string[] {
  for (const line of cli('scopes').split('\n')) {
    const columns = line.trim().split(/\s+/);
    if (columns[0] === scopeId) {
      return columns;
    }
  }
  throw new Error(`omnissiah scopes does not list ${scopeId}`);
}

/**
 * Exchanges the session URL the fixture wrote for its cookie, outside the browser so the
 * token never reaches a trace or a report.
 *
 * @returns The cookie's name and value.
 * @throws Error when the server sets no cookie.
 */
async function sessionCookie(): Promise<{ name: string; value: string }> {
  const url = readFileSync(join(home, 'session-url'), 'utf8').trim();
  const response = await fetch(url, { redirect: 'manual' });
  const pair = response.headers.getSetCookie()[0]?.split(';')[0];
  const separator = pair?.indexOf('=') ?? -1;
  if (pair === undefined || separator < 1) {
    throw new Error(`the session exchange set no cookie (HTTP ${response.status})`);
  }
  return { name: pair.slice(0, separator), value: pair.slice(separator + 1) };
}

/**
 * Saves a full-page screenshot of a screen and attaches it to the report.
 *
 * @param page - The page showing the screen.
 * @param testInfo - The running test.
 * @param name - The screen's name.
 */
export async function screenshot(page: Page, testInfo: TestInfo, name: string): Promise<void> {
  const path = testInfo.outputPath(`${name}.png`);
  await page.screenshot({ path, fullPage: true });
  await testInfo.attach(name, { path, contentType: 'image/png' });
}

/**
 * The suite's test: signed in, and failing if a page requests anything off 127.0.0.1.
 */
export const test = base.extend<{ offsite: string[] }>({
  context: async ({ context }, provide) => {
    await context.addCookies([{ ...(await sessionCookie()), url: `${origin}/` }]);
    await provide(context);
  },
  offsite: [
    async ({ context }, provide) => {
      const offsite: string[] = [];
      await context.route('**/*', async (route) => {
        const url = new URL(route.request().url());
        if (url.hostname === '127.0.0.1') {
          await route.continue();
          return;
        }
        offsite.push(url.href);
        await route.abort('blockedbyclient');
      });
      await provide(offsite);
      expect(offsite, 'requests off 127.0.0.1').toEqual([]);
    },
    { auto: true },
  ],
});

export { expect };
