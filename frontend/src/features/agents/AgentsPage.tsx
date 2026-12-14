/**
 * The agents page: every SME as a tree of the hierarchy or a sortable table, filtered
 * by the query string, with pause, resume and wake from the keyboard and the palette.
 */

import {
  useCallback,
  useMemo,
  useState,
  type FocusEvent,
  type KeyboardEvent,
  type ReactElement,
} from 'react';
import { Link, Navigate, useLocation, useNavigate, useSearchParams } from 'react-router-dom';

import { paths, type AgentsView } from '../../app/paths';
import type { Agent, Subagent } from '../../api/agents';
import type { AuditEntry } from '../../api/audit';
import { describeError } from '../../data/apiQuery';
import { useAgentsQuery, useLatestAuditQuery, useTreeQuery } from '../../data/queries';
import { useBreadcrumbs } from '../../shell/shellSlots';
import { useShortcut } from '../../shell/shortcuts/context';
import { FilterBar, PageHeader } from '../../ui';
import {
  Button,
  EmptyState,
  Input,
  LoadError,
  Select,
  SkeletonRows,
  Tabs,
} from '../../vendor/webbpulse-ui/src';
import { AgentsTable } from './AgentsTable';
import { agentFromHash, kindLabel, statusLabel, swarmStateLabel } from './format';
import { SmeTree } from './SmeTree';
import { StaleNotice } from './StaleNotice';
import { SwarmSummary } from './Subagents';
import { buildTreeRows, isFiltering, listRows, SUBAGENT_KIND, type AgentFilters } from './tree';
import { canPause, canWake, useAgentActions } from './useAgentActions';
import { useAgentCommands } from './useAgentCommands';
import { useNow } from './useNow';
import { WakeDialog } from './WakeDialog';

const ANY = 'any';

const STATUSES = ['running', 'dormant', 'paused', 'retired'] as const;

const SUBAGENT_STATES = ['queued', 'finished', 'failed'] as const;

const KINDS = ['workspace', 'team', 'initiative', 'project', 'adhoc'] as const;

const VIEW_TABS = [
  { value: 'tree', label: 'Tree' },
  { value: 'table', label: 'Table' },
] as const;

const STATUS_OPTIONS = [
  { value: ANY, label: 'Any status' },
  ...STATUSES.map((status) => ({ value: status, label: statusLabel(status) })),
  ...SUBAGENT_STATES.map((state) => ({ value: state, label: swarmStateLabel(state) })),
];

const KIND_OPTIONS = [
  { value: ANY, label: 'Any kind' },
  ...KINDS.map((kind) => ({ value: kind, label: kindLabel(kind) })),
  { value: SUBAGENT_KIND, label: 'Subagent' },
];

const CRUMBS = [{ label: 'Agents' }];

const LINKS = 'a[data-agent-id], a[data-subagent-key]';

const STEPS: Readonly<Record<string, number>> = { j: 1, ArrowDown: 1, k: -1, ArrowUp: -1 };

/**
 * Reads one of a fixed set of values from the query string.
 *
 * @param value - The raw value.
 * @param allowed - The values allowed.
 * @returns The value, or null when missing or unknown.
 */
function oneOf(value: string | null, allowed: readonly string[]): string | null {
  return value !== null && allowed.includes(value) ? value : null;
}

/**
 * Renders the agents page, sending older `#agent-<id>` links to the agent's page.
 *
 * @returns The page.
 */
export default function AgentsPage(): ReactElement {
  const { hash } = useLocation();
  const legacy = agentFromHash(hash);
  if (legacy !== null) {
    return <Navigate replace to={paths.agent(legacy)} />;
  }
  return <AgentsScreen />;
}

/**
 * Renders the agents in the chosen view with its filters, loading, empty and error states.
 *
 * @returns The screen.
 */
function AgentsScreen(): ReactElement {
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const view: AgentsView = params.get('view') === 'table' ? 'table' : 'tree';
  const filters: AgentFilters = {
    status: oneOf(params.get('status'), [...STATUSES, ...SUBAGENT_STATES]),
    kind: oneOf(params.get('kind'), [...KINDS, SUBAGENT_KIND]),
    q: params.get('q') ?? '',
  };

  const query = useAgentsQuery();
  const tree = useTreeQuery({ enabled: view === 'tree' });
  const latestQuery = useLatestAuditQuery({ enabled: view === 'table' });
  const actions = useAgentActions(query);
  const { agents, busy } = actions;
  const [focusedKey, setFocusedKey] = useState<string | null>(null);
  const [focusedAgentId, setFocusedAgentId] = useState<string | null>(null);
  const [waking, setWaking] = useState<Agent | null>(null);
  const now = useNow(agents.some((agent) => agent.lease_holder !== null));

  useBreadcrumbs(CRUMBS);
  useAgentCommands(agents, actions, setWaking);

  const latest = useMemo(() => {
    const map = new Map<string, AuditEntry>();
    for (const entry of latestQuery.data?.entries ?? []) {
      map.set(entry.agent_id, entry);
    }
    return map;
  }, [latestQuery.data]);

  const focused = agents.find((agent) => agent.agent_id === focusedAgentId) ?? null;

  useShortcut(
    'p',
    () => {
      if (focused === null) {
        return;
      }
      if (canPause(focused)) {
        void actions.pause(focused);
      } else if (focused.status === 'paused') {
        void actions.resume(focused);
      }
    },
    { label: 'Pause or resume the focused agent', scope: 'Agents', enabled: focused !== null },
  );
  useShortcut(
    'w',
    () => {
      if (focused !== null && canWake(focused)) {
        setWaking(focused);
      }
    },
    { label: 'Wake the focused agent', scope: 'Agents', enabled: focused !== null },
  );

  const update = (next: Partial<AgentFilters> & { view?: AgentsView }): void => {
    const merged = { ...filters, view, ...next };
    void navigate(
      paths.agents({
        view: merged.view,
        ...(merged.status ? { status: merged.status } : {}),
        ...(merged.kind ? { kind: merged.kind } : {}),
        ...(merged.q ? { q: merged.q } : {}),
      }),
      { replace: true },
    );
  };

  const open = useCallback(
    (agent: Agent) => {
      void navigate(paths.agent(agent.agent_id));
    },
    [navigate],
  );

  const openSubagent = useCallback(
    (agent: Agent, subagent: Subagent) => {
      void navigate(paths.subagent(agent.agent_id, subagent.repo, subagent.name));
    },
    [navigate],
  );

  const onFocus = (event: FocusEvent<HTMLDivElement>): void => {
    const target = event.target.closest('[data-agent-id]');
    setFocusedAgentId(target?.getAttribute('data-agent-id') ?? null);
  };

  const onBlur = (event: FocusEvent<HTMLDivElement>): void => {
    const next = event.relatedTarget;
    if (!(next instanceof Node) || !event.currentTarget.contains(next)) {
      setFocusedAgentId(null);
    }
  };

  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>): void => {
    if (event.key === 'Escape' && event.target instanceof HTMLElement) {
      event.target.blur();
      setFocusedAgentId(null);
      return;
    }
    if (view !== 'table' || event.metaKey || event.ctrlKey || event.altKey) {
      return;
    }
    const step = STEPS[event.key];
    if (step === undefined) {
      return;
    }
    const links = [...event.currentTarget.querySelectorAll<HTMLElement>(LINKS)];
    const index = links.findIndex((link) => link === document.activeElement);
    const next = links[Math.min(Math.max(index + step, 0), links.length - 1)];
    if (next !== undefined) {
      event.preventDefault();
      next.focus();
    }
  };

  const filtering = isFiltering(filters);
  const clear = (
    <Button
      variant="outline"
      size="sm"
      onClick={() => {
        update({ status: null, kind: null, q: '' });
      }}
    >
      Clear filters
    </Button>
  );
  const noMatch = (
    <EmptyState
      title="No matching agents"
      message="No agent matches these filters."
      action={clear}
    />
  );

  let body: ReactElement;
  if (query.data === null && query.isLoading) {
    body = <SkeletonRows count={6} label="Loading agents" />;
  } else if (query.data === null) {
    body = (
      <LoadError
        message={describeError(query.error, 'Could not load the agents.')}
        onRetry={() => {
          void query.refetch();
        }}
        retrying={query.isFetching}
      />
    );
  } else if (agents.length === 0) {
    body = (
      <EmptyState
        title="No agents yet"
        message="An agent appears here once a scope it serves is configured."
        action={
          <Button asChild variant="outline" size="sm">
            <Link to={paths.scopes()}>View scopes</Link>
          </Button>
        }
      />
    );
  } else if (view === 'table') {
    body = (
      <AgentsTable
        rows={listRows(agents, filters)}
        latest={latest}
        now={now}
        emptyState={noMatch}
      />
    );
  } else {
    const rows = buildTreeRows(tree.data, agents, filters);
    body = (
      <>
        {tree.data === null && tree.error !== null && (
          <p role="status" className="px-6 py-2 text-xs text-text-muted">
            The hierarchy could not be loaded, so the agents are listed flat.
          </p>
        )}
        {rows.length === 0 ? (
          noMatch
        ) : (
          <SmeTree
            rows={rows}
            focusedKey={focusedKey}
            onFocusKey={setFocusedKey}
            onOpen={open}
            onOpenSubagent={openSubagent}
            now={now}
            busy={busy}
          />
        )}
      </>
    );
  }

  return (
    <div className="flex h-full min-h-0 flex-col">
      <PageHeader
        title="Agents"
        description={
          <span className="flex flex-col gap-1.5">
            <span>Every SME, the subagents it spawned, and what it has spent today.</span>
            {query.data !== null && <SwarmSummary swarm={query.data.swarm} />}
          </span>
        }
        actions={
          <Tabs
            listOnly
            label="View"
            tabs={VIEW_TABS}
            value={view}
            onValueChange={(value) => {
              update({ view: value });
            }}
          />
        }
      />
      <FilterBar label="Filter agents" end={filtering ? clear : undefined}>
        <Input
          type="search"
          aria-label="Search agents"
          placeholder="Search by name, ID, scope, issue or branch"
          value={filters.q}
          onChange={(event) => {
            update({ q: event.target.value });
          }}
          className="h-7 w-64"
        />
        <Select
          aria-label="Status"
          options={STATUS_OPTIONS}
          value={filters.status ?? ANY}
          onValueChange={(value) => {
            update({ status: value === ANY ? null : value });
          }}
          className="h-7 w-36"
        />
        <Select
          aria-label="Kind"
          options={KIND_OPTIONS}
          value={filters.kind ?? ANY}
          onValueChange={(value) => {
            update({ kind: value === ANY ? null : value });
          }}
          className="h-7 w-36"
        />
      </FilterBar>
      {query.data !== null && query.error !== null && (
        <StaleNotice what="the agents" at={query.lastUpdatedAt} />
      )}
      <div
        className="min-h-0 flex-1 overflow-auto"
        onFocus={onFocus}
        onBlur={onBlur}
        onKeyDown={onKeyDown}
      >
        {body}
      </div>
      <WakeDialog
        agent={waking}
        onClose={() => {
          setWaking(null);
        }}
        onWake={actions.wake}
      />
    </div>
  );
}
