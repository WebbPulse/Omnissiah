/**
 * The budgets page: a placeholder until the budgets screen lands.
 */

import type { ReactElement } from 'react';

/**
 * Renders the placeholder budgets page.
 *
 * @returns The page.
 */
export default function BudgetsPage(): ReactElement {
  return (
    <section aria-labelledby="budgets-heading">
      <h2 id="budgets-heading">Budgets</h2>
      <p>The global daily cap and per-scope budgets will be managed here.</p>
    </section>
  );
}
