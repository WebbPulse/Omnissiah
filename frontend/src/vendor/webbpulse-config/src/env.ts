/**
 * Typed, validating accessors over a Vite `import.meta.env` bag. The bag is an
 * argument rather than read directly, so this stays testable outside Vite.
 */

/** The subset of `import.meta.env` this package relies on. */
export interface ViteEnv {
  MODE?: string | undefined;
  DEV?: boolean | undefined;
  PROD?: boolean | undefined;
  BASE_URL?: string | undefined;
  [key: string]: unknown;
}

/** Raised when required configuration is missing or malformed. */
export class ConfigError extends Error {
  /** Every problem found, not just the first. */
  readonly issues: string[];

  constructor(issues: string[]) {
    super(
      `Invalid application configuration:\n${issues.map((issue) => `  - ${issue}`).join('\n')}`
    );
    this.name = 'ConfigError';
    this.issues = issues;
    Object.setPrototypeOf(this, ConfigError.prototype);
  }
}

/** Collects issues so startup reports every problem in one pass. */
export class ConfigReader {
  private readonly env: ViteEnv;
  private readonly issues: string[] = [];

  constructor(env: ViteEnv) {
    this.env = env;
  }

  /**
   * Reads one key as a trimmed string, or `undefined` when absent or blank.
   * Non-primitives record an issue rather than stringifying to "[object Object]".
   *
   * @param key - The environment key.
   * @returns The trimmed value, or undefined.
   */
  private raw(key: string): string | undefined {
    const value = this.env[key];
    if (value === undefined || value === null) {
      return undefined;
    }
    if (
      typeof value !== 'string' &&
      typeof value !== 'number' &&
      typeof value !== 'boolean'
    ) {
      this.issues.push(
        `${key} must be a string, number or boolean, got ${typeof value}`
      );
      return undefined;
    }
    const asString = String(value).trim();
    return asString === '' ? undefined : asString;
  }

  /**
   * Reads a required string. Records an issue when absent.
   *
   * @param key - The environment key.
   * @returns The value, or an empty string after recording an issue.
   */
  string(key: string): string {
    const value = this.raw(key);
    if (value === undefined) {
      this.issues.push(`${key} is required but was not set`);
      return '';
    }
    return value;
  }

  /**
   * Reads an optional string, falling back to `fallback`.
   *
   * @param key - The environment key.
   * @param fallback - The value to use when the key is absent.
   * @returns The value.
   */
  optionalString(key: string, fallback: string): string {
    return this.raw(key) ?? fallback;
  }

  /**
   * Reads a URL, accepting an absolute URL or a root relative path such as
   * `/api`, which is the form both applications use behind one distribution.
   *
   * @param key - The environment key.
   * @param options - Whether the key is required, and its fallback.
   * @returns The URL, or an empty string when absent.
   */
  url(
    key: string,
    options: { required?: boolean; fallback?: string } = {}
  ): string {
    const value = this.raw(key) ?? options.fallback;
    if (value === undefined) {
      if (options.required !== false) {
        this.issues.push(`${key} is required but was not set`);
      }
      return '';
    }
    if (value.startsWith('/')) {
      return trimTrailingSlashes(value) === ''
        ? '/'
        : trimTrailingSlashes(value);
    }
    let parsed: URL;
    try {
      parsed = new URL(value);
    } catch {
      this.issues.push(
        `${key} must be an absolute URL or a root relative path, got "${value}"`
      );
      return '';
    }
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
      this.issues.push(
        `${key} must use http or https, got "${parsed.protocol}"`
      );
      return '';
    }
    return trimTrailingSlashes(value);
  }

  /**
   * Reads a boolean. Accepts true/false, 1/0, yes/no, on/off.
   *
   * @param key - The environment key.
   * @param fallback - The value to use when the key is absent.
   * @returns The boolean.
   */
  boolean(key: string, fallback: boolean): boolean {
    const value = this.raw(key);
    if (value === undefined) {
      return fallback;
    }
    const lowered = value.toLowerCase();
    if (['true', '1', 'yes', 'on'].includes(lowered)) {
      return true;
    }
    if (['false', '0', 'no', 'off'].includes(lowered)) {
      return false;
    }
    this.issues.push(`${key} must be a boolean, got "${value}"`);
    return fallback;
  }

  /**
   * Reads a value constrained to a fixed set.
   *
   * @param key - The environment key.
   * @param allowed - The allowed values.
   * @param fallback - The value to use when the key is absent.
   * @returns The value, or the first allowed value after recording an issue.
   */
  oneOf<const T extends readonly string[]>(
    key: string,
    allowed: T,
    fallback?: T[number]
  ): T[number] {
    const value = this.raw(key) ?? fallback;
    if (value === undefined) {
      this.issues.push(`${key} is required but was not set`);
      return allowed[0]!;
    }
    if (!allowed.includes(value)) {
      this.issues.push(
        `${key} must be one of ${allowed.join(', ')}, got "${value}"`
      );
      return allowed[0]!;
    }
    return value;
  }

  /**
   * Records a problem a caller detected itself.
   *
   * @param issue - The problem to record.
   */
  addIssue(issue: string): void {
    this.issues.push(issue);
  }

  /**
   * Throws when anything failed. Call once, after reading every key.
   *
   * @throws ConfigError listing every recorded issue.
   */
  assertValid(): void {
    if (this.issues.length > 0) {
      throw new ConfigError([...this.issues]);
    }
  }
}

/**
 * Removes every trailing slash. It walks back from the end instead of using a
 * regular expression, so it runs in linear time on any input.
 *
 * @param value - The string to trim.
 * @returns The string without trailing slashes, empty when it was all slashes.
 */
export function trimTrailingSlashes(value: string): string {
  let end = value.length;
  while (end > 0 && value[end - 1] === '/') {
    end -= 1;
  }
  return value.slice(0, end);
}
