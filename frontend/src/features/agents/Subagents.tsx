/**
 * The swarm on the agents screens: the subagents each SME spawned, their icon and count,
 * and the counts of the whole swarm by state.
 */

import { useEffect, useRef, type ReactElement } from 'react';
import { FiCpu } from 'react-icons/fi';
import { Link, useLocation } from 'react-router-dom';

import { paths, subagentAnchor } from '../../app/paths';
import type { Agent, Subagent, SubagentChat, Swarm, SwarmState } from '../../api/agents';
import { Money, Mono, Panel, RelativeTime } from '../../ui';
import { Badge, cn, type BadgeVariant } from '../../vendor/webbpulse-ui/src';
import { countByState, describeCounts, SWARM_STATES, swarmStateLabel } from './format';

const STATE_VARIANTS: Readonly<Record<SwarmState, BadgeVariant>> = {
  queued: 'neutral',
  running: 'info',
  finished: 'success',
  failed: 'destructive',
};

/**
 * Renders the icon that marks a subagent, smaller than an SME's kind icon.
 *
 * @param props - Extra classes.
 * @returns The icon.
 */
export function SubagentIcon({ className }: { className?: string }): ReactElement {
  return <FiCpu aria-hidden className={cn('size-3 shrink-0 text-text-faint', className)} />;
}

/**
 * Renders how many subagents an SME spawned, with their counts by state as the title.
 *
 * @param props - The subagents.
 * @returns The badge.
 */
export function SubagentCount({ subagents }: { subagents: readonly Subagent[] }): ReactElement {
  return (
    <Badge
      variant="outline"
      title={describeCounts(countByState(subagents))}
      aria-label={`${subagents.length} subagents`}
      className="shrink-0 gap-1 tabular-nums"
    >
      <SubagentIcon className="text-current" />
      {subagents.length}
    </Badge>
  );
}

/**
 * Renders a subagent's state as a badge, with its exact status as the title.
 *
 * @param props - The subagent.
 * @returns The badge.
 */
export function SubagentStateBadge({ subagent }: { subagent: Subagent }): ReactElement {
  return (
    <Badge variant={STATE_VARIANTS[subagent.state]} title={subagent.status}>
      {swarmStateLabel(subagent.state)}
    </Badge>
  );
}

/**
 * Renders the size of the whole swarm: SMEs, subagents and subagents by state.
 *
 * @param props - The swarm's counts.
 * @returns The summary.
 */
export function SwarmSummary({ swarm }: { swarm: Swarm }): ReactElement {
  return (
    <dl aria-label="Swarm" className="flex flex-wrap items-baseline gap-x-4 gap-y-1 text-xs">
      <div className="flex items-baseline gap-1">
        <dt className="text-text-muted">Swarm</dt>
        <dd className="font-medium text-text tabular-nums">{swarm.total}</dd>
      </div>
      <div className="flex items-baseline gap-1">
        <dt className="text-text-muted">SMEs</dt>
        <dd className="text-text tabular-nums">{swarm.smes}</dd>
      </div>
      <div className="flex items-baseline gap-1">
        <dt className="text-text-muted">Subagents</dt>
        <dd className="text-text tabular-nums">{swarm.subagents}</dd>
      </div>
      {SWARM_STATES.map((state) => (
        <div key={state} className="flex items-baseline gap-1">
          <dt className="text-text-muted">{swarmStateLabel(state)}</dt>
          <dd className="text-text tabular-nums">{swarm[state]}</dd>
        </div>
      ))}
    </dl>
  );
}

/**
 * Renders a link to a chat thread a subagent's launching turn reported to.
 *
 * @param props - The chat link.
 * @returns The link.
 */
function ChatLink({ chat }: { chat: SubagentChat }): ReactElement {
  const delegation = chat.delegation_id ?? null;
  return (
    <Link
      to={paths.chat(chat.thread_id, { turn: chat.turn_id, inspect: delegation !== null })}
      className="text-accent hover:underline"
    >
      {delegation === null ? 'Chat' : 'Delegation'}
    </Link>
  );
}

/**
 * Renders what a subagent works on: its issue, else its branch.
 *
 * @param props - The subagent.
 * @returns The issue or branch.
 */
function WorkingOn({ subagent }: { subagent: Subagent }): ReactElement {
  if (subagent.issue !== null) {
    return (
      <span className="flex min-w-0 flex-col">
        <Mono>{subagent.issue}</Mono>
        {subagent.branch !== null && (
          <Mono className="truncate text-text-faint">{subagent.branch}</Mono>
        )}
      </span>
    );
  }
  if (subagent.branch !== null) {
    return <Mono className="truncate">{subagent.branch}</Mono>;
  }
  return <span className="text-text-faint">No branch yet</span>;
}

/**
 * Renders one subagent: its state, name, work, start time, pull request and links.
 *
 * @param props - The subagent and the SME that spawned it.
 * @returns The row.
 */
function SubagentRow({ subagent, agent }: { subagent: Subagent; agent: Agent }): ReactElement {
  const { hash } = useLocation();
  const anchor = subagentAnchor(subagent.repo, subagent.name);
  const target = hash === `#${anchor}`;
  const item = useRef<HTMLLIElement>(null);

  useEffect(() => {
    const element = item.current;
    if (target && element !== null && typeof element.scrollIntoView === 'function') {
      element.scrollIntoView({ block: 'center' });
    }
  }, [target]);

  return (
    <li
      ref={item}
      id={anchor}
      aria-label={subagent.name}
      aria-current={target ? 'true' : undefined}
      className={cn(
        'grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-1 py-2 text-sm md:grid-cols-[auto_minmax(0,1fr)_minmax(0,1fr)_auto_auto]',
        target && '-mx-4 bg-accent-soft px-4',
      )}
    >
      <SubagentStateBadge subagent={subagent} />
      <span className="flex min-w-0 flex-col">
        <span className="truncate font-medium text-text">{subagent.name}</span>
        <span className="truncate text-xs text-text-muted">
          Spawned by{' '}
          <Link to={paths.agent(agent.agent_id)} className="text-accent hover:underline">
            {agent.name}
          </Link>{' '}
          in <Mono>{subagent.repo}</Mono>
        </span>
        {subagent.error !== null && (
          <span className="truncate text-xs text-danger" title={subagent.error}>
            {subagent.error}
          </span>
        )}
      </span>
      <WorkingOn subagent={subagent} />
      <span className="flex flex-col text-text-muted">
        <span>
          Started <RelativeTime value={subagent.started_at} />
        </span>
        <Money amount={subagent.spent_usd} className="text-xs" />
      </span>
      <span className="flex flex-wrap items-center gap-2">
        {subagent.pull_request !== null &&
          (subagent.pull_request_url === null ? (
            <Mono>#{subagent.pull_request}</Mono>
          ) : (
            <a
              href={subagent.pull_request_url}
              target="_blank"
              rel="noreferrer"
              className="text-accent hover:underline"
            >
              PR #{subagent.pull_request}
            </a>
          ))}
        {subagent.chats.map((chat) => (
          <ChatLink key={`${chat.thread_id}:${chat.turn_id}`} chat={chat} />
        ))}
      </span>
    </li>
  );
}

/**
 * Renders the subagents an SME spawned, with their counts by state.
 *
 * @param props - The SME.
 * @returns The panel.
 */
export function SubagentsPanel({ agent }: { agent: Agent }): ReactElement {
  const counts = countByState(agent.subagents);
  return (
    <Panel
      title="Subagents"
      className="md:col-span-2 xl:col-span-3"
      actions={
        <span className="text-xs text-text-muted tabular-nums">
          {agent.subagents.length} ({describeCounts(counts)})
        </span>
      }
    >
      {agent.subagents.length === 0 ? (
        <p className="px-4 py-3 text-sm text-text-faint">This agent has spawned no subagent.</p>
      ) : (
        <ul aria-label="Subagents" className="divide-y divide-line px-4">
          {agent.subagents.map((subagent) => (
            <SubagentRow
              key={`${subagent.repo}:${subagent.name}`}
              subagent={subagent}
              agent={agent}
            />
          ))}
        </ul>
      )}
    </Panel>
  );
}
