/**
 * The chat's inspector: who the open turn handed work to, nested as it
 * happened, and the whole tree of experts the assistant can consult. Every
 * node that an agent serves links to that agent.
 */

import { useState, type ReactElement } from 'react';
import { FiChevronRight, FiX } from 'react-icons/fi';
import { Link } from 'react-router-dom';

import type { Agent } from '../../api/agents';
import type { SmeKind, SmeNode, SmeState } from '../../api/chat';
import { paths } from '../../app/paths';
import { KindIcon, StatusDot, type StatusTone } from '../../ui';
import { Badge, Button, cn, Spinner, type BadgeVariant } from '../../vendor/webbpulse-ui/src';
import type { Block, DelegationView, TurnView } from './transcript';

const KIND_LABELS: Readonly<Record<SmeKind, string>> = {
  root: 'Root',
  team: 'Team',
  initiative: 'Initiative',
  project: 'Project',
  area: 'Area',
};

const STATE_BADGES: Readonly<Record<SmeState, { label: string; variant: BadgeVariant } | null>> = {
  active: null,
  paused: { label: 'Paused', variant: 'warning' },
  killed: { label: 'Stopped', variant: 'destructive' },
};

interface StatusLook {
  label: string;
  tone: StatusTone;
}

const DELEGATION_STATUS: Readonly<Record<DelegationView['status'], StatusLook>> = {
  running: { label: 'Working', tone: 'accent' },
  completed: { label: 'Done', tone: 'success' },
  failed: { label: 'Failed', tone: 'danger' },
};

/** Props for {@link DelegationInspector}. */
export interface DelegationInspectorProps {
  /** The turn whose delegations are shown, or null when there is none. */
  turn: TurnView | null;
  /** The expert tree, or null before it is read. */
  tree: SmeNode | null;
  /** Why the tree could not be read, or null. */
  treeError: string | null;
  /** Every agent, to link nodes to the agent serving them. */
  agents: readonly Agent[];
  /** The name the assistant speaks under. */
  assistantName: string;
  /** Closes the inspector. */
  onClose: () => void;
}

/**
 * Finds the agent serving a scope or agent id.
 *
 * @param agents - Every agent.
 * @param id - A scope id or an agent id.
 * @returns The agent's id, or null when none serves it.
 */
function agentFor(agents: readonly Agent[], id: string): string | null {
  const found = agents.find((agent) => agent.agent_id === id || agent.scope_ids.includes(id));
  return found?.agent_id ?? null;
}

/**
 * Lists the delegations made directly from a list of blocks.
 *
 * @param blocks - A turn's or a delegation's blocks.
 * @returns The delegations, in order.
 */
function delegationsIn(blocks: readonly Block[]): readonly DelegationView[] {
  return blocks.flatMap((block) => (block.kind === 'delegation' ? [block.delegation] : []));
}

/** Props for {@link NodeName}. */
interface NodeNameProps {
  name: string;
  agentId: string | null;
}

/**
 * Renders a node's name, as a link to its agent when one serves it.
 *
 * @param props - The name and the agent.
 * @returns The name.
 */
function NodeName({ name, agentId }: NodeNameProps): ReactElement {
  if (agentId === null) {
    return (
      <span className="truncate text-text" title={name}>
        {name}
      </span>
    );
  }
  return (
    <Link
      to={paths.agent(agentId)}
      title={name}
      className="truncate text-text no-underline hover:text-accent hover:underline"
    >
      {name}
    </Link>
  );
}

/** Props for {@link DelegationNode}. */
interface DelegationNodeProps {
  delegation: DelegationView;
  agents: readonly Agent[];
}

/**
 * One delegation and the delegations it made in turn.
 *
 * @param props - The delegation and every agent.
 * @returns The list item.
 */
function DelegationNode({ delegation, agents }: DelegationNodeProps): ReactElement {
  const status = DELEGATION_STATUS[delegation.status];
  const children = delegationsIn(delegation.blocks);
  return (
    <li aria-label={delegation.sme.name} className="flex flex-col gap-1">
      <div className="flex min-w-0 items-center gap-2">
        <KindIcon kind={delegation.sme.kind} />
        <NodeName name={delegation.sme.name} agentId={agentFor(agents, delegation.sme.id)} />
        <span className="ml-auto flex shrink-0 items-center gap-1.5 text-xs text-text-muted">
          <StatusDot tone={status.tone} pulse={delegation.status === 'running'} />
          {status.label}
        </span>
      </div>
      <p className="m-0 line-clamp-2 pl-5.5 text-xs text-text-muted">{delegation.task}</p>
      {children.length === 0 ? null : (
        <ul className="m-0 flex list-none flex-col gap-2 border-l border-line pl-3">
          {children.map((child) => (
            <DelegationNode key={child.delegation_id} delegation={child} agents={agents} />
          ))}
        </ul>
      )}
    </li>
  );
}

/** Props for {@link TurnTree}. */
interface TurnTreeProps {
  turn: TurnView | null;
  agents: readonly Agent[];
  assistantName: string;
}

/**
 * The open turn's delegations under the root.
 *
 * @param props - The turn, every agent and the assistant's name.
 * @returns The section.
 */
function TurnTree({ turn, agents, assistantName }: TurnTreeProps): ReactElement {
  const delegations = turn === null ? [] : delegationsIn(turn.blocks);
  const running = turn !== null && (turn.status === 'running' || turn.status === 'sending');
  return (
    <section aria-label="This turn" className="flex flex-col gap-2">
      <h3 className="m-0 text-2xs font-medium tracking-wide text-text-faint uppercase">
        This turn
      </h3>
      {delegations.length === 0 ? (
        <p className="m-0 text-sm text-text-muted">
          {running
            ? `${assistantName} has not asked anyone yet.`
            : `${assistantName} answered without asking anyone.`}
        </p>
      ) : (
        <div className="flex flex-col gap-2">
          <div className="flex items-center gap-2 text-sm">
            <KindIcon kind="root" />
            <span className="text-text">{assistantName}</span>
            {running ? <StatusDot tone="accent" pulse label="Running" /> : null}
          </div>
          <ul className="m-0 flex list-none flex-col gap-2 border-l border-line pl-3 text-sm">
            {delegations.map((delegation) => (
              <DelegationNode
                key={delegation.delegation_id}
                delegation={delegation}
                agents={agents}
              />
            ))}
          </ul>
        </div>
      )}
    </section>
  );
}

/** Props for {@link ExpertNode}. */
interface ExpertNodeProps {
  node: SmeNode;
  depth: number;
  agents: readonly Agent[];
  assistantName: string;
}

/**
 * One expert and, once expanded, the experts under it.
 *
 * @param props - The node, its depth, every agent and the assistant's name.
 * @returns The tree item.
 */
function ExpertNode({ node, depth, agents, assistantName }: ExpertNodeProps): ReactElement {
  const [open, setOpen] = useState(depth < 2);
  const hasChildren = node.children.length > 0;
  const badge = STATE_BADGES[node.state];
  const name = node.kind === 'root' ? assistantName : node.name;
  return (
    <li
      role="treeitem"
      aria-expanded={hasChildren ? open : undefined}
      aria-label={name}
      data-state={node.state}
      className="list-none"
    >
      <div
        className="flex h-7 min-w-0 items-center gap-1.5 text-sm"
        style={{ paddingInlineStart: `${String(depth * 12)}px` }}
      >
        {hasChildren ? (
          <button
            type="button"
            aria-label={open ? `Collapse ${name}` : `Expand ${name}`}
            className="grid size-4 shrink-0 place-items-center rounded-xs text-text-faint hover:bg-hover hover:text-text"
            onClick={() => {
              setOpen((value) => !value);
            }}
          >
            <FiChevronRight aria-hidden className={cn('size-3', open && 'rotate-90')} />
          </button>
        ) : (
          <span aria-hidden className="size-4 shrink-0" />
        )}
        <KindIcon kind={node.kind} />
        <NodeName name={name} agentId={node.agent_id ?? agentFor(agents, node.id)} />
        <span className="shrink-0 text-2xs text-text-faint">{KIND_LABELS[node.kind]}</span>
        {badge === null ? null : (
          <Badge variant={badge.variant} title={node.state_reason ?? undefined} className="ml-auto">
            {badge.label}
          </Badge>
        )}
      </div>
      {hasChildren && open ? (
        <ul role="group" className="m-0 p-0">
          {node.children.map((child) => (
            <ExpertNode
              key={child.id}
              node={child}
              depth={depth + 1}
              agents={agents}
              assistantName={assistantName}
            />
          ))}
        </ul>
      ) : null}
    </li>
  );
}

/**
 * Renders the inspector.
 *
 * @param props - The turn, the tree, every agent and the close callback.
 * @returns The inspector's content.
 */
export function DelegationInspector({
  turn,
  tree,
  treeError,
  agents,
  assistantName,
  onClose,
}: DelegationInspectorProps): ReactElement {
  return (
    <div className="flex h-full min-h-0 flex-col">
      <header className="flex h-11 shrink-0 items-center gap-2 border-b border-line px-4">
        <h2 className="m-0 text-sm font-medium text-text">Delegation</h2>
        <Button
          variant="ghost"
          size="icon"
          aria-label="Hide inspector"
          className="ml-auto"
          onClick={onClose}
        >
          <FiX aria-hidden />
        </Button>
      </header>
      <div className="flex min-h-0 flex-1 flex-col gap-6 overflow-y-auto p-4">
        <TurnTree turn={turn} agents={agents} assistantName={assistantName} />
        <section aria-label="Experts" className="flex flex-col gap-2">
          <h3 className="m-0 text-2xs font-medium tracking-wide text-text-faint uppercase">
            Experts
          </h3>
          <p className="m-0 text-xs text-text-muted">
            {assistantName} routes work to these experts. Open one to see its activity.
          </p>
          {treeError === null ? null : (
            <p role="alert" className="m-0 text-xs text-danger">
              {treeError}
            </p>
          )}
          {tree === null && treeError === null ? (
            <Spinner size="sm" label="Loading experts" />
          ) : null}
          {tree === null ? null : (
            <ul role="tree" aria-label="Experts" className="m-0 p-0">
              <ExpertNode node={tree} depth={0} agents={agents} assistantName={assistantName} />
            </ul>
          )}
        </section>
      </div>
    </div>
  );
}
