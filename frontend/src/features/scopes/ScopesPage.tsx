/**
 * The scopes page: every manifest scope with its tracker, SME, autonomy, and
 * opt-in and pause switches, editable through the same local config service
 * the CLI uses.
 */

import { useMemo, type ReactElement } from 'react';
import { FiLayers, FiSearch } from 'react-icons/fi';
import { Link, useSearchParams } from 'react-router-dom';

import type { ScopeListing, ScopeRow } from '../../api/scopes';
import { paths } from '../../app/paths';
import { AgentStatusBadge, AutonomyMeter, FilterBar, FilterChip, Mono, PageHeader } from '../../ui';
import {
  Button,
  EmptyState,
  Input,
  Switch,
  Table,
  type TableColumn,
} from '../../vendor/webbpulse-ui/src';
import { AUTONOMY_DESCRIPTIONS } from './autonomy';
import { QueryBoundary } from './QueryBoundary';
import { useAutonomyChoice } from './useAutonomyChoice';
import { useScopeCommands } from './useScopeCommands';
import { pauseBlocker, useScopes, type ScopesState } from './useScopes';

/**
 * Whether a scope matches the free-text search.
 *
 * @param scope - The scope.
 * @param search - The lower-cased search, or empty for every scope.
 * @returns True when it matches.
 */
function matches(scope: ScopeRow, search: string): boolean {
  if (search === '') {
    return true;
  }
  const haystack = [scope.scope_id, scope.description, scope.tracker, ...scope.repos];
  return haystack.some((text) => text.toLowerCase().includes(search));
}

/**
 * Builds the table's columns.
 *
 * @param state - The scopes state, for the switches.
 * @returns The columns.
 */
function scopeColumns(state: ScopesState): readonly TableColumn<ScopeRow>[] {
  return [
    {
      key: 'scope',
      header: 'Scope',
      sortable: true,
      sortValue: (scope) => scope.scope_id,
      cell: (scope) => (
        <div className="flex min-w-0 flex-col">
          <Link
            to={paths.scope(scope.scope_id)}
            className="font-mono text-sm text-text hover:underline"
          >
            {scope.scope_id}
          </Link>
          {scope.description === '' ? null : (
            <span className="truncate text-xs text-text-muted">{scope.description}</span>
          )}
        </div>
      ),
    },
    {
      key: 'tracker',
      header: 'Tracker',
      sortable: true,
      sortValue: (scope) => scope.tracker,
      cell: (scope) => (
        <Link
          to={paths.scopes({ tracker: scope.tracker })}
          className="text-sm text-text-muted hover:text-text"
        >
          {scope.tracker}
        </Link>
      ),
    },
    {
      key: 'agent',
      header: 'SME',
      cell: (scope) =>
        scope.agent_id === null ? (
          <span className="text-sm text-text-faint">No SME yet</span>
        ) : (
          <div className="flex items-center gap-2">
            <Link to={paths.agent(scope.agent_id)} className="text-sm hover:underline">
              <Mono>{scope.agent_id}</Mono>
            </Link>
            {scope.sme_status === null ? null : <AgentStatusBadge status={scope.sme_status} />}
          </div>
        ),
    },
    {
      key: 'autonomy',
      header: 'Autonomy',
      cell: (scope) => (
        <div className="flex items-center gap-2 text-sm">
          <AutonomyMeter level={scope.autonomy} />
          {scope.source === 'override' ? (
            <s
              className="text-xs text-text-faint"
              title={`The manifest sets ${scope.manifest_autonomy}`}
            >
              {scope.manifest_autonomy}
            </s>
          ) : null}
        </div>
      ),
    },
    {
      key: 'enabled',
      header: 'Enabled',
      cell: (scope) => (
        <Switch
          aria-label={`Enable ${scope.scope_id}`}
          checked={scope.enabled}
          disabled={state.pending.has(scope.scope_id)}
          onCheckedChange={(checked) => {
            void state.setEnabled(scope.scope_id, checked);
          }}
        />
      ),
    },
    {
      key: 'paused',
      header: 'Paused',
      cell: (scope) => {
        const blocker = pauseBlocker(scope);
        return (
          <span title={blocker ?? undefined}>
            <Switch
              aria-label={`Pause ${scope.scope_id}`}
              checked={scope.paused}
              disabled={blocker !== null || state.pending.has(scope.scope_id)}
              onCheckedChange={(checked) => {
                void state.setPaused(scope.scope_id, checked);
              }}
            />
          </span>
        );
      },
    },
  ];
}

/** Props for {@link ScopesList}. */
interface ScopesListProps {
  /** The listing with in-flight edits applied. */
  listing: ScopeListing;
  /** The scopes state. */
  state: ScopesState;
  /** The tracker filter, or empty. */
  tracker: string;
  /** The free-text search, or empty. */
  search: string;
  /** Clears every filter. */
  onClearFilters: () => void;
}

/**
 * Renders the loaded scopes.
 *
 * @param props - The listing, the state and the filters.
 * @returns The table and the ad hoc SME's note.
 */
function ScopesList({
  listing,
  state,
  tracker,
  search,
  onClearFilters,
}: ScopesListProps): ReactElement {
  const columns = scopeColumns(state);
  const needle = search.trim().toLowerCase();
  const rows = listing.scopes.filter(
    (scope) => (tracker === '' || scope.tracker === tracker) && matches(scope, needle),
  );
  if (listing.scopes.length === 0) {
    return (
      <EmptyState
        className="my-8"
        icon={<FiLayers className="size-5" />}
        title="No scopes"
        message="Scopes come from the manifest file; add one there and it shows here."
        action={
          <Button
            variant="outline"
            size="sm"
            onClick={() => {
              void state.query.refetch();
            }}
          >
            Check again
          </Button>
        }
      />
    );
  }
  return (
    <div className="flex flex-col gap-4">
      <Table
        label="Scopes"
        columns={columns}
        rows={rows}
        rowKey={(scope) => scope.scope_id}
        emptyState={
          <EmptyState
            icon={<FiSearch className="size-5" />}
            message="No scope matches these filters."
            action={
              <Button variant="outline" size="sm" onClick={onClearFilters}>
                Clear filters
              </Button>
            }
          />
        }
      />
      <p className="text-sm text-text-muted">
        The ad hoc SME answers summonses outside every enabled scope, at{' '}
        <span className="text-text">{listing.adhoc.autonomy}</span>.{' '}
        {AUTONOMY_DESCRIPTIONS[listing.adhoc.autonomy]}
      </p>
    </div>
  );
}

/**
 * Renders the scopes page.
 *
 * @returns The page.
 */
export default function ScopesPage(): ReactElement {
  const state = useScopes();
  const [params, setParams] = useSearchParams();
  const tracker = params.get('tracker') ?? '';
  const search = params.get('q') ?? '';
  const autonomy = useAutonomyChoice(state.setAutonomy);
  const scopes = useMemo(() => state.listing?.scopes ?? [], [state.listing]);
  useScopeCommands(scopes, state.setEnabled, state.setPaused, autonomy.choose);

  /**
   * Replaces the filters in the URL.
   *
   * @param next - The tracker and search to keep.
   */
  function filter(next: { tracker: string; q: string }): void {
    const url = new URL(paths.scopes(next), window.location.origin);
    setParams(url.searchParams, { replace: true });
  }

  return (
    <div className="mx-auto flex max-w-(--measure) flex-col gap-6 p-6">
      <PageHeader
        title="Scopes"
        description="Opt scopes in or out, pause their SMEs and open one to change its autonomy. Changes write the same config omnissiah scopes reads."
      />
      <FilterBar label="Filter scopes" className="rounded-md border border-line px-3">
        <Input
          type="search"
          aria-label="Search scopes"
          placeholder="Search scopes"
          value={search}
          className="h-7 max-w-64"
          onChange={(event) => {
            filter({ tracker, q: event.target.value });
          }}
        />
        {tracker === '' ? null : (
          <FilterChip
            name="Tracker"
            value={tracker}
            onRemove={() => {
              filter({ tracker: '', q: search });
            }}
          />
        )}
      </FilterBar>
      <QueryBoundary query={state.query} noun="scopes">
        {() =>
          state.listing === null ? null : (
            <ScopesList
              listing={state.listing}
              state={state}
              tracker={tracker}
              search={search}
              onClearFilters={() => {
                filter({ tracker: '', q: '' });
              }}
            />
          )
        }
      </QueryBoundary>
      {autonomy.dialog}
    </div>
  );
}
