/**
 * The home page: a placeholder until the scope, budget and agent screens land.
 */

import type { ReactElement } from 'react';

import type { PageProps } from './PageProps';

/**
 * Renders the placeholder home page.
 *
 * @param props - The page's props.
 * @returns The page.
 */
export default function HomePage({ mode }: PageProps): ReactElement {
  return (
    <section aria-labelledby="home-heading">
      <h2 id="home-heading">Home</h2>
      <p>
        Omnissiah is running in <strong>{mode}</strong> mode. Scopes, budgets and agents will be
        configured from here.
      </p>
    </section>
  );
}
