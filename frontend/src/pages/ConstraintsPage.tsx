/**
 * The constraints page: the hub's cross-area constraints, such as a freeze on
 * a branch, that every merge is judged against, with controls for the owner
 * and designated writers to add and lift them.
 */

import { useMemo, useState, type ReactElement } from 'react';

import { loadOmnissiahConfig } from '../config';
import { Badge, Button, Spinner } from '../vendor/webbpulse-ui/src';
import type { PageProps } from './PageProps';
import { formatUtc } from './budgets/format';
import { createConstraintsApi, type ConstraintView, type ConstraintsApi } from './constraints/api';
import { ConstraintForm } from './constraints/ConstraintForm';
import { useConstraints } from './constraints/useConstraints';
import './constraints/constraints.css';

const INTRO =
  'The workspace hub records constraints, such as a freeze on a branch, and the merge gate refuses any merge an active one forbids. The CLI manages the same records with omnissiah constraints.';

/** Props for {@link ConstraintsPage}. */
export interface ConstraintsPageProps extends PageProps {
  /** The client to call. Defaults to one over the configured API root. */
  api?: ConstraintsApi;
}

/**
 * Says what a constraint constrains.
 *
 * @param constraint - The constraint.
 * @returns One line on its rule.
 */
function describeRule(constraint: ConstraintView): string {
  if (constraint.kind === 'release_freeze') {
    const repo = constraint.repo ?? '';
    const branch = constraint.branch ?? null;
    const target = branch === null ? `every branch of ${repo}` : `${repo} ${branch}`;
    const until = constraint.until ?? null;
    return until === null
      ? `Freeze on ${target} until lifted`
      : `Freeze on ${target} until ${formatUtc(until)}`;
  }
  if (constraint.kind === 'same_release') {
    return `Ship together: ${constraint.members.join(', ')}`;
  }
  return `Unreadable: ${constraint.detail ?? 'the stored rule no longer parses'}`;
}

/**
 * Says why the person asking may not change constraints.
 *
 * @param principal - The person the server acts as.
 * @returns One line for the page.
 */
function readOnlyNote(principal: string): string {
  return `You are ${principal}. Only the ownership config's owner or a designated writer may add or lift constraints.`;
}

/**
 * Builds the client over the configured API root.
 *
 * @returns The client.
 */
function defaultApi(): ConstraintsApi {
  return createConstraintsApi({ baseUrl: loadOmnissiahConfig(import.meta.env).apiBaseUrl });
}

/**
 * Renders the constraints page.
 *
 * @param props - The page's props.
 * @returns The page.
 */
export default function ConstraintsPage({ api }: ConstraintsPageProps): ReactElement {
  const client = useMemo(() => api ?? defaultApi(), [api]);
  const state = useConstraints(client);
  const [showInactive, setShowInactive] = useState(false);
  const view = state.constraints;
  const shown = (view?.constraints ?? []).filter((item) => showInactive || item.active);
  return (
    <section aria-labelledby="constraints-heading">
      <h2 id="constraints-heading">Constraints</h2>
      <p>{INTRO}</p>
      {state.loadError === null ? null : (
        <p role="alert" className="constraints-error">
          Could not load the constraints: {state.loadError}
        </p>
      )}
      {view === null ? (
        state.loadError === null ? (
          <Spinner label="Loading constraints…" showLabel />
        ) : null
      ) : (
        <>
          <label>
            <input
              type="checkbox"
              checked={showInactive}
              onChange={(event) => {
                setShowInactive(event.target.checked);
              }}
            />{' '}
            Show lifted and expired constraints
          </label>
          {shown.length === 0 ? (
            <p className="constraints-muted">No constraints hold now.</p>
          ) : (
            <table className="constraints-table">
              <caption>Recorded constraints</caption>
              <thead>
                <tr>
                  <th scope="col">Constraint</th>
                  <th scope="col">Reason</th>
                  <th scope="col">Recorded by</th>
                  <th scope="col">State</th>
                  {view.may_write ? <th scope="col">Actions</th> : null}
                </tr>
              </thead>
              <tbody>
                {shown.map((item) => (
                  <tr key={item.id}>
                    <td>
                      <code>{item.id}</code> {describeRule(item)}
                    </td>
                    <td>{item.reason}</td>
                    <td>
                      {item.created_by} at {formatUtc(item.created_at)}
                    </td>
                    <td>
                      <Badge variant={item.active ? 'warning' : 'neutral'}>
                        {item.active ? 'Active' : 'Inactive'}
                      </Badge>
                    </td>
                    {view.may_write ? (
                      <td>
                        {item.active ? (
                          <Button
                            variant="outline"
                            disabled={state.busy}
                            aria-label={`Lift ${item.id}`}
                            onClick={() => {
                              void state.lift(item.id);
                            }}
                          >
                            Lift
                          </Button>
                        ) : null}
                      </td>
                    ) : null}
                  </tr>
                ))}
              </tbody>
            </table>
          )}
          {state.writeError === null ? null : (
            <p role="alert" className="constraints-error">
              {state.writeError}
            </p>
          )}
          {view.may_write ? (
            <>
              <h3>Add a constraint</h3>
              <ConstraintForm busy={state.busy} onAdd={state.add} />
            </>
          ) : (
            <p className="constraints-muted">{readOnlyNote(view.principal)}</p>
          )}
        </>
      )}
    </section>
  );
}
