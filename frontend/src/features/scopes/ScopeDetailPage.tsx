/**
 * One scope's page: its description and repositories, the standing directive
 * its SME follows, its autonomy, its opt-in and pause switches, and its
 * budget for the day.
 */

import { useMemo, type ReactElement } from 'react';
import { FiLayers } from 'react-icons/fi';
import { Link, useParams } from 'react-router-dom';

import type { ScopeRow } from '../../api/scopes';
import { paths } from '../../app/paths';
import { useBudgetsQuery } from '../../data/queries';
import { useBreadcrumbs, type Crumb } from '../../shell/shellSlots';
import { AgentStatusBadge, Mono, Money, PageHeader, Panel, ProgressBar } from '../../ui';
import { Button, EmptyState, Switch } from '../../vendor/webbpulse-ui/src';
import { AutonomyControl } from './AutonomyControl';
import { DirectivePanel } from './DirectivePanel';
import { QueryBoundary } from './QueryBoundary';
import { useAutonomyChoice, type AutonomyChoice } from './useAutonomyChoice';
import { useScopeCommands } from './useScopeCommands';
import { pauseBlocker, useScopes, type ScopesState } from './useScopes';

/** Props for {@link BudgetPanel}. */
interface BudgetPanelProps {
  /** The scope. */
  scopeId: string;
}

/**
 * Renders the scope's budget for the day, with a link to its editor.
 *
 * @param props - The scope.
 * @returns The panel.
 */
function BudgetPanel({ scopeId }: BudgetPanelProps): ReactElement {
  const query = useBudgetsQuery();
  const budget = query.data?.scopes.find((row) => row.scope_id === scopeId);
  return (
    <Panel
      title="Budget"
      actions={
        <Button asChild variant="ghost" size="sm">
          <Link to={paths.budgets(scopeId)}>Edit budget</Link>
        </Button>
      }
    >
      <QueryBoundary query={query} noun="budget" rows={2}>
        {() =>
          budget === undefined ? (
            <p className="p-4 text-sm text-text-muted">The budgets do not list this scope yet.</p>
          ) : (
            <div className="flex flex-col gap-3 p-4 text-sm">
              <div className="flex flex-wrap items-baseline gap-x-6 gap-y-1">
                <span>
                  <Money amount={budget.committed_usd} className="text-text" />{' '}
                  <span className="text-text-muted">committed today</span>
                </span>
                <span className="text-text-muted">
                  {budget.daily_budget_usd === null ? (
                    'No budget of its own; only the global ceiling applies.'
                  ) : (
                    <>
                      of <Money amount={budget.daily_budget_usd} className="text-text" /> a day
                    </>
                  )}
                </span>
                {budget.at_cap ? (
                  <span className="text-danger">At its budget: paused until the reset.</span>
                ) : null}
              </div>
              {budget.daily_budget_usd === null ? null : (
                <ProgressBar
                  value={budget.committed_usd}
                  max={budget.daily_budget_usd}
                  label={`${scopeId} budget used`}
                />
              )}
            </div>
          )
        }
      </QueryBoundary>
    </Panel>
  );
}

/** Props for {@link ScopeDetail}. */
interface ScopeDetailProps {
  /** The scope, with in-flight edits applied. */
  scope: ScopeRow;
  /** The scopes state. */
  state: ScopesState;
  /** Sets the scope's autonomy, asking first for act. */
  choose: AutonomyChoice['choose'];
}

/**
 * Renders a loaded scope.
 *
 * @param props - The scope, the state and the autonomy chooser.
 * @returns The panels.
 */
function ScopeDetail({ scope, state, choose }: ScopeDetailProps): ReactElement {
  const busy = state.pending.has(scope.scope_id);
  const blocker = pauseBlocker(scope);
  return (
    <div className="flex flex-col gap-6">
      <Panel title="Overview">
        <dl className="grid grid-cols-[max-content_1fr] gap-x-6 gap-y-2 p-4 text-sm">
          <dt className="text-text-muted">Description</dt>
          <dd>{scope.description === '' ? 'No description.' : scope.description}</dd>
          <dt className="text-text-muted">Tracker</dt>
          <dd>
            <Link to={paths.scopes({ tracker: scope.tracker })} className="hover:underline">
              {scope.tracker}
            </Link>
          </dd>
          <dt className="text-text-muted">Repositories</dt>
          <dd>
            {scope.repos.length === 0 ? (
              'None'
            ) : (
              <ul className="flex flex-col gap-0.5">
                {scope.repos.map((repo) => (
                  <li key={repo}>
                    <Mono>{repo}</Mono>
                  </li>
                ))}
              </ul>
            )}
          </dd>
          <dt className="text-text-muted">SME</dt>
          <dd className="flex items-center gap-2">
            {scope.agent_id === null ? (
              'No SME yet; omnissiah up creates it.'
            ) : (
              <>
                <Link to={paths.agent(scope.agent_id)} className="hover:underline">
                  <Mono>{scope.agent_id}</Mono>
                </Link>
                {scope.sme_status === null ? null : <AgentStatusBadge status={scope.sme_status} />}
              </>
            )}
          </dd>
        </dl>
      </Panel>
      <DirectivePanel scopeId={scope.scope_id} />
      <Panel title="Autonomy">
        <div className="p-4">
          <AutonomyControl
            scope={scope}
            busy={busy}
            onChoose={(level) => {
              choose(scope, level);
            }}
          />
        </div>
      </Panel>
      <Panel title="Controls">
        <div className="flex flex-col gap-4 p-4 text-sm">
          <div className="flex items-center justify-between gap-4">
            <div>
              <p className="text-text">Enabled</p>
              <p className="text-text-muted">
                An opted-out scope gets no SME turns and its budget is not enforced.
              </p>
            </div>
            <Switch
              aria-label={`Enable ${scope.scope_id}`}
              checked={scope.enabled}
              disabled={busy}
              onCheckedChange={(checked) => {
                void state.setEnabled(scope.scope_id, checked);
              }}
            />
          </div>
          <div className="flex items-center justify-between gap-4">
            <div>
              <p className="text-text">Paused</p>
              <p className="text-text-muted">
                {blocker ?? 'A paused SME takes no new work until it is resumed.'}
              </p>
            </div>
            <Switch
              aria-label={`Pause ${scope.scope_id}`}
              checked={scope.paused}
              disabled={busy || blocker !== null}
              onCheckedChange={(checked) => {
                void state.setPaused(scope.scope_id, checked);
              }}
            />
          </div>
        </div>
      </Panel>
      <BudgetPanel scopeId={scope.scope_id} />
    </div>
  );
}

/**
 * Renders one scope's page.
 *
 * @returns The page.
 */
export default function ScopeDetailPage(): ReactElement {
  const { scopeId = '' } = useParams();
  const state = useScopes();
  const autonomy = useAutonomyChoice(state.setAutonomy);
  const scope = state.listing?.scopes.find((row) => row.scope_id === scopeId);
  const crumbs = useMemo((): readonly Crumb[] => [{ label: scopeId }], [scopeId]);
  useBreadcrumbs(crumbs);
  const commandScopes = useMemo(() => (scope === undefined ? [] : [scope]), [scope]);
  useScopeCommands(commandScopes, state.setEnabled, state.setPaused, autonomy.choose);

  return (
    <div className="mx-auto flex max-w-(--measure) flex-col gap-6 p-6">
      <PageHeader
        title={scopeId}
        description={
          <Link to={paths.scopes()} className="hover:underline">
            All scopes
          </Link>
        }
      />
      <QueryBoundary query={state.query} noun="scope">
        {() =>
          scope === undefined ? (
            <EmptyState
              className="my-8"
              icon={<FiLayers className="size-5" />}
              title="No such scope"
              message={`The manifest has no scope called ${scopeId}.`}
              action={
                <Button asChild variant="outline" size="sm">
                  <Link to={paths.scopes()}>All scopes</Link>
                </Button>
              }
            />
          ) : (
            <ScopeDetail scope={scope} state={state} choose={autonomy.choose} />
          )
        }
      </QueryBoundary>
      {autonomy.dialog}
    </div>
  );
}
