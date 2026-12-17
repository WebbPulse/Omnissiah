/**
 * One agent's page: its state and lease, queue, spend and scopes, its recorded activity,
 * and pause, resume and wake from the header, the palette and the keyboard.
 */

import { useMemo, useState, type ReactElement } from 'react';
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom';

import { paths, type ActivityQuery, type AgentTab } from '../../app/paths';
import type { Agent } from '../../api/agents';
import { describeError } from '../../data/apiQuery';
import { useAgentsQuery, useSpendQuery } from '../../data/queries';
import { useBreadcrumbs } from '../../shell/shellSlots';
import { useShortcut } from '../../shell/shortcuts/context';
import { AgentStatusBadge, Mono, PageHeader, PageSkeleton } from '../../ui';
import { Button, EmptyState, LoadError, Tabs } from '../../vendor/webbpulse-ui/src';
import { AuditLog } from '../audit/AuditLog';
import { activitySearch, parseActivityQuery, patchActivity } from '../audit/format';
import { AgentCards } from './AgentCards';
import { kindLabel, runningSubagents } from './format';
import { StaleNotice } from './StaleNotice';
import { canPause, canWake, useAgentActions } from './useAgentActions';
import { useAgentCommands } from './useAgentCommands';
import { useNow } from './useNow';
import { WakeDialog } from './WakeDialog';

const TABS = [
  { value: 'overview', label: 'Overview' },
  { value: 'activity', label: 'Activity' },
] as const;

const NO_AGENTS: readonly Agent[] = [];

/**
 * Renders the agent named in the URL.
 *
 * @returns The page.
 */
export default function AgentDetailPage(): ReactElement {
  const { agentId = '' } = useParams();
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const tab: AgentTab = params.get('tab') === 'activity' ? 'activity' : 'overview';

  const query = useAgentsQuery();
  const spend = useSpendQuery({ enabled: tab === 'overview' });
  const actions = useAgentActions(query);
  const agent = actions.agents.find((item) => item.agent_id === agentId) ?? null;
  const [waking, setWaking] = useState<Agent | null>(null);
  const now = useNow(agent !== null && agent.lease_holder !== null);
  const busy = agent !== null && actions.busy.has(agent.agent_id);

  const name = agent?.name ?? agentId;
  const crumbs = useMemo(() => [{ label: name }], [name]);
  useBreadcrumbs(crumbs);
  const commandAgents = useMemo(() => (agent === null ? NO_AGENTS : [agent]), [agent]);
  useAgentCommands(commandAgents, actions, setWaking);

  const togglePause = (target: Agent): void => {
    if (canPause(target)) {
      void actions.pause(target);
    } else if (target.status === 'paused') {
      void actions.resume(target);
    }
  };

  useShortcut(
    'p',
    () => {
      if (agent !== null) {
        togglePause(agent);
      }
    },
    { label: 'Pause or resume this agent', scope: 'Agents', enabled: agent !== null },
  );
  useShortcut(
    'w',
    () => {
      if (agent !== null && canWake(agent)) {
        setWaking(agent);
      }
    },
    { label: 'Wake this agent', scope: 'Agents', enabled: agent !== null },
  );

  const activityQuery: ActivityQuery = { ...parseActivityQuery(params), agent: agentId };
  const onActivityChange = (next: ActivityQuery): void => {
    const search = activitySearch(patchActivity(next, { agent: null }), { tab: 'activity' });
    void navigate(`${paths.agent(agentId)}${search}`);
  };

  if (query.data === null && query.isLoading) {
    return <PageSkeleton rows={6} label="Loading the agent" />;
  }
  if (query.data === null) {
    return (
      <div className="p-6">
        <LoadError
          message={describeError(query.error, 'Could not load the agent.')}
          onRetry={() => {
            void query.refetch();
          }}
          retrying={query.isFetching}
        />
      </div>
    );
  }
  if (agent === null) {
    return (
      <div className="p-6">
        <EmptyState
          title="Agent not found"
          message={`No agent has the ID ${agentId}.`}
          action={
            <Button asChild variant="outline" size="sm">
              <Link to={paths.agents()}>View every agent</Link>
            </Button>
          }
        />
      </div>
    );
  }

  return (
    <div className="flex h-full min-h-0 flex-col">
      <PageHeader
        title={agent.name}
        description={
          <span className="inline-flex flex-wrap items-center gap-2">
            <Mono>{agent.agent_id}</Mono>
            <span>{kindLabel(agent.kind)}</span>
            <AgentStatusBadge status={agent.status} runningSubagents={runningSubagents(agent)} />
            <span>
              {agent.subagents.length} {agent.subagents.length === 1 ? 'subagent' : 'subagents'}
            </span>
          </span>
        }
        actions={
          <>
            {agent.status === 'paused' ? (
              <Button
                variant="outline"
                size="sm"
                loading={busy}
                onClick={() => {
                  void actions.resume(agent);
                }}
              >
                Resume
              </Button>
            ) : (
              <Button
                variant="outline"
                size="sm"
                loading={busy}
                disabled={!canPause(agent)}
                onClick={() => {
                  void actions.pause(agent);
                }}
              >
                Pause
              </Button>
            )}
            <Button
              variant="primary"
              size="sm"
              disabled={!canWake(agent)}
              onClick={() => {
                setWaking(agent);
              }}
            >
              Wake
            </Button>
          </>
        }
      />
      <div className="border-b border-line px-6 [&_.wp-tabs-list]:overflow-visible [&_.wp-tabs-list]:border-b-0">
        <Tabs
          listOnly
          label="Agent sections"
          tabs={TABS}
          value={tab}
          onValueChange={(value) => {
            void navigate(paths.agent(agentId, value));
          }}
        />
      </div>
      {query.error !== null && <StaleNotice what="the agent" at={query.lastUpdatedAt} />}
      <div className="flex min-h-0 flex-1 flex-col overflow-auto">
        {tab === 'overview' ? (
          <AgentCards agent={agent} spend={spend.data} now={now} />
        ) : (
          <AuditLog query={activityQuery} onQueryChange={onActivityChange} agentLocked />
        )}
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
