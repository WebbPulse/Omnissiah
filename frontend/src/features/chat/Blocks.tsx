/**
 * The body of a turn: text, tool calls, and delegation cards that open to show
 * the nested work.
 */

import { useState, type ReactElement } from 'react';
import { FiAlertTriangle, FiCheck, FiChevronRight, FiShield } from 'react-icons/fi';

import { KindIcon } from '../../ui';
import { cn, Spinner } from '../../vendor/webbpulse-ui/src';
import { Markdown } from './Markdown';
import { ToolCallRow } from './ToolCallRow';
import {
  countDenied,
  groupBlocks,
  summarizeDelegations,
  type Block,
  type DelegationView,
} from './transcript';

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

/**
 * Counts the tool calls anywhere in a delegation's work.
 *
 * @param blocks - The blocks.
 * @returns How many calls were made.
 */
function countCalls(blocks: readonly Block[]): number {
  return blocks.reduce((total, block) => {
    if (block.kind === 'tool') {
      return total + 1;
    }
    if (block.kind === 'delegation') {
      return total + countCalls(block.delegation.blocks);
    }
    return total;
  }, 0);
}

/** Props for {@link DelegationStatus}. */
interface DelegationStatusProps {
  delegation: DelegationView;
}

/**
 * The live status of one delegation, as a short label.
 *
 * @param props - The delegation.
 * @returns The label.
 */
function DelegationStatus({ delegation }: DelegationStatusProps): ReactElement {
  if (delegation.status === 'running') {
    return (
      <span className="inline-flex items-center gap-1.5 text-2xs text-accent">
        <Spinner size="xs" label={`${delegation.sme.name} is working`} />
        Working
      </span>
    );
  }
  return delegation.status === 'failed' ? (
    <span className="text-2xs font-medium text-warning">Failed</span>
  ) : (
    <span className="text-2xs text-success">Done</span>
  );
}

/** Props for {@link DelegationDetail}. */
interface DelegationDetailProps {
  delegation: DelegationView;
}

/**
 * One delegation opened up: its task, the SME's tool calls and decisions, and
 * what it returned.
 *
 * @param props - The delegation.
 * @returns The section.
 */
function DelegationDetail({ delegation }: DelegationDetailProps): ReactElement {
  const calls = countCalls(delegation.blocks);
  const denied = countDenied(delegation.blocks);
  return (
    <section
      aria-label={delegation.sme.name}
      className="border-t border-line px-3 py-2.5 first:border-t-0"
    >
      <header className="flex items-center gap-2">
        <KindIcon kind={delegation.sme.kind} />
        <span className="text-sm font-medium text-text">{delegation.sme.name}</span>
        <span className="text-2xs text-text-faint">{kindLabel(delegation.sme.kind)}</span>
        <span className="ml-auto flex items-center gap-3">
          {calls === 0 ? null : (
            <span className="text-2xs text-text-faint">
              {calls === 1 ? '1 call' : `${String(calls)} calls`}
            </span>
          )}
          {denied === 0 ? null : (
            <span className="text-2xs text-danger">{`${String(denied)} denied`}</span>
          )}
          <DelegationStatus delegation={delegation} />
        </span>
      </header>
      {delegation.task === '' ? null : (
        <div className="mt-2">
          <span className="text-2xs font-medium text-text-faint uppercase">Task</span>
          <p className="m-0 mt-0.5 text-sm text-text-muted">{delegation.task}</p>
        </div>
      )}
      {delegation.blocks.length === 0 ? null : (
        <div className="mt-2 border-l border-line pl-2">
          <BlockList blocks={delegation.blocks} />
        </div>
      )}
      {delegation.result_summary === null ? null : (
        <div
          data-error={delegation.status === 'failed'}
          className={cn(
            'mt-2 rounded-md px-2.5 py-2',
            delegation.status === 'failed' ? 'bg-warning/10' : 'bg-raised',
          )}
        >
          <span className="text-2xs font-medium text-text-faint uppercase">
            {delegation.status === 'failed' ? 'Error' : 'Result'}
          </span>
          <Markdown source={delegation.result_summary} />
        </div>
      )}
    </section>
  );
}

/** Props for {@link DelegationGroup}. */
export interface DelegationGroupProps {
  /** Consecutive delegations from one point in the turn. */
  delegations: readonly DelegationView[];
}

/**
 * A card that says who was consulted and how it went, opening to each
 * delegation's task, work and result.
 *
 * @param props - The delegations.
 * @returns The card.
 */
export function DelegationGroup({ delegations }: DelegationGroupProps): ReactElement {
  const [open, setOpen] = useState(false);
  const summary = summarizeDelegations(delegations);
  const running = summary.running.length > 0;
  const label = running
    ? `Asking ${joinNames(summary.running.map((sme) => sme.name))}…`
    : `Consulted ${joinNames(summary.finished.map((sme) => sme.name))}`;
  const kinds = [...new Set(delegations.map((delegation) => delegation.sme.kind))];

  return (
    <div
      data-open={open}
      className={cn(
        'my-3 overflow-hidden rounded-lg border bg-surface',
        running ? 'border-accent/40' : 'border-line',
      )}
    >
      <button
        type="button"
        aria-expanded={open}
        onClick={() => {
          setOpen((value) => !value);
        }}
        className="flex h-9 w-full min-w-0 items-center gap-2 px-3 text-left text-sm hover:bg-hover"
      >
        <FiChevronRight
          aria-hidden
          className={cn(
            'size-3 shrink-0 text-text-faint transition-transform',
            open && 'rotate-90',
          )}
        />
        <span className="flex shrink-0 items-center gap-1">
          {kinds.map((kind) => (
            <KindIcon key={kind} kind={kind} />
          ))}
        </span>
        <span className="min-w-0 truncate font-medium text-text" title={label}>
          {label}
        </span>
        <span className="ml-auto flex shrink-0 items-center gap-2">
          {summary.denied > 0 ? (
            <span className="inline-flex items-center gap-1 text-2xs text-danger">
              <FiShield aria-hidden className="size-3" />
              <span aria-hidden>{summary.denied}</span>
              <span className="sr-only">
                {summary.denied === 1 ? 'call denied by policy' : 'calls denied by policy'}
              </span>
            </span>
          ) : null}
          {running ? (
            <Spinner size="xs" label="Working" />
          ) : summary.failed > 0 ? (
            <span className="inline-flex text-warning" title="Returned an error">
              <FiAlertTriangle aria-hidden className="size-3.5" />
              <span className="sr-only">Returned an error</span>
            </span>
          ) : (
            <span className="inline-flex text-success">
              <FiCheck aria-hidden className="size-3.5" />
              <span className="sr-only">Done</span>
            </span>
          )}
        </span>
      </button>
      {open ? (
        <div className="border-t border-line">
          {delegations.map((delegation) => (
            <DelegationDetail key={delegation.delegation_id} delegation={delegation} />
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
    <div className="flex flex-col">
      {groupBlocks(blocks).map((block) => {
        switch (block.kind) {
          case 'text':
            return <Markdown key={block.id} source={block.text} />;
          case 'tool':
            return <ToolCallRow key={block.id} call={block.call} />;
          case 'system':
            return (
              <p key={block.id} className="my-1 text-xs text-text-faint italic">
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
