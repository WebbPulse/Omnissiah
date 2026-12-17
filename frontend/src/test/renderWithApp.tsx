/**
 * Test helpers that render the routed app, shell included, over a fake API
 * answering from a table of JSON bodies.
 */

import { render, type RenderResult } from '@testing-library/react';
import { createMemoryRouter, RouterProvider } from 'react-router-dom';

import { createRoutes } from '../app/router';
import type { UiMode } from '../config';
import { createApis, defaultAppConfig } from '../data/apis';
import { ApiProvider } from '../data/ApiProvider';
import type { FetchLike } from '../data/session';

/** JSON bodies keyed by API path without the `/api` root or query, such as `/agents`. */
export type JsonRoutes = Readonly<Record<string, unknown>>;

/** A fake fetch that also records the paths it was asked for. */
export interface RecordingFetch {
  /** The fetch. */
  fetch: FetchLike;
  /** Every requested URL, in order. */
  calls: string[];
}

/**
 * Builds a fetch that answers each known path with its JSON body and every
 * other path with a 404 problem.
 *
 * @param routes - The bodies.
 * @returns The fetch and its call log.
 */
export function jsonFetch(routes: JsonRoutes): RecordingFetch {
  const calls: string[] = [];
  const fetch: FetchLike = (input) => {
    calls.push(input);
    const path = new URL(input, 'http://localhost').pathname.replace(/^\/api/, '');
    const body = routes[path];
    const known = body !== undefined;
    return Promise.resolve(
      new Response(JSON.stringify(known ? body : { title: 'Not found' }), {
        status: known ? 200 : 404,
        headers: {
          'Content-Type': known ? 'application/json' : 'application/problem+json',
        },
      }),
    );
  };
  return { fetch, calls };
}

/** Options for {@link renderWithApp}. */
export interface RenderWithAppOptions {
  /** The build mode. Defaults to `local`. */
  mode?: UiMode;
  /** The API's answers. */
  routes?: JsonRoutes;
}

/** What {@link renderWithApp} returns. */
export interface RenderWithAppResult extends RenderResult {
  /** The memory router, to read and change the location. */
  router: ReturnType<typeof createMemoryRouter>;
  /** The URLs the app requested. */
  calls: string[];
}

/**
 * Renders the whole app at a path.
 *
 * @param path - The starting path, with any query string.
 * @param options - The mode and API answers.
 * @returns The render result, the router and the request log.
 */
export function renderWithApp(
  path: string,
  options: RenderWithAppOptions = {},
): RenderWithAppResult {
  const { mode = 'local', routes = {} } = options;
  const { fetch, calls } = jsonFetch(routes);
  const config = { ...defaultAppConfig(), mode };
  const router = createMemoryRouter(createRoutes(mode), { initialEntries: [path] });
  const result = render(
    <ApiProvider apis={createApis(config.apiBaseUrl, fetch)} config={config}>
      <RouterProvider router={router} />
    </ApiProvider>,
  );
  return { ...result, router, calls };
}
