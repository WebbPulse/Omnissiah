import { describe, expect, it } from 'vitest';

import {
  createKeyMatcher,
  createShortcutRegistry,
  formatKeys,
  parseKeys,
  stepMatches,
  type KeyPress,
  type ShortcutBinding,
} from './registry';

function press(key: string, extra: Partial<KeyPress> = {}): KeyPress {
  return { key, metaKey: false, ctrlKey: false, altKey: false, shiftKey: false, ...extra };
}

function binding(id: string, keys: string): ShortcutBinding {
  return {
    id,
    keys,
    steps: parseKeys(keys),
    label: id,
    scope: 'Test',
    allowInInput: false,
    run: () => undefined,
  };
}

describe('parseKeys', () => {
  it('reads modifiers and sequences', () => {
    expect(parseKeys('mod+k')).toEqual([{ key: 'k', mod: true, alt: false, shift: false }]);
    expect(parseKeys('ctrl+K')).toEqual([{ key: 'k', mod: true, alt: false, shift: false }]);
    expect(parseKeys('g c')).toHaveLength(2);
  });

  it('rejects an empty spec', () => {
    expect(() => parseKeys('  ')).toThrow();
  });
});

describe('stepMatches', () => {
  it('takes either Cmd or Ctrl for mod', () => {
    const [step] = parseKeys('mod+k');
    if (step === undefined) {
      throw new Error('no step');
    }
    expect(stepMatches(step, press('k', { metaKey: true }))).toBe(true);
    expect(stepMatches(step, press('k', { ctrlKey: true }))).toBe(true);
    expect(stepMatches(step, press('k'))).toBe(false);
  });

  it('ignores Shift unless the step asks for it', () => {
    const [step] = parseKeys('?');
    if (step === undefined) {
      throw new Error('no step');
    }
    expect(stepMatches(step, press('?', { shiftKey: true }))).toBe(true);
  });
});

describe('createKeyMatcher', () => {
  it('matches a two-key sequence', () => {
    const matcher = createKeyMatcher(1000, () => 0);
    const bindings = [binding('go-chat', 'g c'), binding('new', 'c')];
    expect(matcher.feed(press('g'), bindings).kind).toBe('pending');
    const result = matcher.feed(press('c'), bindings);
    expect(result.kind === 'match' ? result.binding.id : null).toBe('go-chat');
  });

  it('drops a sequence after the timeout', () => {
    let time = 0;
    const matcher = createKeyMatcher(1000, () => time);
    const bindings = [binding('go-chat', 'g c'), binding('new', 'c')];
    matcher.feed(press('g'), bindings);
    time = 5000;
    const result = matcher.feed(press('c'), bindings);
    expect(result.kind === 'match' ? result.binding.id : null).toBe('new');
  });

  it('restarts from a key that breaks a sequence', () => {
    const matcher = createKeyMatcher(1000, () => 0);
    const bindings = [binding('go-chat', 'g c'), binding('new', 'c')];
    matcher.feed(press('g'), bindings);
    expect(matcher.feed(press('x'), bindings).kind).toBe('none');
    const result = matcher.feed(press('c'), bindings);
    expect(result.kind === 'match' ? result.binding.id : null).toBe('new');
  });
});

describe('formatKeys', () => {
  it('uses symbols on macOS and words elsewhere', () => {
    expect(formatKeys('mod+k', true)).toEqual(['⌘K']);
    expect(formatKeys('mod+k', false)).toEqual(['Ctrl+K']);
    expect(formatKeys('g escape', false)).toEqual(['G', 'Esc']);
  });
});

describe('createShortcutRegistry', () => {
  it('only removes the binding it added', () => {
    const registry = createShortcutRegistry();
    const first = binding('a', 'x');
    const second = binding('a', 'y');
    const removeFirst = registry.add(first);
    registry.add(second);
    removeFirst();
    expect(registry.list()).toEqual([second]);
  });
});
