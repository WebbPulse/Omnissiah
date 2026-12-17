/**
 * The constraints table: each recorded constraint's kind, rule, reason, who
 * recorded it and whether it still holds, with a control to lift it.
 */

import type { ReactElement, ReactNode } from 'react';

import type { ConstraintView } from '../../api/constraints';
import { Mono, RelativeTime } from '../../ui';
import { Badge, Button, Table, type TableColumn } from '../../vendor/webbpulse-ui/src';
import { describeRule, KIND_LABELS, stateLabel } from './rules';

/** Props for {@link ConstraintsTable}. */
export interface ConstraintsTableProps {
  /** The constraints the current tab lists. */
  constraints: readonly ConstraintView[];
  /** Whether the person asking may lift constraints. */
  mayWrite: boolean;
  /** Whether a write is in flight. */
  busy: boolean;
  /** Asks to lift a constraint. */
  onLift: (constraintId: string) => void;
  /** What the table shows when the tab lists nothing. */
  emptyState: ReactNode;
}

/** What the columns need from the table's props. */
type ColumnOptions = Pick<ConstraintsTableProps, 'mayWrite' | 'busy' | 'onLift'>;

/**
 * Builds the table's columns.
 *
 * @param props - The write permission, busy flag and lift handler.
 * @returns The columns.
 */
function constraintColumns({
  mayWrite,
  busy,
  onLift,
}: ColumnOptions): TableColumn<ConstraintView>[] {
  const columns: TableColumn<ConstraintView>[] = [
    {
      key: 'kind',
      header: 'Kind',
      sortable: true,
      sortValue: (item) => item.kind,
      cell: (item) => (
        <Badge variant={item.kind === 'unreadable' ? 'destructive' : 'outline'}>
          {KIND_LABELS[item.kind]}
        </Badge>
      ),
    },
    {
      key: 'rule',
      header: 'Rule',
      cell: (item) => (
        <div className="flex flex-col gap-0.5">
          <span className="text-text">{describeRule(item)}</span>
          <Mono className="text-xs text-text-faint">{item.id}</Mono>
        </div>
      ),
    },
    {
      key: 'reason',
      header: 'Reason',
      cell: (item) => <span className="text-text-muted">{item.reason}</span>,
    },
    {
      key: 'created',
      header: 'Recorded',
      sortable: true,
      sortValue: (item) => item.created_at,
      cell: (item) => (
        <div className="flex flex-col gap-0.5">
          <span className="text-text">{item.created_by}</span>
          <RelativeTime value={item.created_at} className="text-xs text-text-faint" />
        </div>
      ),
    },
    {
      key: 'state',
      header: 'State',
      cell: (item) =>
        item.active ? (
          <Badge variant="warning">{stateLabel(item)}</Badge>
        ) : (
          <span className="text-text-muted">{stateLabel(item)}</span>
        ),
    },
  ];
  if (mayWrite) {
    columns.push({
      key: 'actions',
      header: <span className="sr-only">Actions</span>,
      align: 'end',
      cell: (item) =>
        item.active ? (
          <Button
            variant="ghost"
            size="sm"
            disabled={busy}
            aria-label={`Lift ${item.id}`}
            onClick={() => {
              onLift(item.id);
            }}
          >
            Lift
          </Button>
        ) : null,
    });
  }
  return columns;
}

/**
 * Renders the constraints table.
 *
 * @param props - The table's props.
 * @returns The table.
 */
export function ConstraintsTable({
  constraints,
  mayWrite,
  busy,
  onLift,
  emptyState,
}: ConstraintsTableProps): ReactElement {
  return (
    <Table
      label="Constraints"
      columns={constraintColumns({ mayWrite, busy, onLift })}
      rows={constraints}
      rowKey={(item) => item.id}
      defaultSort={{ key: 'created', direction: 'descending' }}
      emptyState={emptyState}
    />
  );
}
