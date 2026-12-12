/**
 * The dense activity table: one row per recorded action, newest first, with links that
 * open the entry or narrow the log to its issue or turn.
 */

import type { ReactElement } from 'react';
import { Link } from 'react-router-dom';

import { paths } from '../../app/paths';
import type { AuditEntry } from '../../api/audit';
import { Mono, OutcomeBadge, RelativeTime } from '../../ui';
import { Badge, Table, type TableColumn } from '../../vendor/webbpulse-ui/src';
import { shortTurn } from './format';

/** Props for {@link AuditTable}. */
export interface AuditTableProps {
  /** The actions, newest first. */
  entries: readonly AuditEntry[];
  /** Whether to show the agent column. */
  showAgent: boolean;
  /** Opens an action's drawer. */
  onOpen: (seq: number) => void;
  /** Narrows the log to one issue. */
  onIssue: (issue: string) => void;
  /** Narrows the log to one turn. */
  onTurn: (turn: string) => void;
}

const LINK = 'text-left hover:underline focus-visible:underline';

/**
 * Builds the table's columns.
 *
 * @param props - What the cells link to and whether the agent column shows.
 * @returns The columns.
 */
function columns({
  showAgent,
  onOpen,
  onIssue,
  onTurn,
}: Omit<AuditTableProps, 'entries'>): TableColumn<AuditEntry>[] {
  const agent: TableColumn<AuditEntry>[] = showAgent
    ? [
        {
          key: 'agent',
          header: 'Agent',
          cell: (entry) => (
            <Link to={paths.agent(entry.agent_id)} className="hover:underline">
              <Mono>{entry.agent_id}</Mono>
            </Link>
          ),
        },
      ]
    : [];
  return [
    {
      key: 'at',
      header: 'Time',
      width: '7rem',
      cell: (entry) => <RelativeTime value={entry.at} className="text-text-muted" />,
    },
    ...agent,
    {
      key: 'tool',
      header: 'Tool',
      cell: (entry) => (
        <span className="inline-flex items-center gap-1.5">
          <button
            type="button"
            data-entry={entry.seq}
            aria-label={`Open entry ${String(entry.seq)}, ${entry.tool}`}
            className={LINK}
            onClick={() => {
              onOpen(entry.seq);
            }}
          >
            <Mono>{entry.tool}</Mono>
          </button>
          {entry.writes && <Badge variant="outline">Writes</Badge>}
          {entry.shadow && <Badge variant="info">Shadow</Badge>}
        </span>
      ),
    },
    {
      key: 'target',
      header: 'Target',
      cell: (entry) =>
        entry.target === '' ? (
          <span className="text-text-faint">None</span>
        ) : (
          <span className="block max-w-80 truncate" title={entry.target}>
            {entry.target}
          </span>
        ),
    },
    {
      key: 'outcome',
      header: 'Outcome',
      cell: (entry) => <OutcomeBadge outcome={entry.outcome} />,
    },
    {
      key: 'issue',
      header: 'Issue',
      cell: (entry) =>
        entry.issue === null ? (
          <span className="text-text-faint">None</span>
        ) : (
          <button
            type="button"
            aria-label={`Only issue ${entry.issue}`}
            className={LINK}
            onClick={() => {
              if (entry.issue !== null) {
                onIssue(entry.issue);
              }
            }}
          >
            {entry.issue}
          </button>
        ),
    },
    {
      key: 'turn',
      header: 'Turn',
      cell: (entry) =>
        entry.turn === '' ? (
          <span className="text-text-faint">Unknown</span>
        ) : (
          <button
            type="button"
            aria-label={`Only turn ${entry.turn}`}
            className={LINK}
            onClick={() => {
              onTurn(entry.turn);
            }}
          >
            <Mono>{shortTurn(entry.turn)}</Mono>
          </button>
        ),
    },
  ];
}

/**
 * Lists recorded actions in a dense table.
 *
 * @param props - The actions and what their links do.
 * @returns The table.
 */
export function AuditTable({ entries, ...props }: AuditTableProps): ReactElement {
  return (
    <Table
      label="Activity"
      columns={columns(props)}
      rows={entries}
      rowKey={(entry) => String(entry.seq)}
    />
  );
}
