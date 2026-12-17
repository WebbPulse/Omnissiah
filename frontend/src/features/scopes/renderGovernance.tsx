/**
 * A test helper that renders the scopes, budgets and constraints pages at
 * their routes over fake clients, with toasts, outside the shell.
 */

import { render, type RenderResult } from '@testing-library/react';
import { createMemoryRouter, RouterProvider, type RouteObject } from 'react-router-dom';

import { createApis, defaultAppConfig, type Apis } from '../../data/apis';
import { ApiProvider } from '../../data/ApiProvider';
import { jsonFetch, type JsonRoutes } from '../../test/renderWithApp';
import { ToastProvider } from '../../vendor/webbpulse-ui/src';
import BudgetsPage from '../budgets/BudgetsPage';
import ConstraintsPage from '../constraints/ConstraintsPage';
import ScopeDetailPage from './ScopeDetailPage';
import ScopesPage from './ScopesPage';

const ROUTES: RouteObject[] = [
  { path: '/scopes', element: <ScopesPage /> },
  { path: '/scopes/:scopeId', element: <ScopeDetailPage /> },
  { path: '/budgets', element: <BudgetsPage /> },
  { path: '/constraints', element: <ConstraintsPage /> },
  { path: '/constraints/new', element: <ConstraintsPage /> },
];

/** Options for {@link renderGovernance}. */
export interface RenderGovernanceOptions {
  /** Clients that replace the defaults, such as a fake scopes client. */
  apis?: Partial<Apis>;
  /** JSON bodies the default clients answer with, keyed by API path. */
  routes?: JsonRoutes;
}

/** What {@link renderGovernance} returns. */
export interface RenderGovernanceResult extends RenderResult {
  /** The memory router, to read the location. */
  router: ReturnType<typeof createMemoryRouter>;
}

/**
 * Renders a governance page at a path.
 *
 * @param path - The starting path, with any query string.
 * @param options - The fake clients and JSON answers.
 * @returns The render result and the router.
 */
export function renderGovernance(
  path: string,
  options: RenderGovernanceOptions = {},
): RenderGovernanceResult {
  const { apis = {}, routes = {} } = options;
  const config = defaultAppConfig();
  const router = createMemoryRouter(ROUTES, { initialEntries: [path] });
  const result = render(
    <ApiProvider
      apis={{ ...createApis(config.apiBaseUrl, jsonFetch(routes).fetch), ...apis }}
      config={config}
    >
      <ToastProvider>
        <RouterProvider router={router} />
      </ToastProvider>
    </ApiProvider>,
  );
  return { ...result, router };
}
