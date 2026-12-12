/**
 * The standing directive cell: the directive a scope's SME follows, where it
 * came from, whether the tracker's directive is trusted and why not, and a link
 * to edit it in the tracker. The directive is read-only here; it lives in the
 * tracker project or initiative.
 */

import { useEffect, useState, type ReactElement } from 'react';

import { Spinner } from '../../vendor/webbpulse-ui/src';
import type { ScopeDirective, ScopeRow, TrackerKind } from '../../api/scopes';

/** The tracker names the edit link uses. */
const TRACKER_NAMES: Readonly<Record<TrackerKind, string>> = {
  linear: 'Linear',
  standupless: 'Standupless',
};

/** Props for {@link StandingDirectiveCell}. */
export interface StandingDirectiveCellProps {
  /** The scope whose directive the cell shows. */
  scope: ScopeRow;
  /** Reads the scope's directive from the server. */
  loadDirective: (scopeId: string) => Promise<ScopeDirective>;
}

/** The cell's read of the directive. */
type DirectiveRead =
  | { state: 'loading' }
  | { state: 'failed'; message: string }
  | { state: 'loaded'; directive: ScopeDirective };

/**
 * Describes where the followed directive comes from.
 *
 * @param directive - The directive.
 * @returns One short line.
 */
function sourceLabel(directive: ScopeDirective): string {
  const tracker = TRACKER_NAMES[directive.tracker_kind];
  switch (directive.source) {
    case 'tracker':
      return `From ${tracker} (${directive.tracker_scope})`;
    case 'manifest':
      return 'From the manifest description';
    case 'none':
      return 'No directive';
  }
}

/**
 * Explains why the tracker's directive is not followed, naming the tracker
 * when it cannot say who edited the description.
 *
 * @param directive - The directive, with a non-empty `rejected` reason.
 * @returns The explanation.
 */
function rejectionReason(directive: ScopeDirective): string {
  const unknownAuthor =
    directive.author_ids.length === 0
      ? ` ${TRACKER_NAMES[directive.tracker_kind]} does not say who last edited it.`
      : '';
  return `Not followed: ${directive.rejected}.${unknownAuthor}`;
}

/** Props for {@link DirectiveDetails}. */
interface DirectiveDetailsProps {
  /** The directive. */
  directive: ScopeDirective;
}

/**
 * Renders a loaded directive.
 *
 * @param props - The directive.
 * @returns The details.
 */
function DirectiveDetails({ directive }: DirectiveDetailsProps): ReactElement {
  const tracker = TRACKER_NAMES[directive.tracker_kind];
  return (
    <>
      <p className="scopes-source" data-source={directive.source}>
        {sourceLabel(directive)}
      </p>
      {directive.error === '' ? null : (
        <p role="alert" className="scopes-error">
          Could not read {tracker}: {directive.error.replace(/\.$/, '')}. Shown is the manifest
          fallback, which the SME follows only while {tracker} has no trusted directive.
        </p>
      )}
      {directive.text === '' ? null : (
        <blockquote className="scopes-directive">{directive.text}</blockquote>
      )}
      {directive.rejected === '' ? null : (
        <div role="note" className="scopes-untrusted">
          <p>{rejectionReason(directive)}</p>
          {directive.tracker_text === null ? null : (
            <details>
              <summary>What {tracker} holds</summary>
              <blockquote className="scopes-directive">{directive.tracker_text}</blockquote>
            </details>
          )}
        </div>
      )}
      {directive.edit_url === '' ? (
        <p className="scopes-muted">
          Add an <q>Agent directive</q> section to the description of {directive.tracker_scope} in{' '}
          {tracker}.
        </p>
      ) : (
        <a href={directive.edit_url} target="_blank" rel="noreferrer">
          Edit in {tracker}
        </a>
      )}
    </>
  );
}

/**
 * Renders the standing directive cell of one scope row, reading the directive
 * when the row appears.
 *
 * @param props - The cell's props.
 * @returns The cell.
 */
export function StandingDirectiveCell({
  scope,
  loadDirective,
}: StandingDirectiveCellProps): ReactElement {
  const [read, setRead] = useState<DirectiveRead>({ state: 'loading' });
  const scopeId = scope.scope_id;

  useEffect(() => {
    let current = true;
    setRead({ state: 'loading' });
    loadDirective(scopeId).then(
      (directive) => {
        if (current) {
          setRead({ state: 'loaded', directive });
        }
      },
      (error: unknown) => {
        if (current) {
          setRead({
            state: 'failed',
            message: error instanceof Error ? error.message : String(error),
          });
        }
      },
    );
    return () => {
      current = false;
    };
  }, [loadDirective, scopeId]);

  return (
    <td data-slot="standing-directive" data-scope-id={scopeId}>
      {read.state === 'loading' ? (
        <Spinner size="sm" label="Reading the directive…" showLabel />
      ) : null}
      {read.state === 'failed' ? (
        <p role="alert" className="scopes-error">
          Could not read the directive: {read.message}
        </p>
      ) : null}
      {read.state === 'loaded' ? <DirectiveDetails directive={read.directive} /> : null}
    </td>
  );
}
