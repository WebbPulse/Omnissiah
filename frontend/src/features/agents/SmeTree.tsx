/**
 * The agents tree view: the SME hierarchy with each agent's status, autonomy, queue,
 * spend and lease, each SME's subagents below it, collapsible and navigable from the
 * keyboard.
 */

import { useRef, useState, type KeyboardEvent, type ReactElement } from 'react';
import { FiChevronDown, FiChevronRight } from 'react-icons/fi';
import { Link } from 'react-router-dom';

import { paths } from '../../app/paths';
import type { Agent, Subagent } from '../../api/agents';
import {
  AgentStatusBadge,
  AutonomyMeter,
  KindIcon,
  Money,
  Mono,
  RelativeTime,
  StatusDot,
} from '../../ui';
import { cn } from '../../vendor/webbpulse-ui/src';
import { formatCountdown } from './format';
import { SubagentCount, SubagentIcon, SubagentStateBadge } from './Subagents';
import {
  collapsedKeys,
  visibleRows,
  type FinishedTreeRow,
  type SmeTreeRow,
  type SubagentTreeRow,
  type TreeRow,
} from './tree';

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
  /** Opens a subagent's detail, on the page of the SME that spawned it. */
  onOpenSubagent: (agent: Agent, subagent: Subagent) => void;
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
function NodeState({ row }: { row: SmeTreeRow }): ReactElement {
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
 * Renders the button that expands or collapses a row, or a spacer for a row with
 * nothing below it.
 *
 * @param props - The row, whether it is open, and what toggling does.
 * @returns The button or spacer.
 */
function Toggle({
  row,
  open,
  onToggle,
}: {
  row: TreeRow;
  open: boolean;
  onToggle: (key: string, open: boolean) => void;
}): ReactElement {
  if (!row.hasChildren) {
    return <span aria-hidden className="w-4.5 shrink-0" />;
  }
  return (
    <button
      type="button"
      tabIndex={-1}
      aria-label={`${open ? 'Collapse' : 'Expand'} ${row.name}`}
      onClick={() => {
        onToggle(row.key, !open);
      }}
      className="rounded-sm p-0.5 text-text-muted hover:bg-raised hover:text-text"
    >
      {open ? (
        <FiChevronDown aria-hidden className="size-3.5" />
      ) : (
        <FiChevronRight aria-hidden className="size-3.5" />
      )}
    </button>
  );
}

/**
 * Indents a row's first cell by its level.
 *
 * @param level - The row's level.
 * @returns The style.
 */
function indent(level: number): { paddingLeft: string } {
  return { paddingLeft: `${String((level - 1) * 1.25)}rem` };
}

/**
 * Renders the cells of an SME row.
 *
 * @param props - The row, whether it is open, the current time and what toggling does.
 * @returns The cells.
 */
function SmeCells({
  row,
  open,
  now,
  onToggle,
}: {
  row: SmeTreeRow;
  open: boolean;
  now: number;
  onToggle: (key: string, open: boolean) => void;
}): ReactElement {
  const agent = row.agent;
  return (
    <>
      <span className="flex min-w-0 items-center gap-2" style={indent(row.level)}>
        <Toggle row={row} open={open} onToggle={onToggle} />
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
        {agent !== null && <Mono className="truncate text-text-faint">{agent.agent_id}</Mono>}
        {agent !== null && agent.subagents.length > 0 && (
          <SubagentCount subagents={agent.subagents} />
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
    </>
  );
}

/**
 * Renders where a subagent works: its repository, then its pull request or branch.
 *
 * @param props - The subagent.
 * @returns The cell's content.
 */
function SubagentWork({ subagent }: { subagent: Subagent }): ReactElement {
  let work: ReactElement | null = null;
  if (subagent.pull_request !== null && subagent.pull_request_url !== null) {
    work = (
      <a
        href={subagent.pull_request_url}
        target="_blank"
        rel="noreferrer"
        tabIndex={-1}
        className="shrink-0 text-accent hover:underline"
      >
        PR #{subagent.pull_request}
      </a>
    );
  } else if (subagent.pull_request !== null) {
    work = <Mono className="shrink-0">#{subagent.pull_request}</Mono>;
  } else if (subagent.branch !== null) {
    work = (
      <span className="min-w-0 truncate" title={subagent.branch}>
        <Mono className="text-text-faint">{subagent.branch}</Mono>
      </span>
    );
  }
  return (
    <span className="col-span-2 flex min-w-0 items-center gap-2">
      <Mono className="shrink-0 truncate">{subagent.repo}</Mono>
      {work}
    </span>
  );
}

/**
 * Renders the cells of a subagent row: lighter than an SME's, with its state, work,
 * spend and start time.
 *
 * @param props - The row.
 * @returns The cells.
 */
function SubagentCells({ row }: { row: SubagentTreeRow }): ReactElement {
  const { agent, subagent } = row;
  return (
    <>
      <span className="flex min-w-0 items-center gap-2" style={indent(row.level)}>
        <span aria-hidden className="w-4.5 shrink-0" />
        <SubagentIcon />
        <Link
          to={paths.subagent(agent.agent_id, subagent.repo, subagent.name)}
          tabIndex={-1}
          className="truncate text-text hover:underline"
        >
          {subagent.name}
        </Link>
        {subagent.issue !== null && <Mono className="shrink-0">{subagent.issue}</Mono>}
      </span>
      <span>
        <SubagentStateBadge subagent={subagent} />
      </span>
      <SubagentWork subagent={subagent} />
      <span className="text-right">
        <Money amount={subagent.spent_usd} />
      </span>
      <span>
        Started <RelativeTime value={subagent.started_at} />
      </span>
    </>
  );
}

/**
 * Renders the cells of the row gathering an SME's finished and failed subagents.
 *
 * @param props - The row, whether it is open, and what toggling does.
 * @returns The cells.
 */
function FinishedCells({
  row,
  open,
  onToggle,
}: {
  row: FinishedTreeRow;
  open: boolean;
  onToggle: (key: string, open: boolean) => void;
}): ReactElement {
  return (
    <span className="col-span-6 flex min-w-0 items-center gap-2" style={indent(row.level)}>
      <Toggle row={row} open={open} onToggle={onToggle} />
      <SubagentIcon />
      <span className="truncate">{row.name}</span>
    </span>
  );
}

/**
 * Renders the agents as a tree, each SME's subagents below it.
 *
 * @param props - The rows, the focused row and what opening a row does.
 * @returns The tree.
 */
export function SmeTree({
  rows,
  focusedKey,
  onFocusKey,
  onOpen,
  onOpenSubagent,
  now,
  busy,
}: SmeTreeProps): ReactElement {
  const [toggled, setToggled] = useState<ReadonlyMap<string, boolean>>(() => new Map());
  const items = useRef(new Map<string, HTMLLIElement>());
  const collapsed = collapsedKeys(rows, toggled);
  const shown = visibleRows(rows, collapsed);
  const focusIndex = Math.max(
    shown.findIndex((row) => row.key === focusedKey),
    0,
  );

  const toggle = (key: string, open: boolean): void => {
    setToggled((current) => new Map(current).set(key, open));
  };

  const moveTo = (index: number): void => {
    const row = shown[Math.min(Math.max(index, 0), shown.length - 1)];
    if (row !== undefined) {
      onFocusKey(row.key);
      items.current.get(row.key)?.focus();
    }
  };

  const activate = (row: TreeRow, open: boolean): void => {
    if (row.type === 'subagent') {
      onOpenSubagent(row.agent, row.subagent);
    } else if (row.type === 'finished') {
      toggle(row.key, !open);
    } else if (row.agent !== null) {
      onOpen(row.agent);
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
    } else if (event.key === 'Enter') {
      activate(row, open);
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
          const sme = row.type === 'sme' ? row.agent : null;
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
              aria-busy={sme !== null && busy.has(sme.agent_id)}
              tabIndex={index === focusIndex ? 0 : -1}
              data-agent-id={sme?.agent_id}
              data-subagent-key={row.type === 'subagent' ? row.key : undefined}
              onFocus={() => {
                onFocusKey(row.key);
              }}
              className={cn(
                GRID,
                'border-b border-line px-6 outline-none',
                'hover:bg-hover focus-visible:bg-hover focus-visible:ring-1 focus-visible:ring-accent',
                row.type === 'sme'
                  ? 'min-h-(--layout-row) py-1.5 text-sm'
                  : 'min-h-8 py-1 text-xs text-text-muted',
              )}
            >
              {row.type === 'sme' && <SmeCells row={row} open={open} now={now} onToggle={toggle} />}
              {row.type === 'subagent' && <SubagentCells row={row} />}
              {row.type === 'finished' && <FinishedCells row={row} open={open} onToggle={toggle} />}
            </li>
          );
        })}
      </ul>
    </div>
  );
}
