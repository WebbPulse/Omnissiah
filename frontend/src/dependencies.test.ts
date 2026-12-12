import { readdirSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';

import { describe, expect, it } from 'vitest';

import manifest from '../package.json';

const SHARED_SCOPE = '@webbpulse/';

const FRONTEND_ROOT = fileURLToPath(new URL('..', import.meta.url));

const SOURCE_ROOT = join(FRONTEND_ROOT, 'src');

const CONFIG_FILES = [
  'eslint.config.js',
  'vite.config.ts',
  'playwright.config.ts',
  'tsconfig.json',
  'tsconfig.app.json',
  'tsconfig.node.json',
  'tsconfig.e2e.json',
];

const CONFIG_FILE_PATTERN = /^(?:[\w-]+\.config\.[cm]?[jt]s|tsconfig(?:\.[\w-]+)?\.json)$/;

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
 * Collects the module specifiers a file imports, re-exports or extends from.
 *
 * @param path - The source or config file.
 * @returns Its specifiers, in order.
 */
function specifiers(path: string): string[] {
  const text = readFileSync(path, 'utf8');
  const pattern = /(?:from|import)\s*\(?\s*'([^']+)'|"extends"\s*:\s*"([^"]+)"/g;
  return Array.from(text.matchAll(pattern), (match) => match[1] ?? match[2] ?? '');
}

/**
 * Lists the specifiers in some files that name a shared WebbPulse package.
 *
 * @param paths - The files to scan.
 * @returns Each offending specifier, prefixed with its file.
 */
function sharedImports(paths: string[]): string[] {
  return paths.flatMap((path) =>
    specifiers(path)
      .filter((specifier) => specifier.startsWith(SHARED_SCOPE))
      .map((specifier) => `${path}: ${specifier}`),
  );
}

describe('package manifest', () => {
  it('installs no WebbPulse package from the registry', () => {
    const installed = [
      ...Object.keys(manifest.dependencies),
      ...Object.keys(manifest.devDependencies),
    ];

    expect(installed.filter((name) => name.startsWith(SHARED_SCOPE))).toEqual([]);
  });

  it('locks no WebbPulse package, so an install needs no private registry', () => {
    const lockfile = readFileSync(join(FRONTEND_ROOT, 'pnpm-lock.yaml'), 'utf8');

    expect(lockfile).not.toContain(SHARED_SCOPE);
  });
});

describe('import guard', () => {
  it('imports WebbPulse packages only through the vendored copies', () => {
    expect(sharedImports(sourceFiles(SOURCE_ROOT))).toEqual([]);
  });

  it('scans every config file at the frontend root', () => {
    const present = readdirSync(FRONTEND_ROOT).filter((name) => CONFIG_FILE_PATTERN.test(name));

    expect(present.filter((name) => !CONFIG_FILES.includes(name))).toEqual([]);
  });

  it('extends and imports no WebbPulse package from the frontend config', () => {
    expect(sharedImports(CONFIG_FILES.map((name) => join(FRONTEND_ROOT, name)))).toEqual([]);
  });
});
