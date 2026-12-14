/**
 * The merge halts panel: each repository where merging stopped, why, and the
 * merge that stopped it, with a control to clear a halt the server allows
 * clearing.
 */

import { useState, type ReactElement } from 'react';
import { FiGitMerge } from 'react-icons/fi';

import type { MergeHaltView } from '../../api/mergeHalts';
import { Mono, Panel, QueryBoundary } from '../../ui';
import { Badge, Button, EmptyState, Table, type TableColumn } from '../../vendor/webbpulse-ui/src';
import { useMergeHalts } from './useMergeHalts';

/** What each kind of halt is called on screen. */
const HALT_KIND_LABELS: Record<MergeHaltView['kind'], string> = {
  bypass: 'Ruleset bypassed',
  unverified: 'Unverified',
};

/** A refused clear and the repository it was for. */
interface Refusal {
  /** The repository whose clear was refused. */
  repository: string;
  /** The server's explanation. */
  message: string;
}

/** What the columns need. */
interface ColumnOptions {
  /** The repository whose clear is in flight, or null. */
  clearing: string | null;
  /** Clears a repository's halt. */
  onClear: (repository: string) => void;
}

/**
 * Builds the table's columns.
 *
 * @param options - The clear in flight and the clear handler.
 * @returns The columns.
 */
function haltColumns({ clearing, onClear }: ColumnOptions): TableColumn<MergeHaltView>[] {
  return [
    {
      key: 'repository',
      header: 'Repository',
      sortable: true,
      sortValue: (item) => item.repository,
      cell: (item) => (
        <div className="flex flex-col gap-0.5">
          <Mono className="text-text">{item.repository}</Mono>
          <span className="text-xs text-text-faint">{item.base_ref}</span>
        </div>
      ),
    },
    {
      key: 'kind',
      header: 'Kind',
      cell: (item) => (
        <Badge variant={item.kind === 'bypass' ? 'destructive' : 'warning'}>
          {HALT_KIND_LABELS[item.kind]}
        </Badge>
      ),
    },
    {
      key: 'reason',
      header: 'Reason',
      cell: (item) => <span className="text-text-muted">{item.reason}</span>,
    },
    {
      key: 'merge',
      header: 'Merge',
      cell: (item) => (
        <div className="flex flex-col gap-0.5">
          {item.pull_request > 0 ? (
            <span className="text-text">{`PR #${String(item.pull_request)}`}</span>
          ) : null}
          {item.issue === '' ? null : (
            <Mono className="text-xs text-text-faint">{item.issue}</Mono>
          )}
        </div>
      ),
    },
    {
      key: 'actions',
      header: <span className="sr-only">Actions</span>,
      align: 'end',
      cell: (item) =>
        item.clearable ? (
          <Button
            variant="ghost"
            size="sm"
            disabled={clearing !== null}
            aria-label={`Clear ${item.repository}`}
            onClick={() => {
              onClear(item.repository);
            }}
          >
            Clear
          </Button>
        ) : null,
    },
  ];
}

/**
 * Renders the merge halts panel.
 *
 * @returns The panel.
 */
export function MergeHaltsPanel(): ReactElement {
  const state = useMergeHalts();
  const [refusal, setRefusal] = useState<Refusal | null>(null);

  const clear = (repository: string): void => {
    setRefusal(null);
    void state.clear(repository).then((message) => {
      if (message !== null) {
        setRefusal({ repository, message });
      }
    });
  };

  return (
    <Panel title="Merge halts">
      <QueryBoundary query={state.query} noun="merge halts" rows={2}>
        {(loaded) => (
          <>
            {refusal === null ? null : (
              <p role="alert" className="mx-4 mt-3 text-sm text-danger">
                {`Could not clear ${refusal.repository}: ${refusal.message}`}
              </p>
            )}
            <Table
              label="Merge halts"
              columns={haltColumns({ clearing: state.clearing, onClear: clear })}
              rows={loaded.halts}
              rowKey={(item) => item.repository}
              defaultSort={{ key: 'repository', direction: 'ascending' }}
              emptyState={
                <EmptyState
                  icon={<FiGitMerge aria-hidden className="size-5" />}
                  title="No merge halts"
                  message="SMEs may merge in every repository."
                />
              }
            />
          </>
        )}
      </QueryBoundary>
    </Panel>
  );
}
