import { readdirSync, readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

import { describe, expect, it } from 'vitest';

import { badgeVariants, buttonVariants, spinnerVariants } from './index';

/** The fields of the package manifest this contract reads. */
interface Manifest {
  readonly dependencies?: Readonly<Record<string, string>>;
  readonly peerDependencies?: Readonly<Record<string, string>>;
}

/**
 * Reads a file next to this test, or in the package root.
 *
 * @param relative - The path relative to this test's directory.
 * @returns The file's text.
 */
function readLocal(relative: string): string {
  return readFileSync(
    fileURLToPath(new URL(relative, import.meta.url)),
    'utf8'
  );
}

/**
 * Narrows the parsed manifest to the fields the contract reads.
 *
 * @param value - The parsed JSON.
 * @returns The manifest.
 * @throws Error when the JSON is not an object.
 */
function asManifest(value: unknown): Manifest {
  if (typeof value !== 'object' || value === null) {
    throw new Error('package.json is not an object');
  }
  return value;
}

/** Runtime dependencies a vendored copy may carry. */
const ALLOWED_RUNTIME =
  /^(react|react-dom|@radix-ui\/.+|class-variance-authority)$/;

/**
 * Collects the custom properties a stylesheet uses or declares.
 *
 * @param css - The stylesheet text.
 * @param pattern - The pattern whose first group is the property name.
 * @returns The distinct property names.
 */
function properties(css: string, pattern: RegExp): Set<string> {
  return new Set(Array.from(css.matchAll(pattern), (match) => match[1] ?? ''));
}

/**
 * Splits a tokens stylesheet into the property names each theme block declares.
 *
 * @param css - The tokens stylesheet text.
 * @returns One set of declared names per block.
 */
function themeBlocks(css: string): Set<string>[] {
  return Array.from(css.matchAll(/\{([^}]*)\}/g), (match) =>
    properties(match[1] ?? '', /(--wp-[\w-]+)\s*:/g)
  );
}

describe('vendoring contract', () => {
  const manifest = asManifest(JSON.parse(readLocal('../package.json')));

  it('limits runtime dependencies to React, Radix and class-variance-authority', () => {
    const runtime = [
      ...Object.keys(manifest.dependencies ?? {}),
      ...Object.keys(manifest.peerDependencies ?? {}),
    ];
    expect(runtime.filter((name) => !ALLOWED_RUNTIME.test(name))).toEqual([]);
  });

  it('pins every runtime dependency exactly', () => {
    const ranges = Object.values(manifest.dependencies ?? {});
    expect(ranges.filter((range) => !/^\d+\.\d+\.\d+$/.test(range))).toEqual(
      []
    );
  });

  it('imports nothing from the source but React, Radix, class-variance-authority and itself', () => {
    const directory = fileURLToPath(new URL('.', import.meta.url));
    const sources = readdirSync(directory).filter(
      (name) => /\.tsx?$/.test(name) && !/\.test\.tsx?$/.test(name)
    );
    const specifiers = sources.flatMap((name) =>
      Array.from(
        readLocal(name).matchAll(/from '([^']+)'/g),
        (match) => match[1] ?? ''
      )
    );
    const foreign = specifiers.filter(
      (specifier) =>
        !specifier.startsWith('./') &&
        !/^(react|@radix-ui\/.+|class-variance-authority)$/.test(specifier)
    );
    expect(foreign).toEqual([]);
  });
});

describe('theme', () => {
  const tokens = readLocal('tokens.css');
  const styles = readLocal('styles.css');

  it('declares every variable the stylesheet uses', () => {
    const declared = properties(tokens, /(--wp-[\w-]+)\s*:/g);
    const used = properties(styles, /var\((--wp-[\w-]+)\)/g);
    expect([...used].filter((name) => !declared.has(name))).toEqual([]);
  });

  it('styles from the variables alone, with no literal colours', () => {
    expect(styles.match(/#[0-9a-f]{3,8}\b|hsl\(|rgb\(/gi)).toBeNull();
  });

  it('overrides only tokens the light theme declares', () => {
    const [light, dark] = themeBlocks(tokens);
    expect(light).toBeDefined();
    expect(dark).toBeDefined();
    expect([...(dark ?? [])].filter((name) => !light?.has(name))).toEqual([]);
  });

  it('styles every class the components emit', () => {
    const emitted = [
      ...(
        [
          'primary',
          'secondary',
          'outline',
          'ghost',
          'destructive',
          'link',
        ] as const
      ).map((variant) => buttonVariants({ variant })),
      ...(['sm', 'md', 'lg', 'icon'] as const).map((size) =>
        buttonVariants({ size })
      ),
      ...(['sm', 'md', 'lg'] as const).map((size) => spinnerVariants({ size })),
      ...(
        [
          'neutral',
          'primary',
          'success',
          'warning',
          'destructive',
          'info',
          'outline',
        ] as const
      ).map((variant) => badgeVariants({ variant })),
      'wp-spinner-status wp-spinner-label wp-sr-only',
    ].flatMap((classes) => classes.split(' '));
    const styled = properties(styles, /\.(wp-[\w-]+)/g);
    expect([...new Set(emitted)].filter((name) => !styled.has(name))).toEqual(
      []
    );
  });
});
