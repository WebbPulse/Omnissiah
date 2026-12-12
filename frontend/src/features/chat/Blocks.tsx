/**
 * The body of a turn: text, tool calls, and delegations folded into one quiet
 * line each, which open to show the nested work.
 */

import { useState, type ReactElement } from 'react';

import { Spinner } from '../../vendor/webbpulse-ui/src';
import { Icon } from './icons';
import { Markdown } from './Markdown';
import { ToolCallRow } from './ToolCallRow';
import { groupBlocks, summarizeDelegations, type Block, type DelegationView } from './transcript';

/**
 * Joins SME names without repeats.
 *
 * @param names - The names, in order.
 * @returns Text such as `Payments, Checkout API`.
 */
function joinNames(names: readonly string[]): string {
  return [...new Set(names)].join(', ');
}

/**
 * Capitalises an SME kind for display.
 *
 * @param kind - The kind.
 * @returns Text such as `Team`.
 */
function kindLabel(kind: string): string {
  return kind.charAt(0).toUpperCase() + kind.slice(1);
}

/** Props for {@link DelegationGroup}. */
export interface DelegationGroupProps {
  /** Consecutive delegations from one point in the turn. */
  delegations: readonly DelegationView[];
}

/**
 * One line that says who was consulted, opening to each delegation's task,
 * work and result.
 *
 * @param props - The delegations.
 * @returns The group.
 */
export function DelegationGroup({ delegations }: DelegationGroupProps): ReactElement {
  const [open, setOpen] = useState(false);
  const summary = summarizeDelegations(delegations);
  const running = summary.running.length > 0;
  const label = running
    ? `Asking ${joinNames(summary.running.map((sme) => sme.name))}…`
    : `Consulted ${joinNames(summary.finished.map((sme) => sme.name))}`;

  return (
    <div className="chat-delegation" data-open={open}>
      <button
        type="button"
        className="chat-delegation-line"
        aria-expanded={open}
        onClick={() => {
          setOpen((value) => !value);
        }}
      >
        <Icon name="chevron" size={12} className="chat-chevron" />
        <span className="chat-delegation-label">{label}</span>
        {running ? (
          <Spinner size="sm" label="Working" />
        ) : summary.failed > 0 ? (
          <span className="chat-delegation-mark" data-tone="warning" title="Returned an error">
            <Icon name="alert" size={13} />
            <span className="wp-sr-only">Returned an error</span>
          </span>
        ) : (
          <span className="chat-delegation-mark" data-tone="success">
            <Icon name="check" size={13} />
            <span className="wp-sr-only">Done</span>
          </span>
        )}
        {summary.denied > 0 ? (
          <span className="chat-delegation-denied" title="Calls denied by policy">
            <Icon name="shield" size={12} />
            <span>{summary.denied}</span>
            <span className="wp-sr-only">
              {summary.denied === 1 ? 'call denied by policy' : 'calls denied by policy'}
            </span>
          </span>
        ) : null}
      </button>
      {open ? (
        <div className="chat-delegation-body">
          {delegations.map((delegation) => (
            <section
              key={delegation.delegation_id}
              className="chat-delegation-item"
              aria-label={delegation.sme.name}
            >
              <header className="chat-delegation-head">
                <span className="chat-delegation-name">{delegation.sme.name}</span>
                <span className="chat-delegation-kind">{kindLabel(delegation.sme.kind)}</span>
                {delegation.status === 'running' ? (
                  <Spinner size="sm" label={`${delegation.sme.name} is working`} />
                ) : null}
              </header>
              {delegation.task === '' ? null : (
                <div className="chat-delegation-section">
                  <span className="chat-delegation-caption">Task</span>
                  <p className="chat-delegation-task">{delegation.task}</p>
                </div>
              )}
              {delegation.blocks.length === 0 ? null : (
                <div className="chat-delegation-work">
                  <BlockList blocks={delegation.blocks} />
                </div>
              )}
              {delegation.result_summary === null ? null : (
                <div
                  className="chat-delegation-section"
                  data-error={delegation.status === 'failed'}
                >
                  <span className="chat-delegation-caption">
                    {delegation.status === 'failed' ? 'Error' : 'Result'}
                  </span>
                  <Markdown source={delegation.result_summary} />
                </div>
              )}
            </section>
          ))}
        </div>
      ) : null}
    </div>
  );
}

/** Props for {@link BlockList}. */
export interface BlockListProps {
  /** The blocks, in order. */
  blocks: readonly Block[];
}

/**
 * Renders a turn's blocks, or a delegation's, in order.
 *
 * @param props - The blocks.
 * @returns The list.
 */
export function BlockList({ blocks }: BlockListProps): ReactElement {
  return (
    <div className="chat-blocks">
      {groupBlocks(blocks).map((block) => {
        switch (block.kind) {
          case 'text':
            return <Markdown key={block.id} source={block.text} />;
          case 'tool':
            return <ToolCallRow key={block.id} call={block.call} />;
          case 'system':
            return (
              <p key={block.id} className="chat-system">
                {block.text}
              </p>
            );
          case 'delegations':
            return <DelegationGroup key={block.id} delegations={block.delegations} />;
        }
      })}
    </div>
  );
}
