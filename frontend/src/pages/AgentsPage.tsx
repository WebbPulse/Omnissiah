/**
 * The agents page: a placeholder until the agents screen lands.
 */

import type { ReactElement } from 'react';

/**
 * Renders the placeholder agents page.
 *
 * @returns The page.
 */
export default function AgentsPage(): ReactElement {
  return (
    <section aria-labelledby="agents-heading">
      <h2 id="agents-heading">Agents</h2>
      <p>Each agent's status and spend will be shown here.</p>
    </section>
  );
}
