/**
 * The activity log: recorded actions for a set of filters, with filter chips, older
 * pages, a pill for entries newer than those shown and a drawer for one entry.
 */

import type { FormEvent, KeyboardEvent, ReactElement } from 'react';

import type { ActivityQuery } from '../../app/paths';
import { OUTCOMES, type AuditEntry } from '../../api/audit';
import { describeError } from '../../data/apiQuery';
import { useLatestAuditQuery } from '../../data/queries';
import { FilterBar, FilterChip } from '../../ui';
import {
  Button,
  EmptyState,
  Input,
  LoadError,
  Select,
  SkeletonRows,
} from '../../vendor/webbpulse-ui/src';
import { StaleNotice } from '../agents/StaleNotice';
import { AuditEntryDrawer } from './AuditEntryDrawer';
import { AuditTable } from './AuditTable';
import { matchesOutcome, outcomeLabel, patchActivity, type ActivityPatch } from './format';
import { useAuditPages } from './useAuditPages';

/** Props for {@link AuditLog}. */
export interface AuditLogProps {
  /** The filters, as the URL carries them. */
  query: ActivityQuery;
  /** Moves to new filters. */
  onQueryChange: (query: ActivityQuery) => void;
  /** Whether the agent filter is fixed, as on an agent's page. */
  agentLocked?: boolean;
}

const ANY = 'any';

const OUTCOME_OPTIONS = [
  { value: ANY, label: 'Any outcome' },
  ...OUTCOMES.map((outcome) => ({ value: outcome, label: outcomeLabel(outcome) })),
];

const STEPS: Readonly<Record<string, number>> = { j: 1, ArrowDown: 1, k: -1, ArrowUp: -1 };

/**
 * Says whether a recorded action falls inside the filters.
 *
 * @param entry - The action.
 * @param query - The filters.
 * @returns True when the log would list it.
 */
function inFilters(entry: AuditEntry, query: ActivityQuery): boolean {
  return (
    (query.agent === undefined || entry.agent_id === query.agent) &&
    (query.issue === undefined || entry.issue === query.issue) &&
    (query.turn === undefined || entry.turn === query.turn)
  );
}

/**
 * Reads a text field from a submitted form.
 *
 * @param data - The form data.
 * @param name - The field.
 * @returns The trimmed value, or null when empty.
 */
function field(data: FormData, name: string): string | null {
  const value = data.get(name);
  return typeof value === 'string' && value.trim() !== '' ? value.trim() : null;
}

/**
 * Renders the activity log for a set of filters.
 *
 * @param props - The filters and how to change them.
 * @returns The log.
 */
export function AuditLog({
  query,
  onQueryChange,
  agentLocked = false,
}: AuditLogProps): ReactElement {
  const pages = useAuditPages(
    { agent: query.agent ?? '', issue: query.issue ?? '', turn: query.turn ?? '' },
    query.before ?? null,
  );
  const latest = useLatestAuditQuery({ enabled: query.before === undefined });

  const change = (patch: ActivityPatch): void => {
    onQueryChange(patchActivity(query, patch));
  };
  const filter = (patch: ActivityPatch): void => {
    change({ ...patch, before: null, entry: null });
  };

  const newest = pages.entries[0]?.seq ?? 0;
  const hasNewer =
    query.before === undefined &&
    pages.loadedAt !== null &&
    (latest.data?.entries ?? []).some((item) => item.seq > newest && inFilters(item, query));
  const shown = pages.entries.filter((entry) => matchesOutcome(entry, query));
  const loaded = pages.entries.length;
  const noun = loaded === 1 ? 'entry' : 'entries';
  const summary = `Showing ${String(shown.length)} of ${String(loaded)} loaded ${noun}`;
  const filtering =
    (!agentLocked && query.agent !== undefined) ||
    query.issue !== undefined ||
    query.turn !== undefined ||
    query.outcome !== undefined ||
    query.before !== undefined;

  const clearPatch: ActivityPatch = {
    issue: null,
    turn: null,
    outcome: null,
    before: null,
    entry: null,
  };
  if (!agentLocked) {
    clearPatch.agent = null;
  }
  const clear = (
    <Button
      variant="outline"
      size="sm"
      onClick={() => {
        change(clearPatch);
      }}
    >
      Clear filters
    </Button>
  );

  const submit = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    const patch: ActivityPatch = { issue: field(data, 'issue'), turn: field(data, 'turn') };
    if (!agentLocked) {
      patch.agent = field(data, 'agent');
    }
    filter(patch);
  };

  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>): void => {
    if (event.metaKey || event.ctrlKey || event.altKey) {
      return;
    }
    const step = STEPS[event.key];
    if (step === undefined || !(event.target instanceof HTMLButtonElement)) {
      return;
    }
    const buttons = [...event.currentTarget.querySelectorAll<HTMLElement>('button[data-entry]')];
    const index = buttons.findIndex((button) => button === document.activeElement);
    if (index < 0) {
      return;
    }
    const next = buttons[Math.min(Math.max(index + step, 0), buttons.length - 1)];
    if (next !== undefined) {
      event.preventDefault();
      next.focus();
    }
  };

  let body: ReactElement;
  if (pages.isLoading) {
    body = (
      <div className="px-6 py-3">
        <SkeletonRows count={8} label="Loading activity" />
      </div>
    );
  } else if (pages.loadedAt === null) {
    body = (
      <LoadError
        className="mx-6 my-4"
        message={describeError(pages.error, 'Could not load the activity.')}
        onRetry={pages.reload}
      />
    );
  } else if (shown.length === 0 && !pages.hasOlder) {
    body = filtering ? (
      <EmptyState
        className="my-8"
        title="No matching entries"
        message="No recorded action matches these filters."
        action={clear}
      />
    ) : (
      <EmptyState
        className="my-8"
        title="No activity yet"
        message="Every tool call an agent makes is recorded here as it happens."
      />
    );
  } else {
    body = (
      <>
        <AuditTable
          entries={shown}
          showAgent={!agentLocked}
          onOpen={(seq) => {
            change({ entry: seq });
          }}
          onIssue={(issue) => {
            filter({ issue });
          }}
          onTurn={(turn) => {
            filter({ turn });
          }}
        />
        <div className="flex items-center justify-between gap-3 px-6 py-3 text-xs text-text-muted">
          <span>{summary}</span>
          {pages.hasOlder && (
            <Button
              variant="outline"
              size="sm"
              loading={pages.isLoadingOlder}
              onClick={pages.loadOlder}
            >
              Load older
            </Button>
          )}
        </div>
      </>
    );
  }

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <FilterBar label="Filter activity" end={filtering ? clear : undefined}>
        <form
          key={JSON.stringify([query.agent, query.issue, query.turn])}
          onSubmit={submit}
          className="flex items-center gap-2"
        >
          {!agentLocked && (
            <Input
              name="agent"
              aria-label="Agent"
              placeholder="Agent"
              defaultValue={query.agent ?? ''}
              className="h-7 w-36"
            />
          )}
          <Input
            name="issue"
            aria-label="Issue"
            placeholder="Issue"
            defaultValue={query.issue ?? ''}
            className="h-7 w-28"
          />
          <Input
            name="turn"
            aria-label="Turn"
            placeholder="Turn"
            defaultValue={query.turn ?? ''}
            className="h-7 w-36"
          />
          <Button type="submit" variant="ghost" size="sm">
            Apply
          </Button>
        </form>
        <Select
          aria-label="Outcome"
          options={OUTCOME_OPTIONS}
          value={query.outcome ?? ANY}
          onValueChange={(value) => {
            const outcome = OUTCOMES.find((item) => item === value);
            change({ outcome: outcome ?? null, entry: null });
          }}
          className="h-7 w-36"
        />
        {!agentLocked && query.agent !== undefined && (
          <FilterChip
            name="Agent"
            value={query.agent}
            onRemove={() => {
              filter({ agent: null });
            }}
          />
        )}
        {query.issue !== undefined && (
          <FilterChip
            name="Issue"
            value={query.issue}
            onRemove={() => {
              filter({ issue: null });
            }}
          />
        )}
        {query.turn !== undefined && (
          <FilterChip
            name="Turn"
            value={query.turn}
            onRemove={() => {
              filter({ turn: null });
            }}
          />
        )}
        {query.outcome !== undefined && (
          <FilterChip
            name="Outcome"
            value={outcomeLabel(query.outcome)}
            onRemove={() => {
              change({ outcome: null });
            }}
          />
        )}
        {query.before !== undefined && (
          <FilterChip
            name="Before"
            value={`#${String(query.before)}`}
            onRemove={() => {
              change({ before: null });
            }}
          />
        )}
        {query.entry !== undefined && (
          <FilterChip
            name="Entry"
            value={`#${String(query.entry)}`}
            onRemove={() => {
              change({ entry: null });
            }}
          />
        )}
      </FilterBar>
      {pages.error !== null && pages.loadedAt !== null && (
        <StaleNotice what="the activity" at={pages.loadedAt} />
      )}
      {hasNewer && !pages.isRefreshing && (
        <div className="flex justify-center py-2">
          <Button variant="secondary" size="sm" onClick={pages.reload}>
            Show new entries
          </Button>
        </div>
      )}
      <div
        className="om-flush-tables om-flush-tables--page min-h-0 flex-1 overflow-auto"
        onKeyDown={onKeyDown}
      >
        {body}
      </div>
      <AuditEntryDrawer
        seq={query.entry ?? null}
        entries={pages.entries}
        onClose={() => {
          change({ entry: null });
        }}
        onIssue={(issue) => {
          filter({ issue });
        }}
        onTurn={(turn) => {
          filter({ turn });
        }}
      />
    </div>
  );
}
