/**
 * The slot for a scope's effective standing directive and its edit link,
 * which OMNI-269 fills in. Until then it says the directive is not shown yet.
 */

import type { ReactElement } from 'react';

import type { ScopeRow } from './api';

/** Props for {@link StandingDirectiveCell}. */
export interface StandingDirectiveCellProps {
  /** The scope whose directive the cell will show. */
  scope: ScopeRow;
}

/**
 * Renders the standing directive cell of one scope row.
 *
 * @param props - The cell's props.
 * @returns The cell.
 */
export function StandingDirectiveCell({ scope }: StandingDirectiveCellProps): ReactElement {
  return (
    <td data-slot="standing-directive" data-scope-id={scope.scope_id}>
      <span className="scopes-muted">Not shown yet</span>
    </td>
  );
}
