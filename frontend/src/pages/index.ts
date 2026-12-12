/**
 * The section registry: the page each navigation section renders, loaded on demand.
 */

import { lazyWithRecovery, type RecoverableLazy } from '../vendor/webbpulse-app-shell/src';

import type { SectionId } from '../navigation';
import type { PageProps } from './PageProps';

/** The page component for every section, keyed by section. */
export const SECTION_PAGES: Readonly<Record<SectionId, RecoverableLazy<PageProps>>> = {
  chat: lazyWithRecovery(() => import('./ChatPage')),
  scopes: lazyWithRecovery(() => import('./ScopesPage')),
  budgets: lazyWithRecovery(() => import('./BudgetsPage')),
  agents: lazyWithRecovery(() => import('./AgentsPage')),
  audit: lazyWithRecovery(() => import('./AuditPage')),
  constraints: lazyWithRecovery(() => import('./ConstraintsPage')),
};
