/**
 * The audit screen over an injected API client, so tests can drive it with a fake.
 */

import { useCallback, useEffect, useRef, useState, type FormEvent, type ReactElement } from 'react';

import { Badge, Button, Spinner, type BadgeVariant } from '../../vendor/webbpulse-ui/src';
import type { AuditApi, AuditEntry, AuditFilters, AuditOutcome } from '../../api/audit';
import { formatAt, groupByTurn, outcomeLabel, type TurnGroup } from './format';
import { agentHref, auditHref, NO_FILTERS } from './links';

const OUTCOME_BADGES: Readonly<Record<AuditOutcome, BadgeVariant>> = {
  done: 'success',
  denied: 'warning',
  failed: 'destructive',
  shadowed: 'neutral',
};

/** How many actions one page holds. */
export const PAGE_SIZE = 100;

/** Props for {@link AuditScreen}. */
export interface AuditScreenProps {
  /** The audit API client. */
  api: AuditApi;
  /** The filters to start with, normally read from the URL. */
  initialFilters?: AuditFilters;
  /** Called with the screen's path whenever the filters change, to keep the URL in step. */
  onFiltersChange?: (path: string) => void;
  /** How many actions one page holds. */
  pageSize?: number;
}

/** The loaded pages: every action so far, newest first, and the cursor for more. */
interface Loaded {
  /** The actions read so far. */
  entries: AuditEntry[];
  /** The cursor for the next older page, or null when there is none. */
  nextBefore: number | null;
}

/**
 * Renders one action's row.
 *
 * @param props - The action.
 * @param props.entry - The action.
 * @returns The row.
 */
function EntryRow({ entry }: { entry: AuditEntry }): ReactElement {
  return (
    <tr>
      <td>
        <time dateTime={entry.at}>{formatAt(entry.at)}</time>
      </td>
      <th scope="row">
        <code>{entry.tool}</code>
      </th>
      <td>
        <Badge variant={OUTCOME_BADGES[entry.outcome]}>{outcomeLabel(entry.outcome)}</Badge>
        {entry.writes ? (
          <>
            {' '}
            <Badge variant="outline">write</Badge>
          </>
        ) : null}
        {entry.shadow ? (
          <>
            {' '}
            <Badge variant="outline">shadow</Badge>
          </>
        ) : null}
      </td>
      <td>{entry.issue ?? '—'}</td>
      <td>{entry.target === '' ? '—' : entry.target}</td>
      <td>{entry.detail === '' ? '—' : entry.detail}</td>
    </tr>
  );
}

/**
 * Renders one turn's header row and its actions.
 *
 * @param props - The group and a way to filter to its turn.
 * @param props.group - The turn's actions.
 * @param props.onOnlyTurn - Filters the screen to one turn.
 * @returns The table body for the turn.
 */
function TurnBody({
  group,
  onOnlyTurn,
}: {
  group: TurnGroup;
  onOnlyTurn: (turn: string) => void;
}): ReactElement {
  const label = group.turn === '' ? 'no recorded cause' : `turn ${group.turn}`;
  return (
    <tbody aria-label={`${group.agentId} ${label}`}>
      <tr className="audit-turn">
        <th scope="rowgroup" colSpan={6}>
          <a href={agentHref(group.agentId)}>{group.agentId}</a> · <span>{label}</span> ·{' '}
          <span>
            {group.entries.length} {group.entries.length === 1 ? 'action' : 'actions'}
          </span>
          {group.turn === '' ? null : (
            <>
              {' '}
              <Button
                variant="link"
                size="sm"
                aria-label={`Only turn ${group.turn}`}
                onClick={() => {
                  onOnlyTurn(group.turn);
                }}
              >
                Only this turn
              </Button>
            </>
          )}
        </th>
      </tr>
      {group.entries.map((entry) => (
        <EntryRow key={entry.seq} entry={entry} />
      ))}
    </tbody>
  );
}

/**
 * Renders every agent's recorded actions, newest first and grouped by turn,
 * with filters by agent, issue and turn and a button for older pages.
 *
 * @param props - The API client, the starting filters and the URL callback.
 * @returns The screen.
 */
export function AuditScreen({
  api,
  initialFilters = NO_FILTERS,
  onFiltersChange,
  pageSize = PAGE_SIZE,
}: AuditScreenProps): ReactElement {
  const [filters, setFilters] = useState<AuditFilters>(initialFilters);
  const [draft, setDraft] = useState<AuditFilters>(initialFilters);
  const [loaded, setLoaded] = useState<Loaded | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const request = useRef(0);

  const load = useCallback(
    async (wanted: AuditFilters, before: number | null): Promise<void> => {
      request.current += 1;
      const mine = request.current;
      setLoading(true);
      try {
        const page = await api.listAudit({ ...wanted, before, limit: pageSize });
        if (mine !== request.current) {
          return;
        }
        setLoaded((previous) => ({
          entries:
            before === null || previous === null
              ? page.entries
              : [...previous.entries, ...page.entries],
          nextBefore: page.next_before,
        }));
        setError(null);
      } catch (failure: unknown) {
        if (mine === request.current) {
          setError(failure instanceof Error ? failure.message : 'The audit log could not be read.');
        }
      } finally {
        if (mine === request.current) {
          setLoading(false);
        }
      }
    },
    [api, pageSize],
  );

  useEffect(() => {
    void load(filters, null);
  }, [load, filters]);

  const apply = useCallback(
    (next: AuditFilters): void => {
      setDraft(next);
      setFilters({ ...next });
      setLoaded(null);
      onFiltersChange?.(auditHref(next));
    },
    [onFiltersChange],
  );

  const submit = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault();
    apply({ agent: draft.agent.trim(), issue: draft.issue.trim(), turn: draft.turn.trim() });
  };

  const groups = loaded === null ? [] : groupByTurn(loaded.entries);

  return (
    <section aria-labelledby="audit-heading">
      <h2 id="audit-heading">Audit</h2>
      <p>
        Every tool call each agent made, newest first and grouped by turn: reads, writes, refusals
        and shadowed calls. <code>omnissiah logs --audit</code> prints the same log.
      </p>
      <form className="audit-filters" aria-label="Filter the audit log" onSubmit={submit}>
        {(['agent', 'issue', 'turn'] as const).map((key) => (
          <label key={key}>
            {key === 'agent' ? 'Agent' : key === 'issue' ? 'Issue' : 'Turn'}{' '}
            <input
              name={key}
              value={draft[key]}
              onChange={(event) => {
                setDraft({ ...draft, [key]: event.target.value });
              }}
            />
          </label>
        ))}
        <Button type="submit">Filter</Button>{' '}
        <Button
          variant="outline"
          onClick={() => {
            apply(NO_FILTERS);
          }}
        >
          Clear
        </Button>{' '}
        <Button
          variant="outline"
          onClick={() => {
            setLoaded(null);
            void load(filters, null);
          }}
        >
          Refresh
        </Button>
      </form>
      {error === null ? null : <p role="alert">Could not read the audit log: {error}</p>}
      {loaded === null ? (
        error === null ? (
          <Spinner label="Loading the audit log…" showLabel />
        ) : null
      ) : loaded.entries.length === 0 ? (
        <p>No recorded actions match.</p>
      ) : (
        <table className="audit-table">
          <thead>
            <tr>
              <th scope="col">At</th>
              <th scope="col">Tool</th>
              <th scope="col">Outcome</th>
              <th scope="col">Issue</th>
              <th scope="col">Target</th>
              <th scope="col">Detail</th>
            </tr>
          </thead>
          {groups.map((group) => (
            <TurnBody
              key={group.key}
              group={group}
              onOnlyTurn={(turn) => {
                apply({ ...filters, turn });
              }}
            />
          ))}
        </table>
      )}
      {loaded?.nextBefore === null || loaded === null ? null : (
        <Button
          variant="outline"
          loading={loading}
          onClick={() => {
            void load(filters, loaded.nextBefore);
          }}
        >
          Older
        </Button>
      )}
    </section>
  );
}
