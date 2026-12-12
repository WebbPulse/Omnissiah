/**
 * The keyboard model's pure core: parsing key specs such as `mod+k` or `g c`,
 * matching key presses against them one step at a time, and the registry the
 * shortcut provider keeps. Nothing here touches the DOM, so it is tested
 * without one.
 */

/** One key press in a shortcut, after parsing. */
export interface KeyStep {
  /** The key, lower-cased for letters, such as `k`, `?`, `[` or `enter`. */
  key: string;
  /** Whether Cmd (macOS) or Ctrl (elsewhere) is held. */
  mod: boolean;
  /** Whether Alt or Option is held. */
  alt: boolean;
  /** Whether Shift must be held; when false Shift is not checked. */
  shift: boolean;
}

/** The parts of a keyboard event the matcher reads. */
export interface KeyPress {
  /** `KeyboardEvent.key`. */
  key: string;
  /** `KeyboardEvent.metaKey`. */
  metaKey: boolean;
  /** `KeyboardEvent.ctrlKey`. */
  ctrlKey: boolean;
  /** `KeyboardEvent.altKey`. */
  altKey: boolean;
  /** `KeyboardEvent.shiftKey`. */
  shiftKey: boolean;
}

/** Options a shortcut is registered with. */
export interface ShortcutOptions {
  /** What the shortcut does, for the shortcut reference. */
  label: string;
  /** The heading it is listed under in the reference, such as `Navigation` or `Chat`. */
  scope?: string;
  /** Whether it fires while typing in a field. Shortcuts with a modifier always do. */
  allowInInput?: boolean;
  /** Whether it is active; true by default. */
  enabled?: boolean;
}

/** A registered shortcut. */
export interface ShortcutBinding {
  /** Unique id within the registry. */
  id: string;
  /** The key spec as written, such as `g c`. */
  keys: string;
  /** The parsed steps. */
  steps: readonly KeyStep[];
  /** What it does. */
  label: string;
  /** Its heading in the reference. */
  scope: string;
  /** Whether it fires while typing in a field. */
  allowInInput: boolean;
  /** Runs the shortcut. */
  run: (event: KeyboardEvent) => void;
}

const KEY_ALIASES: Readonly<Record<string, string>> = {
  esc: 'escape',
  return: 'enter',
  space: ' ',
  up: 'arrowup',
  down: 'arrowdown',
  left: 'arrowleft',
  right: 'arrowright',
};

/**
 * Normalizes a key name: lower case, with common aliases resolved.
 *
 * @param key - The key name.
 * @returns The normalized name.
 */
export function normalizeKey(key: string): string {
  const lower = key.toLowerCase();
  return KEY_ALIASES[lower] ?? lower;
}

/**
 * Parses one step such as `mod+shift+k` or `?`.
 *
 * @param step - The step spec.
 * @returns The parsed step.
 * @throws Error when the spec names no key.
 */
function parseStep(step: string): KeyStep {
  const parts = step === '+' ? ['+'] : step.split('+');
  const key = parts.pop();
  if (key === undefined || key === '') {
    throw new Error(`The shortcut step "${step}" names no key.`);
  }
  const modifiers = new Set(parts.map((part) => part.toLowerCase()));
  return {
    key: normalizeKey(key),
    mod: modifiers.has('mod') || modifiers.has('cmd') || modifiers.has('ctrl'),
    alt: modifiers.has('alt'),
    shift: modifiers.has('shift'),
  };
}

/**
 * Parses a key spec: steps separated by spaces, each step modifiers and a key
 * joined by `+`, such as `mod+k`, `?` or `g c`.
 *
 * @param keys - The key spec.
 * @returns The steps, in order.
 * @throws Error when the spec is empty or a step names no key.
 */
export function parseKeys(keys: string): readonly KeyStep[] {
  const steps = keys.trim().split(/\s+/).filter(Boolean).map(parseStep);
  if (steps.length === 0) {
    throw new Error('A shortcut needs at least one key.');
  }
  return steps;
}

/**
 * Whether a key press matches one step.
 *
 * @param step - The step.
 * @param press - The key press.
 * @returns True when the key and modifiers match.
 */
export function stepMatches(step: KeyStep, press: KeyPress): boolean {
  if (normalizeKey(press.key) !== step.key) {
    return false;
  }
  if (step.mod !== (press.metaKey || press.ctrlKey)) {
    return false;
  }
  if (step.alt !== press.altKey) {
    return false;
  }
  return !step.shift || press.shiftKey;
}

/**
 * Whether a shortcut has a modifier on any step, which lets it fire while typing.
 *
 * @param steps - The shortcut's steps.
 * @returns True when a step holds Cmd, Ctrl or Alt.
 */
export function hasModifier(steps: readonly KeyStep[]): boolean {
  return steps.some((step) => step.mod || step.alt);
}

/** What one key press did to a sequence matcher. */
export type MatchResult<T> =
  | { kind: 'match'; binding: T }
  | { kind: 'pending' }
  | { kind: 'none' };

/** Matches key presses against shortcuts, holding a partial sequence between presses. */
export interface KeyMatcher {
  /**
   * Feeds one key press.
   *
   * @param press - The key press.
   * @param bindings - The shortcuts that may fire.
   * @returns The shortcut that fired, that a sequence is under way, or nothing.
   */
  feed: <T extends { steps: readonly KeyStep[] }>(
    press: KeyPress,
    bindings: readonly T[],
  ) => MatchResult<T>;
  /** Drops any partial sequence. */
  reset: () => void;
}

/**
 * Builds a sequence matcher. A sequence must be finished within the timeout
 * of its previous step.
 *
 * @param timeoutMs - The longest gap between two steps of one sequence.
 * @param now - The clock.
 * @returns The matcher.
 */
export function createKeyMatcher(
  timeoutMs = 1200,
  now: () => number = () => Date.now(),
): KeyMatcher {
  let pending: KeyPress[] = [];
  let lastAt = 0;
  const attempt = <T extends { steps: readonly KeyStep[] }>(
    sequence: readonly KeyPress[],
    bindings: readonly T[],
  ): MatchResult<T> => {
    const prefixMatches = (binding: T): boolean =>
      sequence.every((press, index) => {
        const step = binding.steps[index];
        return step !== undefined && stepMatches(step, press);
      });
    const exact = bindings.find(
      (binding) => binding.steps.length === sequence.length && prefixMatches(binding),
    );
    if (exact !== undefined) {
      return { kind: 'match', binding: exact };
    }
    const longer = bindings.some(
      (binding) => binding.steps.length > sequence.length && prefixMatches(binding),
    );
    return longer ? { kind: 'pending' } : { kind: 'none' };
  };
  return {
    feed<T extends { steps: readonly KeyStep[] }>(
      press: KeyPress,
      bindings: readonly T[],
    ): MatchResult<T> {
      const at = now();
      if (pending.length > 0 && at - lastAt > timeoutMs) {
        pending = [];
      }
      lastAt = at;
      let result = attempt([...pending, press], bindings);
      if (result.kind === 'none' && pending.length > 0) {
        result = attempt([press], bindings);
        pending = [];
      }
      if (result.kind === 'pending') {
        pending = pending.length === 0 ? [press] : [...pending, press];
      } else {
        pending = [];
      }
      return result;
    },
    reset() {
      pending = [];
    },
  };
}

/**
 * Whether a key press is a bare modifier, which never advances a sequence.
 *
 * @param key - `KeyboardEvent.key`.
 * @returns True for Shift, Control, Alt and Meta.
 */
export function isModifierKey(key: string): boolean {
  return key === 'Shift' || key === 'Control' || key === 'Alt' || key === 'Meta';
}

/**
 * Formats a key spec for display, one label per step, such as `["⌘K"]` or
 * `["G", "C"]`.
 *
 * @param keys - The key spec.
 * @param mac - Whether to use macOS symbols.
 * @returns The labels.
 */
export function formatKeys(keys: string, mac: boolean): readonly string[] {
  return parseKeys(keys).map((step) => {
    const parts: string[] = [];
    if (step.mod) {
      parts.push(mac ? '⌘' : 'Ctrl+');
    }
    if (step.alt) {
      parts.push(mac ? '⌥' : 'Alt+');
    }
    if (step.shift) {
      parts.push(mac ? '⇧' : 'Shift+');
    }
    const named: Readonly<Record<string, string>> = {
      enter: 'Enter',
      escape: 'Esc',
      ' ': 'Space',
      arrowup: '↑',
      arrowdown: '↓',
      arrowleft: '←',
      arrowright: '→',
    };
    parts.push(named[step.key] ?? step.key.toUpperCase());
    return parts.join('');
  });
}

/**
 * Whether the platform is macOS, for key labels.
 *
 * @returns True on macOS.
 */
export function isMacPlatform(): boolean {
  return typeof navigator !== 'undefined' && /Mac|iPhone|iPad/.test(navigator.userAgent);
}

/** The live set of shortcuts, which the provider and the reference read. */
export interface ShortcutRegistry {
  /**
   * Adds a shortcut.
   *
   * @param binding - The shortcut.
   * @returns A function that removes it.
   */
  add: (binding: ShortcutBinding) => () => void;
  /** The shortcuts, newest last. */
  list: () => readonly ShortcutBinding[];
  /** Subscribes to changes; returns the unsubscribe function. */
  subscribe: (listener: () => void) => () => void;
}

/**
 * Builds an empty registry.
 *
 * @returns The registry.
 */
export function createShortcutRegistry(): ShortcutRegistry {
  const bindings = new Map<string, ShortcutBinding>();
  const listeners = new Set<() => void>();
  let snapshot: readonly ShortcutBinding[] = [];
  const changed = (): void => {
    snapshot = [...bindings.values()];
    for (const listener of [...listeners]) {
      listener();
    }
  };
  return {
    add(binding) {
      bindings.set(binding.id, binding);
      changed();
      return () => {
        if (bindings.get(binding.id) === binding) {
          bindings.delete(binding.id);
          changed();
        }
      };
    },
    list: () => snapshot,
    subscribe(listener) {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
  };
}

/**
 * Whether a key press should be read as typing rather than a shortcut: the
 * target is a text field, a select, or editable content.
 *
 * @param target - The event target.
 * @returns True inside a field.
 */
export function isTypingTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) {
    return false;
  }
  if (target.isContentEditable) {
    return true;
  }
  const tag = target.tagName;
  if (tag === 'TEXTAREA' || tag === 'SELECT') {
    return true;
  }
  if (tag === 'INPUT') {
    const type = target.getAttribute('type') ?? 'text';
    return !['checkbox', 'radio', 'button', 'submit', 'reset', 'range', 'color'].includes(type);
  }
  return false;
}
