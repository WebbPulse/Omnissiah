/**
 * The scopes page: a placeholder until the scopes screen lands.
 */

import type { ReactElement } from 'react';

/**
 * Renders the placeholder scopes page.
 *
 * @returns The page.
 */
export default function ScopesPage(): ReactElement {
  return (
    <section aria-labelledby="scopes-heading">
      <h2 id="scopes-heading">Scopes</h2>
      <p>Each tracker scope's autonomy, opt-in and pause state will be managed here.</p>
    </section>
  );
}
