import { describe, expect, it } from 'vitest';

import { parseInline, parseMarkdown, safeHref } from './mdparse';

describe('parseInline', () => {
  it('parses emphasis, code and links', () => {
    expect(parseInline('a **bold** and *em* with `code`')).toEqual([
      { kind: 'text', text: 'a ' },
      { kind: 'strong', children: [{ kind: 'text', text: 'bold' }] },
      { kind: 'text', text: ' and ' },
      { kind: 'em', children: [{ kind: 'text', text: 'em' }] },
      { kind: 'text', text: ' with ' },
      { kind: 'code', text: 'code' },
    ]);
    expect(parseInline('[docs](https://example.com/a)')).toEqual([
      { kind: 'link', href: 'https://example.com/a', children: [{ kind: 'text', text: 'docs' }] },
    ]);
  });

  it('never links an unsafe scheme', () => {
    expect(parseInline('[x](javascript:alert(1))')[0]).toMatchObject({ kind: 'em' });
  });

  it('autolinks bare URLs without trailing punctuation', () => {
    expect(parseInline('see https://example.com/x.')).toEqual([
      { kind: 'text', text: 'see ' },
      {
        kind: 'link',
        href: 'https://example.com/x',
        children: [{ kind: 'text', text: 'https://example.com/x' }],
      },
      { kind: 'text', text: '.' },
    ]);
  });

  it('leaves snake_case words alone', () => {
    expect(parseInline('call do_the_thing now')).toEqual([
      { kind: 'text', text: 'call do_the_thing now' },
    ]);
  });
});

describe('safeHref', () => {
  it('allows web, mail and relative targets only', () => {
    expect(safeHref(' https://a.test ')).toBe('https://a.test');
    expect(safeHref('mailto:a@b.test')).toBe('mailto:a@b.test');
    expect(safeHref('/agents')).toBe('/agents');
    expect(safeHref('javascript:alert(1)')).toBeNull();
    expect(safeHref('data:text/html,x')).toBeNull();
  });
});

describe('parseMarkdown', () => {
  it('parses fenced code and marks an unclosed fence while streaming', () => {
    expect(parseMarkdown('```ts\nconst a = 1;\n```')).toEqual([
      { kind: 'code', lang: 'ts', text: 'const a = 1;', closed: true },
    ]);
    expect(parseMarkdown('```\npartial')).toEqual([
      { kind: 'code', lang: null, text: 'partial', closed: false },
    ]);
  });

  it('parses headings, rules, quotes and paragraphs', () => {
    const blocks = parseMarkdown('# Title\n\n---\n\n> quoted\n\nplain\ntext');
    expect(blocks.map((block) => block.kind)).toEqual(['heading', 'rule', 'quote', 'paragraph']);
    expect(blocks[0]).toMatchObject({ kind: 'heading', level: 1 });
  });

  it('parses ordered and unordered lists', () => {
    const [bullets, numbers] = parseMarkdown('- one\n- two\n\n3. three\n4. four');
    expect(bullets).toMatchObject({ kind: 'list', ordered: false });
    expect(bullets?.kind === 'list' ? bullets.items.length : 0).toBe(2);
    expect(numbers).toMatchObject({ kind: 'list', ordered: true, start: 3 });
  });

  it('parses tables with alignment', () => {
    const [table] = parseMarkdown('| a | b |\n| :-- | --: |\n| 1 | 2 |');
    expect(table).toMatchObject({ kind: 'table', align: ['left', 'right'] });
    expect(table?.kind === 'table' ? table.rows.length : 0).toBe(1);
  });
});
