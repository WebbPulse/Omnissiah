import { readdirSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';

import { describe, expect, it } from 'vitest';

import manifest from '../package.json';

const HOSTED_ONLY_PACKAGES = [
  '@webbpulse/auth',
  '@webbpulse/tenancy',
  '@webbpulse/billing',
  '@webbpulse/discovery',
  '@webbpulse/error-reporting',
];

const VENDORED_PACKAGES = ['@webbpulse/ui'];

const SOURCE_ROOT = fileURLToPath(new URL('.', import.meta.url));

/**
 * Lists every TypeScript source file under a directory, tests included.
 *
 * @param directory - The directory to walk.
 * @returns The absolute paths of its `.ts` and `.tsx` files.
 */
function sourceFiles(directory: string): string[] {
  return readdirSync(directory, { withFileTypes: true }).flatMap((entry) => {
    const path = join(directory, entry.name);
    if (entry.isDirectory()) {
      return sourceFiles(path);
    }
    return /\.tsx?$/.test(entry.name) ? [path] : [];
  });
}

/**
 * Collects the module specifiers a source file imports or re-exports from.
 *
 * @param path - The source file.
 * @returns Its specifiers, in order.
 */
function specifiers(path: string): string[] {
  const text = readFileSync(path, 'utf8');
  return Array.from(text.matchAll(/(?:from|import)\s*\(?\s*'([^']+)'/g), (match) => match[1] ?? '');
}

describe('package manifest', () => {
  it('bundles no hosted-only WebbPulse package', () => {
    const shipped = Object.keys(manifest.dependencies);

    for (const name of HOSTED_ONLY_PACKAGES) {
      expect(shipped).not.toContain(name);
    }
  });

  it('installs no vendored WebbPulse package from the registry', () => {
    const installed = [
      ...Object.keys(manifest.dependencies),
      ...Object.keys(manifest.devDependencies),
    ];

    expect(installed.filter((name) => VENDORED_PACKAGES.includes(name))).toEqual([]);
  });

  it('imports vendored WebbPulse packages only through the vendored copy', () => {
    const offending = sourceFiles(SOURCE_ROOT).flatMap((path) =>
      specifiers(path)
        .filter((specifier) =>
          VENDORED_PACKAGES.some((name) => specifier === name || specifier.startsWith(`${name}/`)),
        )
        .map((specifier) => `${path}: ${specifier}`),
    );

    expect(offending).toEqual([]);
  });
});
