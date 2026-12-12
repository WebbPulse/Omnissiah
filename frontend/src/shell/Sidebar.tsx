/**
 * The sidebar: the product mark, the primary navigation, recent
 * conversations, and a footer with today's spend, server health and settings.
 * Collapsed, it narrows to an icon rail.
 */

import type { ReactElement } from 'react';
import { FiChevronsLeft, FiChevronsRight, FiPlus } from 'react-icons/fi';
import { NavLink, useMatch } from 'react-router-dom';

import { paths } from '../app/paths';
import { NAV_GROUP_LABELS, type NavGroup, type NavItem } from '../app/routes';
import { useHealthQuery, useSpendQuery, useThreadsQuery } from '../data/queries';
import { Money, ProgressBar, Shortcut, StatusDot, Wordmark } from '../ui';
import { cn } from '../vendor/webbpulse-ui/src';

const RECENT_CONVERSATIONS = 8;

/** Props for {@link Sidebar}. */
export interface SidebarProps {
  /** The product name. */
  appName: string;
  /** The sections this build shows. */
  items: readonly NavItem[];
  /** Whether it is collapsed to an icon rail. */
  collapsed: boolean;
  /** Collapses or expands it. */
  onToggleCollapsed: () => void;
}

/**
 * The class names for a sidebar row link.
 *
 * @param active - Whether it is the current location.
 * @param collapsed - Whether the sidebar is a rail.
 * @returns The class names.
 */
function rowClass(active: boolean, collapsed: boolean): string {
  return cn(
    'flex h-7 items-center gap-2.5 rounded-md px-2 text-sm text-text-muted',
    'hover:bg-hover hover:text-text',
    active && 'bg-press font-medium text-text',
    collapsed && 'justify-center px-0',
  );
}

/** Props for {@link NavRow}. */
interface NavRowProps {
  item: NavItem;
  collapsed: boolean;
}

/**
 * Renders one section link.
 *
 * @param props - The section and whether the sidebar is a rail.
 * @returns The link.
 */
function NavRow({ item, collapsed }: NavRowProps): ReactElement {
  const Icon = item.icon;
  return (
    <NavLink
      to={item.path}
      title={collapsed ? item.label : undefined}
      className={({ isActive }) => rowClass(isActive, collapsed)}
    >
      <Icon aria-hidden className="size-4 shrink-0" />
      <span className={collapsed ? 'sr-only' : 'truncate'}>{item.label}</span>
    </NavLink>
  );
}

/** Props for {@link Conversations}. */
interface ConversationsProps {
  collapsed: boolean;
}

/**
 * Lists the most recent conversations with a button for a new one.
 *
 * @param props - Whether the sidebar is a rail.
 * @returns The list, or nothing when collapsed.
 */
function Conversations({ collapsed }: ConversationsProps): ReactElement | null {
  const threads = useThreadsQuery();
  const threadId = useMatch('/chat/:threadId')?.params.threadId;
  if (collapsed) {
    return null;
  }
  const recent = (threads.data ?? []).slice(0, RECENT_CONVERSATIONS);
  return (
    <section aria-label="Recent conversations" className="mt-4 flex min-h-0 flex-col">
      <div className="flex h-7 items-center justify-between px-2">
        <span className="text-xs font-medium text-text-faint">Conversations</span>
        <NavLink
          to={paths.chat()}
          end
          aria-label="New conversation"
          title="New conversation"
          className="rounded-sm p-1 text-text-faint hover:bg-hover hover:text-text"
        >
          <FiPlus aria-hidden className="size-3.5" />
        </NavLink>
      </div>
      <ul className="flex min-h-0 flex-col gap-px overflow-y-auto">
        {recent.map((thread) => (
          <li key={thread.id}>
            <NavLink to={paths.chat(thread.id)} className={rowClass(thread.id === threadId, false)}>
              <span className="truncate">
                {thread.title === '' ? 'Untitled conversation' : thread.title}
              </span>
            </NavLink>
          </li>
        ))}
      </ul>
    </section>
  );
}

/** Props for {@link SidebarFooter}. */
interface SidebarFooterProps {
  settings: NavItem | undefined;
  collapsed: boolean;
  onToggleCollapsed: () => void;
}

/**
 * Renders today's spend, server health, settings and the collapse toggle.
 *
 * @param props - The settings section, rail state and toggle.
 * @returns The footer.
 */
function SidebarFooter({
  settings,
  collapsed,
  onToggleCollapsed,
}: SidebarFooterProps): ReactElement {
  const spend = useSpendQuery();
  const health = useHealthQuery();
  const healthy = health.data !== null && health.error === null;
  const cap = spend.data?.cap.daily_budget_usd ?? null;
  const ToggleIcon = collapsed ? FiChevronsRight : FiChevronsLeft;

  return (
    <div className="flex flex-col gap-2 border-t border-line p-2">
      {!collapsed && spend.data !== null && (
        <div className="flex flex-col gap-1.5 px-2 py-1">
          <div className="flex items-baseline justify-between text-xs">
            <span className="text-text-faint">Spent today</span>
            <span className="text-text-muted">
              <Money amount={spend.data.spent_usd} />
              {cap !== null && (
                <span className="text-text-faint">
                  {' / '}
                  <Money amount={cap} />
                </span>
              )}
            </span>
          </div>
          {cap !== null && (
            <ProgressBar
              value={spend.data.spent_usd}
              max={cap}
              label="Spend against the daily cap"
            />
          )}
        </div>
      )}
      <div className={cn('flex items-center gap-1', collapsed && 'flex-col')}>
        {settings !== undefined && (
          <div className="min-w-0 flex-1">
            <NavRow item={settings} collapsed={collapsed} />
          </div>
        )}
        <span
          className="flex size-7 items-center justify-center"
          title={healthy ? 'Server connected' : 'Server not reachable'}
        >
          <StatusDot
            tone={healthy ? 'success' : health.isLoading ? 'muted' : 'danger'}
            label={healthy ? 'Server connected' : 'Server not reachable'}
          />
        </span>
        <button
          type="button"
          onClick={onToggleCollapsed}
          aria-label={collapsed ? 'Expand sidebar' : 'Collapse sidebar'}
          title={collapsed ? 'Expand sidebar' : 'Collapse sidebar'}
          className="flex size-7 items-center justify-center rounded-md text-text-faint hover:bg-hover hover:text-text"
        >
          <ToggleIcon aria-hidden className="size-4" />
        </button>
      </div>
    </div>
  );
}

/**
 * Renders the sidebar.
 *
 * @param props - The product name, sections, rail state and toggle.
 * @returns The sidebar.
 */
export function Sidebar({
  appName,
  items,
  collapsed,
  onToggleCollapsed,
}: SidebarProps): ReactElement {
  const groups: readonly NavGroup[] = ['main', 'governance'];
  const settings = items.find((item) => item.group === 'footer');

  return (
    <aside
      aria-label="Sidebar"
      className={cn(
        'flex h-full shrink-0 flex-col border-r border-line bg-bg',
        collapsed ? 'w-(--layout-rail)' : 'w-(--layout-sidebar)',
      )}
    >
      <div
        className={cn(
          'flex h-(--layout-topbar) shrink-0 items-center px-3',
          collapsed && 'justify-center px-0',
        )}
      >
        <Wordmark name={appName} compact={collapsed} />
        {!collapsed && <Shortcut keys="mod+k" className="ml-auto opacity-70" />}
      </div>
      <div className="flex min-h-0 flex-1 flex-col overflow-y-auto px-2 py-1">
        <nav aria-label="Primary" className="flex flex-col gap-4">
          {groups.map((group) => {
            const groupItems = items.filter((item) => item.group === group);
            if (groupItems.length === 0) {
              return null;
            }
            const heading = NAV_GROUP_LABELS[group];
            return (
              <div key={group} className="flex flex-col gap-px">
                {heading !== null && !collapsed && (
                  <span className="flex h-7 items-center px-2 text-xs font-medium text-text-faint">
                    {heading}
                  </span>
                )}
                {groupItems.map((item) => (
                  <NavRow key={item.id} item={item} collapsed={collapsed} />
                ))}
              </div>
            );
          })}
        </nav>
        <Conversations collapsed={collapsed} />
      </div>
      <SidebarFooter
        settings={settings}
        collapsed={collapsed}
        onToggleCollapsed={onToggleCollapsed}
      />
    </aside>
  );
}
