/**
 * The section registry: the page each navigation section renders, loaded on demand.
 */

import { lazyWithRecovery, type RecoverableLazy } from '../vendor/webbpulse-app-shell/src';

import type { SectionId } from '../navigation';
import type { PageProps } from './PageProps';

/** The page component for every section, keyed by section. */
export const SECTION_PAGES: Readonly<Record<SectionId, RecoverableLazy<PageProps>>> = {
  chat: lazyWithRecovery(() => import('../features/chat/ChatPage')),
  scopes: lazyWithRecovery(() => import('../features/scopes/ScopesPage')),
  budgets: lazyWithRecovery(() => import('../features/budgets/BudgetsPage')),
  agents: lazyWithRecovery(() => import('../features/agents/AgentsPage')),
  audit: lazyWithRecovery(() => import('../features/audit/AuditPage')),
  constraints: lazyWithRecovery(() => import('../features/constraints/ConstraintsPage')),
};
