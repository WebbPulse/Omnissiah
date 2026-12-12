/**
 * The route table. The shell is the root layout; each section the build's
 * mode includes is a lazily loaded child. Older addresses redirect: `/` and
 * `/?thread=<id>` to chat, and `/audit` to the activity page with its filters.
 */

import type { ComponentType } from 'react';
import {
  createBrowserRouter,
  redirect,
  type RouteObject,
} from 'react-router-dom';

import type { UiMode } from '../config';
import { AppShell } from '../shell/AppShell';
import { LegacyFillPage, LegacyPage } from '../shell/LegacyPage';
import { NotFound } from '../shell/NotFound';
import { RouteErrorElement } from '../vendor/webbpulse-app-shell/src/react-router';
import { paths } from './paths';
import { navigationFor, type SectionId } from './routes';

/** A module whose default export is a page. */
type PageModule = Promise<{ default: ComponentType }>;

/**
 * Builds a lazy route loader for a page module.
 *
 * @param load - Imports the module.
 * @returns The route's `lazy` function.
 */
function page(load: () => PageModule): () => Promise<{ Component: ComponentType }> {
  return async () => ({ Component: (await load()).default });
}

/**
 * Sends `/` to chat, keeping a `?thread=` from older links.
 *
 * @param args - The request.
 * @returns The redirect.
 */
export function rootRedirect({ request }: { request: Request }): Response {
  const thread = new URL(request.url).searchParams.get('thread');
  return redirect(paths.chat(thread === null || thread === '' ? null : thread));
}

/**
 * Sends `/audit` to the activity page with the same query string.
 *
 * @param args - The request.
 * @returns The redirect.
 */
export function auditRedirect({ request }: { request: Request }): Response {
  return redirect(`${paths.activity()}${new URL(request.url).search}`);
}

const SECTION_ROUTES: Readonly<Record<SectionId, readonly RouteObject[]>> = {
  chat: [
    {
      Component: LegacyFillPage,
      children: [
        { path: 'chat/:threadId?', lazy: page(() => import('../features/chat/ChatPage')) },
      ],
    },
  ],
  overview: [
    { path: 'overview', lazy: page(() => import('../features/overview/OverviewPage')) },
  ],
  agents: [
    {
      Component: LegacyPage,
      children: [{ path: 'agents', lazy: page(() => import('../features/agents/AgentsPage')) }],
    },
  ],
  activity: [
    {
      Component: LegacyPage,
      children: [{ path: 'activity', lazy: page(() => import('../features/audit/AuditPage')) }],
    },
    { path: 'audit', loader: auditRedirect },
  ],
  scopes: [
    {
      Component: LegacyPage,
      children: [{ path: 'scopes', lazy: page(() => import('../features/scopes/ScopesPage')) }],
    },
  ],
  budgets: [
    {
      Component: LegacyPage,
      children: [{ path: 'budgets', lazy: page(() => import('../features/budgets/BudgetsPage')) }],
    },
  ],
  constraints: [
    {
      Component: LegacyPage,
      children: [
        {
          path: 'constraints',
          lazy: page(() => import('../features/constraints/ConstraintsPage')),
        },
      ],
    },
  ],
  settings: [
    { path: 'settings', lazy: page(() => import('../features/settings/SettingsPage')) },
  ],
};

/**
 * Builds the route table for a build mode.
 *
 * @param mode - The build's mode, which picks the sections.
 * @returns The routes.
 */
export function createRoutes(mode: UiMode): RouteObject[] {
  const sections = navigationFor(mode).flatMap((item) => SECTION_ROUTES[item.id]);
  return [
    {
      path: '/',
      Component: AppShell,
      ErrorBoundary: RouteErrorElement,
      children: [
        { index: true, loader: rootRedirect },
        {
          ErrorBoundary: RouteErrorElement,
          children: [...sections, { path: '*', Component: NotFound }],
        },
      ],
    },
  ];
}

/**
 * Builds the browser router for a build mode.
 *
 * @param mode - The build's mode.
 * @returns The router.
 */
export function createAppRouter(mode: UiMode): ReturnType<typeof createBrowserRouter> {
  return createBrowserRouter(createRoutes(mode));
}
