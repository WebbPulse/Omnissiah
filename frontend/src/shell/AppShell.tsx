/**
 * The application shell: the sidebar, the top bar with its breadcrumb trail
 * and page actions, the banners, the routed page, the inspector column and
 * the overlays (command palette, shortcut reference, ended session). It is the
 * root route's element, so every page renders inside it.
 */

import { useCallback, useMemo, useState, type ReactElement } from 'react';
import { Outlet, useLocation } from 'react-router-dom';

import { sidebarCollapsedStore, usePreference } from '../app/preferences';
import { navigationFor, sectionAt } from '../app/routes';
import { useAppConfig } from '../data/apis';
import { ToastProvider } from '../vendor/webbpulse-ui/src';
import { ConnectionBanner, KillSwitchBanner, SessionExpired } from './Banners';
import { CommandPalette, CommandProvider } from './CommandPalette';
import { usePalette } from './commands';
import { useGlobalCommands } from './globalCommands';
import { ShellSlotsContext, type Crumb, type ShellSlotsValue } from './shellSlots';
import { ShortcutHelp } from './shortcuts/ShortcutHelp';
import { ShortcutProvider } from './shortcuts/ShortcutProvider';
import { useShortcutContext } from './shortcuts/context';
import { Sidebar } from './Sidebar';
import { TopBar } from './TopBar';

/**
 * Lays out the shell inside its providers.
 *
 * @returns The frame.
 */
function ShellFrame(): ReactElement {
  const config = useAppConfig();
  const items = useMemo(() => navigationFor(config.mode), [config.mode]);
  const { pathname } = useLocation();
  const section = sectionAt(items, pathname);
  const [collapsed, setCollapsed] = usePreference(sidebarCollapsedStore);
  const { open: paletteOpen, setOpen: setPaletteOpen } = usePalette();
  const { setHelpOpen } = useShortcutContext();

  const [actionsTarget, setActionsTarget] = useState<HTMLDivElement | null>(null);
  const [inspectorTarget, setInspectorTarget] = useState<HTMLDivElement | null>(null);
  const [inspectorCount, setInspectorCount] = useState(0);
  const [pageCrumbs, setPageCrumbs] = useState<readonly Crumb[] | null>(null);

  const claimInspector = useCallback(() => {
    setInspectorCount((count) => count + 1);
    return () => {
      setInspectorCount((count) => count - 1);
    };
  }, []);

  const slots = useMemo<ShellSlotsValue>(
    () => ({
      actionsTarget,
      inspectorTarget,
      claimInspector,
      setBreadcrumbs: setPageCrumbs,
    }),
    [actionsTarget, inspectorTarget, claimInspector],
  );

  const crumbs = useMemo<readonly Crumb[]>(() => {
    const head: Crumb[] = section === null ? [] : [{ label: section.label, to: section.path }];
    return [...head, ...(pageCrumbs ?? [])];
  }, [section, pageCrumbs]);

  const toggleSidebar = useCallback(() => {
    setCollapsed(!sidebarCollapsedStore.get());
  }, [setCollapsed]);

  useGlobalCommands({ items, paletteOpen, setPaletteOpen, toggleSidebar });

  return (
    <ShellSlotsContext value={slots}>
      <div className="flex h-full min-h-0 overflow-hidden bg-app text-text">
        <Sidebar
          appName={config.appName}
          items={items}
          collapsed={collapsed}
          onToggleCollapsed={toggleSidebar}
        />
        <div className="flex min-w-0 flex-1 flex-col">
          <KillSwitchBanner />
          <ConnectionBanner />
          <TopBar
            crumbs={crumbs}
            actionsRef={setActionsTarget}
            onOpenPalette={() => {
              setPaletteOpen(true);
            }}
            onOpenHelp={() => {
              setHelpOpen(true);
            }}
          />
          <div className="flex min-h-0 flex-1">
            <main id="main" className="min-w-0 flex-1 overflow-auto">
              <Outlet />
            </main>
            <aside
              aria-label="Inspector"
              hidden={inspectorCount === 0}
              className="w-(--layout-inspector) shrink-0 overflow-auto border-l border-line bg-surface"
            >
              <div ref={setInspectorTarget} />
            </aside>
          </div>
        </div>
      </div>
      <SessionExpired />
      <CommandPalette />
      <ShortcutHelp />
    </ShellSlotsContext>
  );
}

/**
 * The root layout: providers for toasts, shortcuts and the palette around the frame.
 *
 * @returns The shell.
 */
export function AppShell(): ReactElement {
  return (
    <ToastProvider>
      <ShortcutProvider>
        <CommandProvider>
          <ShellFrame />
        </CommandProvider>
      </ShortcutProvider>
    </ToastProvider>
  );
}
