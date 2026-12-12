/**
 * The agents tree view: the SME hierarchy with each agent's status, autonomy, queue,
 * spend and lease, collapsible and navigable from the keyboard.
 */

import { useRef, useState, type KeyboardEvent, type ReactElement } from 'react';
import { FiChevronDown, FiChevronRight } from 'react-icons/fi';
import { Link } from 'react-router-dom';

import { paths } from '../../app/paths';
import type { Agent } from '../../api/agents';
import { AgentStatusBadge, AutonomyMeter, KindIcon, Money, Mono, StatusDot } from '../../ui';
import { cn } from '../../vendor/webbpulse-ui/src';
import { formatCountdown } from './format';
import { visibleRows, type TreeRow } from './tree';

/** Props for {@link SmeTree}. */
export interface SmeTreeProps {
  /** Every row, parents before their children. */
  rows: readonly TreeRow[];
  /** The key of the row that holds focus, or null. */
  focusedKey: string | null;
  /** Called when a row takes focus. */
  onFocusKey: (key: string) => void;
  /** Opens an agent's detail page. */
  onOpen: (agent: Agent) => void;
  /** The current time in epoch milliseconds, for lease countdowns. */
  now: number;
  /** The IDs of agents with a change in flight. */
  busy: ReadonlySet<string>;
}

const NEXT_KEYS = new Set(['ArrowDown', 'j']);
const PREVIOUS_KEYS = new Set(['ArrowUp', 'k']);

const GRID =
  'grid grid-cols-[minmax(14rem,1fr)_6.5rem_7rem_4.5rem_5.5rem_10rem] items-center gap-3';

/**
 * Describes a row's lease.
 *
 * @param props - The agent and the current time.
 * @returns The holder and time left, or None.
 */
function Lease({ agent, now }: { agent: Agent | null; now: number }): ReactElement {
  if (agent === null || agent.lease_holder === null) {
    return <span className="text-text-faint">None</span>;
  }
  return (
    <span className="flex min-w-0 flex-col leading-tight">
      <Mono className="truncate text-text">{agent.lease_holder}</Mono>
      {agent.lease_expires_at !== null && (
        <span className="text-xs text-text-muted">
          {formatCountdown(agent.lease_expires_at, now)}
        </span>
      )}
    </span>
  );
}

/**
 * Shows a node's state when no listed agent serves it.
 *
 * @param props - The row.
 * @returns The state.
 */
function NodeState({ row }: { row: TreeRow }): ReactElement {
  if (row.agent !== null) {
    return <AgentStatusBadge status={row.agent.status} />;
  }
  if (row.state === null || row.state === 'active') {
    return <span className="text-xs text-text-faint">No agent</span>;
  }
  return (
    <span className="inline-flex items-center gap-1.5 text-xs text-text-muted capitalize">
      <StatusDot tone={row.state === 'killed' ? 'danger' : 'warning'} />
      {row.state}
    </span>
  );
}

/**
 * Renders the agents as a tree.
 *
 * @param props - The rows, the focused row and what opening a row does.
 * @returns The tree.
 */
export function SmeTree({
  rows,
  focusedKey,
  onFocusKey,
  onOpen,
  now,
  busy,
}: SmeTreeProps): ReactElement {
  const [collapsed, setCollapsed] = useState<ReadonlySet<string>>(() => new Set());
  const items = useRef(new Map<string, HTMLLIElement>());
  const shown = visibleRows(rows, collapsed);
  const focusIndex = Math.max(
    shown.findIndex((row) => row.key === focusedKey),
    0,
  );

  const toggle = (key: string, open: boolean): void => {
    setCollapsed((current) => {
      const next = new Set(current);
      if (open) {
        next.delete(key);
      } else {
        next.add(key);
      }
      return next;
    });
  };

  const moveTo = (index: number): void => {
    const row = shown[Math.min(Math.max(index, 0), shown.length - 1)];
    if (row !== undefined) {
      onFocusKey(row.key);
      items.current.get(row.key)?.focus();
    }
  };

  const onKeyDown = (event: KeyboardEvent<HTMLUListElement>): void => {
    if (event.metaKey || event.ctrlKey || event.altKey) {
      return;
    }
    const row = shown[focusIndex];
    if (row === undefined) {
      return;
    }
    const open = !collapsed.has(row.key);
    if (NEXT_KEYS.has(event.key)) {
      moveTo(focusIndex + 1);
    } else if (PREVIOUS_KEYS.has(event.key)) {
      moveTo(focusIndex - 1);
    } else if (event.key === 'Home') {
      moveTo(0);
    } else if (event.key === 'End') {
      moveTo(shown.length - 1);
    } else if (event.key === 'ArrowRight' && row.hasChildren) {
      if (open) {
        moveTo(focusIndex + 1);
      } else {
        toggle(row.key, true);
      }
    } else if (event.key === 'ArrowLeft') {
      if (row.hasChildren && open) {
        toggle(row.key, false);
      } else if (row.parent !== null) {
        moveTo(shown.findIndex((entry) => entry.key === row.parent));
      }
    } else if (event.key === 'Enter' && row.agent !== null) {
      onOpen(row.agent);
    } else {
      return;
    }
    event.preventDefault();
  };

  return (
    <div className="min-w-[52rem]">
      <div
        aria-hidden
        className={cn(
          GRID,
          'border-b border-line px-6 py-2 text-xs font-medium tracking-wide text-text-muted uppercase',
        )}
      >
        <span>Agent</span>
        <span>Status</span>
        <span>Autonomy</span>
        <span className="text-right">Pending</span>
        <span className="text-right">Spend today</span>
        <span>Lease</span>
      </div>
      <ul role="tree" aria-label="Agent hierarchy" onKeyDown={onKeyDown}>
        {shown.map((row, index) => {
          const open = !collapsed.has(row.key);
          const agent = row.agent;
          return (
            <li
              key={row.key}
              ref={(element) => {
                if (element === null) {
                  items.current.delete(row.key);
                } else {
                  items.current.set(row.key, element);
                }
              }}
              role="treeitem"
              aria-level={row.level}
              aria-expanded={row.hasChildren ? open : undefined}
              aria-selected={index === focusIndex}
              aria-label={row.name}
              aria-busy={agent !== null && busy.has(agent.agent_id)}
              tabIndex={index === focusIndex ? 0 : -1}
              data-agent-id={agent?.agent_id}
              onFocus={() => {
                onFocusKey(row.key);
              }}
              className={cn(
                GRID,
                'min-h-(--layout-row) border-b border-line px-6 py-1.5 text-sm outline-none',
                'hover:bg-hover focus-visible:bg-hover focus-visible:ring-1 focus-visible:ring-accent',
              )}
            >
              <span
                className="flex min-w-0 items-center gap-2"
                style={{ paddingLeft: `${String((row.level - 1) * 1.25)}rem` }}
              >
                {row.hasChildren ? (
                  <button
                    type="button"
                    tabIndex={-1}
                    aria-label={`${open ? 'Collapse' : 'Expand'} ${row.name}`}
                    onClick={() => {
                      toggle(row.key, !open);
                    }}
                    className="rounded-sm p-0.5 text-text-muted hover:bg-raised hover:text-text"
                  >
                    {open ? (
                      <FiChevronDown aria-hidden className="size-3.5" />
                    ) : (
                      <FiChevronRight aria-hidden className="size-3.5" />
                    )}
                  </button>
                ) : (
                  <span aria-hidden className="w-4.5 shrink-0" />
                )}
                <KindIcon kind={row.kind} />
                {agent === null ? (
                  <span className="truncate text-text-muted">{row.name}</span>
                ) : (
                  <Link
                    to={paths.agent(agent.agent_id)}
                    tabIndex={-1}
                    className="truncate font-medium text-text hover:underline"
                  >
                    {row.name}
                  </Link>
                )}
                {agent !== null && (
                  <Mono className="truncate text-text-faint">{agent.agent_id}</Mono>
                )}
              </span>
              <span title={row.stateReason ?? undefined}>
                <NodeState row={row} />
              </span>
              <span>{agent !== null && <AutonomyMeter level={agent.autonomy} />}</span>
              <span className="text-right tabular-nums">{agent?.pending_events ?? ''}</span>
              <span className="text-right">
                {agent !== null && <Money amount={agent.spent_today_usd} />}
              </span>
              <Lease agent={agent} now={now} />
            </li>
          );
        })}
      </ul>
    </div>
  );
}
