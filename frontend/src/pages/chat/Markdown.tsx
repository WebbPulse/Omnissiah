/**
 * Renders a Markdown reply as React elements, with code blocks that copy.
 */

import { useEffect, useMemo, useState, type ReactElement, type ReactNode } from 'react';

import { Icon } from './icons';
import { parseMarkdown, type Inline, type MdBlock } from './mdparse';

const COPIED_MS = 1500;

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
  const [copied, setCopied] = useState(false);

  useEffect(() => {
    if (!copied) {
      return undefined;
    }
    const timer = setTimeout(() => {
      setCopied(false);
    }, COPIED_MS);
    return () => {
      clearTimeout(timer);
    };
  }, [copied]);

  const copy = (): void => {
    if (typeof navigator === 'undefined' || navigator.clipboard === undefined) {
      return;
    }
    navigator.clipboard
      .writeText(code)
      .then(() => {
        setCopied(true);
      })
      .catch(() => undefined);
  };

  return (
    <div className="chat-code">
      <div className="chat-code-bar">
        <span className="chat-code-lang">{lang ?? 'text'}</span>
        <button
          type="button"
          className="chat-code-copy"
          onClick={copy}
          aria-label={copied ? 'Copied' : 'Copy code'}
        >
          <Icon name={copied ? 'check' : 'copy'} size={14} />
          <span>{copied ? 'Copied' : 'Copy'}</span>
        </button>
      </div>
      <pre>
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
        return <code key={index}>{run.text}</code>;
      case 'strong':
        return <strong key={index}>{renderInline(run.children)}</strong>;
      case 'em':
        return <em key={index}>{renderInline(run.children)}</em>;
      case 'del':
        return <del key={index}>{renderInline(run.children)}</del>;
      case 'link':
        return (
          <a key={index} href={run.href} target="_blank" rel="noreferrer noopener">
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
        return <p key={index}>{renderInline(block.children)}</p>;
      case 'heading': {
        const level = Math.min(Math.max(block.level + 2, 3), 6);
        const Tag = level === 3 ? 'h3' : level === 4 ? 'h4' : level === 5 ? 'h5' : 'h6';
        return <Tag key={index}>{renderInline(block.children)}</Tag>;
      }
      case 'code':
        return <CodeBlock key={index} code={block.text} lang={block.lang} />;
      case 'quote':
        return <blockquote key={index}>{renderBlocks(block.children)}</blockquote>;
      case 'list': {
        const items = block.items.map((item, itemIndex) => (
          <li key={itemIndex}>{renderBlocks(item.children)}</li>
        ));
        return block.ordered ? (
          <ol key={index} start={block.start === 1 ? undefined : block.start}>
            {items}
          </ol>
        ) : (
          <ul key={index}>{items}</ul>
        );
      }
      case 'table':
        return (
          <div key={index} className="chat-table">
            <table>
              <thead>
                <tr>
                  {block.header.map((cell, column) => (
                    <th key={column} style={{ textAlign: block.align[column] ?? undefined }}>
                      {renderInline(cell)}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {block.rows.map((row, rowIndex) => (
                  <tr key={rowIndex}>
                    {row.map((cell, column) => (
                      <td key={column} style={{ textAlign: block.align[column] ?? undefined }}>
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
        return <hr key={index} />;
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
  return <div className="chat-markdown">{renderBlocks(blocks)}</div>;
}
