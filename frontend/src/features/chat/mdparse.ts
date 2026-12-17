/**
 * A small, safe Markdown parser for assistant replies. It builds a tree that
 * the screen renders as React elements, so no reply is ever injected as HTML,
 * and it tolerates half-written input while a reply streams in.
 */

/** A run of inline content. */
export type Inline =
  | { kind: 'text'; text: string }
  | { kind: 'code'; text: string }
  | { kind: 'strong'; children: readonly Inline[] }
  | { kind: 'em'; children: readonly Inline[] }
  | { kind: 'del'; children: readonly Inline[] }
  | { kind: 'link'; href: string; children: readonly Inline[] }
  | { kind: 'break' };

/** A list item, which holds blocks of its own. */
export interface ListItem {
  children: readonly MdBlock[];
}

/** A block of Markdown. */
export type MdBlock =
  | { kind: 'paragraph'; children: readonly Inline[] }
  | { kind: 'heading'; level: number; children: readonly Inline[] }
  | { kind: 'code'; lang: string | null; text: string; closed: boolean }
  | { kind: 'quote'; children: readonly MdBlock[] }
  | { kind: 'list'; ordered: boolean; start: number; items: readonly ListItem[] }
  | {
      kind: 'table';
      align: readonly ('left' | 'center' | 'right' | null)[];
      header: readonly (readonly Inline[])[];
      rows: readonly (readonly (readonly Inline[])[])[];
    }
  | { kind: 'rule' };

const FENCE = /^ {0,3}(`{3,}|~{3,})\s*([^\s`]*)?.*$/;
const HEADING = /^ {0,3}(#{1,6})(?:\s+(.*?))?\s*#*\s*$/;
const RULE = /^ {0,3}([-*_])(?:\s*\1){2,}\s*$/;
const QUOTE = /^ {0,3}>\s?(.*)$/;
const LIST_ITEM = /^( {0,3})([-*+]|\d{1,9}[.)])\s+(.*)$/;
const TABLE_DIVIDER = /^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$/;
const SAFE_HREF = /^(https?:\/\/|mailto:|\/|#)/i;
const ESCAPABLE = /^[\\`*_~[\]()#>!|-]$/;
const AUTOLINK = /^https?:\/\/[^\s<>()]+[^\s<>().,;:!?'"]/;

/**
 * Whether a line is blank.
 *
 * @param line - The line.
 * @returns True when it holds only whitespace.
 */
function isBlank(line: string): boolean {
  return line.trim() === '';
}

/**
 * Whether a line starts a block other than a paragraph.
 *
 * @param line - The line.
 * @returns True when it opens a fence, heading, rule, quote or list.
 */
function startsBlock(line: string): boolean {
  return (
    FENCE.test(line) ||
    HEADING.test(line) ||
    RULE.test(line) ||
    QUOTE.test(line) ||
    LIST_ITEM.test(line)
  );
}

/**
 * Splits a table row into its cells.
 *
 * @param line - The row.
 * @returns The cells' raw text.
 */
function cells(line: string): string[] {
  let body = line.trim();
  if (body.startsWith('|')) {
    body = body.slice(1);
  }
  if (body.endsWith('|') && !body.endsWith('\\|')) {
    body = body.slice(0, -1);
  }
  const out: string[] = [];
  let current = '';
  for (let index = 0; index < body.length; index += 1) {
    const char = body.charAt(index);
    if (char === '\\' && body.charAt(index + 1) === '|') {
      current += '|';
      index += 1;
    } else if (char === '|') {
      out.push(current.trim());
      current = '';
    } else {
      current += char;
    }
  }
  out.push(current.trim());
  return out;
}

/**
 * Makes a link target safe to render, or null when it is not.
 *
 * @param href - The target as written.
 * @returns The target, or null for schemes such as `javascript:`.
 */
export function safeHref(href: string): string | null {
  const trimmed = href.trim();
  return SAFE_HREF.test(trimmed) ? trimmed : null;
}

/**
 * Finds the closing delimiter of an emphasis run.
 *
 * @param source - The text.
 * @param from - Where to start looking.
 * @param marker - The delimiter.
 * @returns Its index, or -1.
 */
function findClose(source: string, from: number, marker: string): number {
  let index = source.indexOf(marker, from);
  while (index !== -1) {
    if (index > from && source.charAt(index - 1) !== ' ' && source.charAt(index - 1) !== '\\') {
      return index;
    }
    index = source.indexOf(marker, index + 1);
  }
  return -1;
}

/**
 * Parses inline Markdown.
 *
 * @param source - The text of one block.
 * @returns The inline runs.
 */
export function parseInline(source: string): readonly Inline[] {
  const out: Inline[] = [];
  let buffer = '';
  const flush = (): void => {
    if (buffer !== '') {
      out.push({ kind: 'text', text: buffer });
      buffer = '';
    }
  };
  let index = 0;
  while (index < source.length) {
    const char = source.charAt(index);
    const rest = source.slice(index);
    if (char === '\\' && ESCAPABLE.test(source.charAt(index + 1))) {
      buffer += source.charAt(index + 1);
      index += 2;
      continue;
    }
    if (char === '\n') {
      flush();
      out.push({ kind: 'break' });
      index += 1;
      continue;
    }
    if (char === '`') {
      const run = /^`+/.exec(rest)?.[0] ?? '`';
      const end = source.indexOf(run, index + run.length);
      if (end !== -1) {
        flush();
        const inner = source.slice(index + run.length, end);
        const padded = inner.length > 2 && inner.startsWith(' ') && inner.endsWith(' ');
        const trimmed = padded ? inner.slice(1, -1) : inner;
        out.push({ kind: 'code', text: trimmed });
        index = end + run.length;
        continue;
      }
      buffer += run;
      index += run.length;
      continue;
    }
    const strongMarker = rest.startsWith('**') ? '**' : rest.startsWith('__') ? '__' : null;
    if (strongMarker !== null && source.charAt(index + 2) !== ' ') {
      const end = findClose(source, index + 2, strongMarker);
      if (end !== -1) {
        flush();
        out.push({ kind: 'strong', children: parseInline(source.slice(index + 2, end)) });
        index = end + 2;
        continue;
      }
    }
    if (rest.startsWith('~~') && source.charAt(index + 2) !== ' ') {
      const end = findClose(source, index + 2, '~~');
      if (end !== -1) {
        flush();
        out.push({ kind: 'del', children: parseInline(source.slice(index + 2, end)) });
        index = end + 2;
        continue;
      }
    }
    if ((char === '*' || char === '_') && source.charAt(index + 1) !== ' ') {
      const wordBefore = index > 0 && /\w/.test(source.charAt(index - 1));
      if (!(char === '_' && wordBefore)) {
        const end = findClose(source, index + 1, char);
        const after = source.charAt(end + 1);
        if (end !== -1 && !(char === '_' && /\w/.test(after))) {
          flush();
          out.push({ kind: 'em', children: parseInline(source.slice(index + 1, end)) });
          index = end + 1;
          continue;
        }
      }
    }
    if (char === '[') {
      const link = /^\[([^\]]*)\]\(([^)\s]*)(?:\s+"[^"]*")?\)/.exec(rest);
      if (link !== null) {
        const label = link[1] ?? '';
        const href = safeHref(link[2] ?? '');
        flush();
        const children = parseInline(label);
        out.push(href === null ? { kind: 'em', children } : { kind: 'link', href, children });
        index += link[0].length;
        continue;
      }
    }
    if (char === 'h' && (index === 0 || /[\s(]/.test(source.charAt(index - 1)))) {
      const url = AUTOLINK.exec(rest);
      if (url !== null) {
        flush();
        out.push({ kind: 'link', href: url[0], children: [{ kind: 'text', text: url[0] }] });
        index += url[0].length;
        continue;
      }
    }
    buffer += char;
    index += 1;
  }
  flush();
  return out;
}

/**
 * Parses a list starting at a line.
 *
 * @param lines - Every line.
 * @param start - The first item's line.
 * @returns The list and the line after it.
 */
function parseList(lines: readonly string[], start: number): { block: MdBlock; next: number } {
  const first = LIST_ITEM.exec(lines[start] ?? '');
  const marker = first?.[2] ?? '-';
  const ordered = /\d/.test(marker);
  const indent = (first?.[1] ?? '').length;
  const items: string[][] = [];
  let index = start;
  let sawBlank = false;
  while (index < lines.length) {
    const line = lines[index] ?? '';
    const item = LIST_ITEM.exec(line);
    if (item !== null && (item[1] ?? '').length <= indent && /\d/.test(item[2] ?? '') === ordered) {
      items.push([item[3] ?? '']);
      sawBlank = false;
      index += 1;
      continue;
    }
    if (isBlank(line)) {
      sawBlank = true;
      index += 1;
      continue;
    }
    const current = items[items.length - 1];
    const continued = /^\s{2,}/.test(line);
    if (current !== undefined && (continued || (!sawBlank && !startsBlock(line)))) {
      if (sawBlank) {
        current.push('');
      }
      current.push(line.replace(/^\s{1,4}/, ''));
      sawBlank = false;
      index += 1;
      continue;
    }
    break;
  }
  let next = index;
  while (next > start && isBlank(lines[next - 1] ?? '')) {
    next -= 1;
  }
  return {
    block: {
      kind: 'list',
      ordered,
      start: ordered ? Number.parseInt(marker, 10) : 1,
      items: items.map((body) => ({ children: parseBlocks(body) })),
    },
    next,
  };
}

/**
 * Parses lines into blocks.
 *
 * @param lines - The lines.
 * @returns The blocks.
 */
function parseBlocks(lines: readonly string[]): readonly MdBlock[] {
  const blocks: MdBlock[] = [];
  let index = 0;
  while (index < lines.length) {
    const line = lines[index] ?? '';
    if (isBlank(line)) {
      index += 1;
      continue;
    }
    const fence = FENCE.exec(line);
    if (fence !== null) {
      const marker = fence[1] ?? '```';
      const body: string[] = [];
      index += 1;
      let closed = false;
      while (index < lines.length) {
        const current = lines[index] ?? '';
        const trimmed = current.trim();
        if (trimmed.startsWith(marker) && trimmed.replace(/[`~]/g, '') === '') {
          closed = true;
          index += 1;
          break;
        }
        body.push(current);
        index += 1;
      }
      const lang = fence[2] ?? '';
      blocks.push({ kind: 'code', lang: lang === '' ? null : lang, text: body.join('\n'), closed });
      continue;
    }
    const heading = HEADING.exec(line);
    if (heading !== null) {
      blocks.push({
        kind: 'heading',
        level: (heading[1] ?? '#').length,
        children: parseInline(heading[2] ?? ''),
      });
      index += 1;
      continue;
    }
    if (RULE.test(line)) {
      blocks.push({ kind: 'rule' });
      index += 1;
      continue;
    }
    if (QUOTE.test(line)) {
      const body: string[] = [];
      while (index < lines.length) {
        const quoted = QUOTE.exec(lines[index] ?? '');
        if (quoted === null) {
          break;
        }
        body.push(quoted[1] ?? '');
        index += 1;
      }
      blocks.push({ kind: 'quote', children: parseBlocks(body) });
      continue;
    }
    if (LIST_ITEM.test(line)) {
      const list = parseList(lines, index);
      blocks.push(list.block);
      index = list.next;
      continue;
    }
    const divider = lines[index + 1];
    if (line.includes('|') && divider !== undefined && TABLE_DIVIDER.test(divider)) {
      const header = cells(line);
      const align = cells(divider).map((cell) => {
        const left = cell.startsWith(':');
        const right = cell.endsWith(':');
        if (left && right) {
          return 'center' as const;
        }
        if (right) {
          return 'right' as const;
        }
        return left ? ('left' as const) : null;
      });
      index += 2;
      const rows: (readonly Inline[])[][] = [];
      while (index < lines.length) {
        const current = lines[index] ?? '';
        if (isBlank(current) || !current.includes('|')) {
          break;
        }
        const row = cells(current);
        rows.push(header.map((_, column) => parseInline(row[column] ?? '')));
        index += 1;
      }
      blocks.push({ kind: 'table', align, header: header.map((cell) => parseInline(cell)), rows });
      continue;
    }
    const body: string[] = [line];
    index += 1;
    while (index < lines.length) {
      const current = lines[index] ?? '';
      if (isBlank(current) || startsBlock(current)) {
        break;
      }
      body.push(current);
      index += 1;
    }
    blocks.push({ kind: 'paragraph', children: parseInline(body.join('\n')) });
  }
  return blocks;
}

/**
 * Parses a Markdown document.
 *
 * @param source - The Markdown.
 * @returns The blocks.
 */
export function parseMarkdown(source: string): readonly MdBlock[] {
  return parseBlocks(source.replace(/\r\n?/g, '\n').split('\n'));
}
