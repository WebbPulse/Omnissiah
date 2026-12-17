/**
 * Renders a Markdown reply as React elements, with code blocks that copy.
 */

import { useMemo, type ReactElement, type ReactNode } from 'react';

import { CopyButton } from '../../vendor/webbpulse-ui/src';
import { parseMarkdown, type Inline, type MdBlock } from './mdparse';

const HEADING_CLASS = 'mt-4 mb-1.5 font-semibold text-text first:mt-0';

/** Props for {@link CodeBlock}. */
export interface CodeBlockProps {
  /** The code. */
  code: string;
  /** The language named on the fence, if any. */
  lang: string | null;
}

/**
 * A fenced code block with its language and a copy button.
 *
 * @param props - The code and its language.
 * @returns The block.
 */
export function CodeBlock({ code, lang }: CodeBlockProps): ReactElement {
  return (
    <div className="my-3 overflow-hidden rounded-md border border-line bg-raised">
      <div className="flex items-center justify-between border-b border-line py-1 pr-1 pl-3">
        <span className="font-mono text-2xs text-text-faint">{lang ?? 'text'}</span>
        <CopyButton value={code} subject="code" variant="ghost" size="sm" />
      </div>
      <pre className="m-0 overflow-x-auto p-3 font-mono text-xs leading-relaxed text-text">
        <code>{code}</code>
      </pre>
    </div>
  );
}

/**
 * Renders inline runs.
 *
 * @param runs - The runs.
 * @returns The elements.
 */
function renderInline(runs: readonly Inline[]): ReactNode[] {
  return runs.map((run, index) => {
    switch (run.kind) {
      case 'text':
        return run.text;
      case 'code':
        return (
          <code
            key={index}
            className="rounded-xs bg-raised px-1 py-px font-mono text-[0.9em] text-text"
          >
            {run.text}
          </code>
        );
      case 'strong':
        return (
          <strong key={index} className="font-semibold text-text">
            {renderInline(run.children)}
          </strong>
        );
      case 'em':
        return <em key={index}>{renderInline(run.children)}</em>;
      case 'del':
        return <del key={index}>{renderInline(run.children)}</del>;
      case 'link':
        return (
          <a
            key={index}
            href={run.href}
            target="_blank"
            rel="noreferrer noopener"
            className="text-accent underline underline-offset-2 hover:text-accent-strong"
          >
            {renderInline(run.children)}
          </a>
        );
      case 'break':
        return <br key={index} />;
    }
  });
}

/**
 * Renders blocks.
 *
 * @param blocks - The blocks.
 * @returns The elements.
 */
function renderBlocks(blocks: readonly MdBlock[]): ReactNode[] {
  return blocks.map((block, index) => {
    switch (block.kind) {
      case 'paragraph':
        return (
          <p key={index} className="my-2 first:mt-0 last:mb-0">
            {renderInline(block.children)}
          </p>
        );
      case 'heading': {
        const level = Math.min(Math.max(block.level + 2, 3), 6);
        const Tag = level === 3 ? 'h3' : level === 4 ? 'h4' : level === 5 ? 'h5' : 'h6';
        const size = level === 3 ? 'text-xl' : level === 4 ? 'text-lg' : 'text-base';
        return (
          <Tag key={index} className={`${HEADING_CLASS} ${size}`}>
            {renderInline(block.children)}
          </Tag>
        );
      }
      case 'code':
        return <CodeBlock key={index} code={block.text} lang={block.lang} />;
      case 'quote':
        return (
          <blockquote
            key={index}
            className="my-3 border-l-2 border-line-strong pl-3 text-text-muted"
          >
            {renderBlocks(block.children)}
          </blockquote>
        );
      case 'list': {
        const items = block.items.map((item, itemIndex) => (
          <li key={itemIndex} className="my-1 pl-1">
            {renderBlocks(item.children)}
          </li>
        ));
        return block.ordered ? (
          <ol
            key={index}
            start={block.start === 1 ? undefined : block.start}
            className="my-2 list-decimal pl-5"
          >
            {items}
          </ol>
        ) : (
          <ul key={index} className="my-2 list-disc pl-5">
            {items}
          </ul>
        );
      }
      case 'table':
        return (
          <div key={index} className="my-3 overflow-x-auto rounded-md border border-line">
            <table className="w-full border-collapse text-sm">
              <thead className="bg-raised">
                <tr>
                  {block.header.map((cell, column) => (
                    <th
                      key={column}
                      className="border-b border-line px-3 py-1.5 text-left align-bottom font-medium"
                      style={{ textAlign: block.align[column] ?? undefined }}
                    >
                      {renderInline(cell)}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {block.rows.map((row, rowIndex) => (
                  <tr key={rowIndex} className="border-b border-line last:border-b-0">
                    {row.map((cell, column) => (
                      <td
                        key={column}
                        className="px-3 py-1.5 align-top"
                        style={{ textAlign: block.align[column] ?? undefined }}
                      >
                        {renderInline(cell)}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        );
      case 'rule':
        return <hr key={index} className="my-4 border-line" />;
    }
  });
}

/** Props for {@link Markdown}. */
export interface MarkdownProps {
  /** The Markdown source. */
  source: string;
}

/**
 * Renders Markdown safely: links are limited to web, mail and in-page targets,
 * and no raw HTML is ever injected.
 *
 * @param props - The source.
 * @returns The rendered content.
 */
export function Markdown({ source }: MarkdownProps): ReactElement {
  const blocks = useMemo(() => parseMarkdown(source), [source]);
  return <div className="text-base leading-relaxed text-text">{renderBlocks(blocks)}</div>;
}
