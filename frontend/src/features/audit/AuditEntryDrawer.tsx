/**
 * The drawer that shows one recorded action in full: its detail, writes and shadow
 * flags, cause chain and a link to its turn in the conversation.
 */

import { useEffect, useState, type ReactElement, type ReactNode } from 'react';
import { Link } from 'react-router-dom';

import { paths } from '../../app/paths';
import type { AuditEntry } from '../../api/audit';
import { describeError } from '../../data/apiQuery';
import { useApis } from '../../data/apis';
import { Drawer, Mono, OutcomeBadge, RelativeTime } from '../../ui';
import { Badge, Button, SkeletonRows } from '../../vendor/webbpulse-ui/src';
import { formatAt } from './format';

/** Props for {@link AuditEntryDrawer}. */
export interface AuditEntryDrawerProps {
  /** The sequence number of the action to show, or null while closed. */
  seq: number | null;
  /** The actions already loaded, searched before asking the server. */
  entries: readonly AuditEntry[];
  /** Closes the drawer. */
  onClose: () => void;
  /** Narrows the log to one issue. */
  onIssue: (issue: string) => void;
  /** Narrows the log to one turn. */
  onTurn: (turn: string) => void;
}

interface Fetched {
  seq: number;
  entry: AuditEntry | null;
  error: unknown;
}

/**
 * Finds an action among those loaded, or reads it from the server.
 *
 * @param seq - The sequence number, or null.
 * @param entries - The loaded actions.
 * @returns The action, whether it is still loading and why reading it failed.
 */
function useEntry(
  seq: number | null,
  entries: readonly AuditEntry[],
): { entry: AuditEntry | null; loading: boolean; error: unknown } {
  const { audit } = useApis();
  const [fetched, setFetched] = useState<Fetched | null>(null);
  const loaded = seq === null ? null : (entries.find((item) => item.seq === seq) ?? null);
  const missing = seq !== null && loaded === null;

  useEffect(() => {
    if (!missing || seq === null) {
      return undefined;
    }
    let cancelled = false;
    audit.listAudit({ agent: '', issue: '', turn: '', before: seq + 1, limit: 1 }).then(
      (page) => {
        if (!cancelled) {
          const found = page.entries.find((item) => item.seq === seq) ?? null;
          setFetched({ seq, entry: found, error: null });
        }
      },
      (error: unknown) => {
        if (!cancelled) {
          setFetched({ seq, entry: null, error });
        }
      },
    );
    return () => {
      cancelled = true;
    };
  }, [audit, missing, seq]);

  if (!missing) {
    return { entry: loaded, loading: false, error: null };
  }
  if (fetched?.seq !== seq) {
    return { entry: null, loading: true, error: null };
  }
  return { entry: fetched.entry, loading: false, error: fetched.error };
}

/**
 * Renders one labelled row of the entry's details.
 *
 * @param props - The label and the value.
 * @returns The row.
 */
function Row({ label, children }: { label: string; children: ReactNode }): ReactElement {
  return (
    <div className="grid grid-cols-[7rem_1fr] gap-3 py-1.5">
      <dt className="text-text-muted">{label}</dt>
      <dd className="min-w-0 break-words text-text">{children}</dd>
    </div>
  );
}

/**
 * Renders the details of one action.
 *
 * @param props - The action and the filter callbacks.
 * @returns The details.
 */
function EntryDetail({
  entry,
  onIssue,
  onTurn,
}: {
  entry: AuditEntry;
  onIssue: (issue: string) => void;
  onTurn: (turn: string) => void;
}): ReactElement {
  return (
    <div className="flex flex-col gap-5 text-sm">
      <dl className="divide-y divide-line">
        <Row label="Time">
          <span className="flex flex-col">
            <span>{formatAt(entry.at)}</span>
            <RelativeTime value={entry.at} className="text-xs text-text-muted" />
          </span>
        </Row>
        <Row label="Agent">
          <Link to={paths.agent(entry.agent_id)} className="hover:underline">
            <Mono>{entry.agent_id}</Mono>
          </Link>
        </Row>
        <Row label="Tool">
          <Mono>{entry.tool}</Mono>
        </Row>
        <Row label="Target">
          {entry.target === '' ? <span className="text-text-faint">None</span> : entry.target}
        </Row>
        <Row label="Outcome">
          <OutcomeBadge outcome={entry.outcome} />
        </Row>
        <Row label="Issue">
          {entry.issue === null ? (
            <span className="text-text-faint">None</span>
          ) : (
            <button
              type="button"
              className="text-accent hover:underline"
              aria-label={`Only issue ${entry.issue}`}
              onClick={() => {
                if (entry.issue !== null) {
                  onIssue(entry.issue);
                }
              }}
            >
              {entry.issue}
            </button>
          )}
        </Row>
        <Row label="Turn">
          {entry.turn === '' ? (
            <span className="text-text-faint">Unknown</span>
          ) : (
            <span className="flex flex-wrap items-center gap-2">
              <button
                type="button"
                className="text-accent hover:underline"
                aria-label={`Only turn ${entry.turn}`}
                onClick={() => {
                  onTurn(entry.turn);
                }}
              >
                <Mono>{entry.turn}</Mono>
              </button>
              <Link to={paths.chat(null, { turn: entry.turn })} className="text-xs hover:underline">
                Open turn in chat
              </Link>
            </span>
          )}
        </Row>
        <Row label="Writes">{entry.writes ? 'Yes' : 'No'}</Row>
        <Row label="Shadow">{entry.shadow ? <Badge variant="info">Shadow run</Badge> : 'No'}</Row>
        <Row label="Sequence">
          <Mono>{entry.seq}</Mono>
        </Row>
      </dl>
      <section aria-label="Detail" className="flex flex-col gap-1.5">
        <h3 className="text-xs font-medium text-text-muted">Detail</h3>
        {entry.detail === '' ? (
          <p className="text-text-faint">No detail recorded.</p>
        ) : (
          <pre className="whitespace-pre-wrap break-words rounded-md bg-raised p-3 font-mono text-xs text-text">
            {entry.detail}
          </pre>
        )}
      </section>
      <section aria-label="Cause" className="flex flex-col gap-1.5">
        <h3 className="text-xs font-medium text-text-muted">Cause chain</h3>
        {entry.cause.length === 0 ? (
          <p className="text-text-faint">No cause recorded.</p>
        ) : (
          <ol aria-label="Cause chain" className="flex flex-col gap-1">
            {entry.cause.map((cause, index) => (
              <li key={`${cause}-${String(index)}`} className="flex items-center gap-2">
                <span className="w-5 text-right text-xs text-text-faint tabular-nums">
                  {index + 1}
                </span>
                <Mono>{cause}</Mono>
              </li>
            ))}
          </ol>
        )}
      </section>
    </div>
  );
}

/**
 * Shows one recorded action in a drawer, reading it from the server when it is not
 * among the loaded pages.
 *
 * @param props - The action's sequence number, the loaded actions and the callbacks.
 * @returns The drawer.
 */
export function AuditEntryDrawer({
  seq,
  entries,
  onClose,
  onIssue,
  onTurn,
}: AuditEntryDrawerProps): ReactElement {
  const { entry, loading, error } = useEntry(seq, entries);

  let body: ReactElement;
  if (loading) {
    body = <SkeletonRows count={6} label="Loading the entry" />;
  } else if (entry !== null) {
    body = <EntryDetail entry={entry} onIssue={onIssue} onTurn={onTurn} />;
  } else {
    body = (
      <p className="text-sm text-text-muted">
        {error === null
          ? 'No recorded action has this number.'
          : describeError(error, 'Could not load the entry.')}
      </p>
    );
  }

  return (
    <Drawer
      open={seq !== null}
      onOpenChange={(open) => {
        if (!open) {
          onClose();
        }
      }}
      title={seq === null ? 'Entry' : `Entry ${String(seq)}`}
      description="One recorded action, with what caused it."
      footer={
        <Button variant="ghost" size="sm" onClick={onClose}>
          Close
        </Button>
      }
    >
      {body}
    </Drawer>
  );
}
