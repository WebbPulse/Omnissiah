/**
 * The layout that hosts a page written before the shell: it scopes the older
 * element styles to the page so they do not reach the shell's own chrome.
 */

import type { ReactElement } from 'react';
import { Outlet } from 'react-router-dom';

/**
 * Renders the routed page inside the scoped container.
 *
 * @returns The container.
 */
export function LegacyPage(): ReactElement {
  return (
    <div className="legacy-page">
      <Outlet />
    </div>
  );
}

/**
 * Renders the routed page inside the scoped container, filling the main area.
 *
 * @returns The container.
 */
export function LegacyFillPage(): ReactElement {
  return (
    <div className="legacy-page legacy-page--fill">
      <Outlet />
    </div>
  );
}
