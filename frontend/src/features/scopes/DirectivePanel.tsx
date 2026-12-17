/**
 * The standing directive panel: the directive a scope's SME follows, where it
 * came from, whether the tracker's directive is trusted and why not, and a
 * link to edit it in the tracker. The directive is read-only here; it lives in
 * the tracker project or initiative.
 */

import { useMemo, type ReactElement } from 'react';
import { FiExternalLink } from 'react-icons/fi';

import type { ScopeDirective, TrackerKind } from '../../api/scopes';
import { describeError, useApiQuery } from '../../data/apiQuery';
import { useApis } from '../../data/apis';
import { queryKeys } from '../../data/queryKeys';
import { Panel } from '../../ui';
import { Badge, LoadError, SkeletonRows } from '../../vendor/webbpulse-ui/src';

const TRACKER_NAMES: Readonly<Record<TrackerKind, string>> = {
  linear: 'Linear',
  standupless: 'Standupless',
};

const DIRECTIVE_POLL_MS = 60_000;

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

/**
 * Says where to write a directive when the tracker offers no edit link.
 *
 * @param directive - The directive.
 * @returns The hint.
 */
function addHint(directive: ScopeDirective): string {
  const tracker = TRACKER_NAMES[directive.tracker_kind];
  return `Add an "Agent directive" section to the description of ${directive.tracker_scope} in ${tracker}.`;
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
  const trusted = directive.source === 'tracker' && directive.rejected === '';
  return (
    <div className="flex flex-col gap-3 p-4 text-sm">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-text-muted" data-source={directive.source}>
          {sourceLabel(directive)}
        </span>
        {trusted ? <Badge variant="success">Trusted</Badge> : null}
        {directive.rejected === '' ? null : <Badge variant="warning">Not followed</Badge>}
      </div>
      {directive.error === '' ? null : (
        <p role="alert" className="rounded-md border border-danger/40 px-3 py-2 text-danger">
          Could not read {tracker}: {directive.error.replace(/\.$/, '')}. Shown is the manifest
          fallback, which the SME follows only while {tracker} has no trusted directive.
        </p>
      )}
      {directive.text === '' ? null : (
        <blockquote className="border-l-2 border-accent pl-3 whitespace-pre-wrap text-text">
          {directive.text}
        </blockquote>
      )}
      {directive.rejected === '' ? null : (
        <div
          role="note"
          className="flex flex-col gap-2 rounded-md border border-warning/40 px-3 py-2"
        >
          <p className="text-warning">{rejectionReason(directive)}</p>
          {directive.tracker_text === null ? null : (
            <details>
              <summary className="cursor-pointer text-text-muted">What {tracker} holds</summary>
              <blockquote className="mt-2 border-l-2 border-line-strong pl-3 whitespace-pre-wrap text-text-muted">
                {directive.tracker_text}
              </blockquote>
            </details>
          )}
        </div>
      )}
      {directive.edit_url === '' ? (
        <p className="text-text-muted">{addHint(directive)}</p>
      ) : (
        <a
          href={directive.edit_url}
          target="_blank"
          rel="noreferrer"
          className="inline-flex w-fit items-center gap-1 text-accent hover:underline"
        >
          Edit in {tracker}
          <FiExternalLink aria-hidden className="size-3.5" />
        </a>
      )}
    </div>
  );
}

/** Props for {@link DirectivePanel}. */
export interface DirectivePanelProps {
  /** The scope whose directive the panel shows. */
  scopeId: string;
}

/**
 * Renders the standing directive of one scope, reading it from the tracker.
 *
 * @param props - The scope.
 * @returns The panel.
 */
export function DirectivePanel({ scopeId }: DirectivePanelProps): ReactElement {
  const { scopes } = useApis();
  const key = useMemo(() => [...queryKeys.scopes, 'directive', scopeId], [scopeId]);
  const query = useApiQuery(() => scopes.getDirective(scopeId), {
    key,
    intervalMs: DIRECTIVE_POLL_MS,
  });
  return (
    <Panel title="Standing directive">
      <div data-slot="standing-directive" data-scope-id={scopeId}>
        {query.data !== null ? (
          <DirectiveDetails directive={query.data} />
        ) : query.error !== null ? (
          <LoadError
            className="m-4"
            message={`Could not read the directive: ${describeError(query.error)}`}
            retrying={query.isFetching}
            onRetry={() => {
              void query.refetch();
            }}
          />
        ) : (
          <div className="p-4">
            <SkeletonRows count={3} label="Reading the directive" />
          </div>
        )}
      </div>
    </Panel>
  );
}
