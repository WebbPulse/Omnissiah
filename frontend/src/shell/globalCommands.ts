/**
 * The shell's own shortcuts and palette commands: open the palette and the
 * shortcut reference, toggle the sidebar, go to each section, start a new
 * conversation, and switch theme and density.
 */

import { useEffect, useMemo } from 'react';
import { FiCommand, FiLayers, FiMoon, FiPlus, FiSidebar } from 'react-icons/fi';
import { useNavigate } from 'react-router-dom';

import { paths } from '../app/paths';
import { densityStore, themeStore } from '../app/preferences';
import type { NavItem } from '../app/routes';
import { useRegisterCommands, type PaletteCommand } from './commands';
import { parseKeys } from './shortcuts/registry';
import { useShortcut, useShortcutContext } from './shortcuts/context';

/** What the shell hands the global shortcuts. */
export interface GlobalCommandOptions {
  /** The sections this build shows. */
  items: readonly NavItem[];
  /** Opens or closes the palette. */
  setPaletteOpen: (open: boolean) => void;
  /** Whether the palette is open. */
  paletteOpen: boolean;
  /** Collapses or expands the sidebar. */
  toggleSidebar: () => void;
}

/**
 * Registers the shell's shortcuts and palette commands.
 *
 * @param options - The sections, palette state and sidebar toggle.
 */
export function useGlobalCommands({
  items,
  setPaletteOpen,
  paletteOpen,
  toggleSidebar,
}: GlobalCommandOptions): void {
  const navigate = useNavigate();
  const { registry, setHelpOpen } = useShortcutContext();

  useShortcut(
    'mod+k',
    () => {
      setPaletteOpen(!paletteOpen);
    },
    { label: 'Open the command palette', scope: 'General', allowInInput: true },
  );
  useShortcut(
    '?',
    () => {
      setHelpOpen(true);
    },
    { label: 'Show keyboard shortcuts', scope: 'General' },
  );
  useShortcut('[', toggleSidebar, { label: 'Collapse or expand the sidebar', scope: 'General' });
  useShortcut(
    'c',
    () => {
      void navigate(paths.chat());
    },
    { label: 'New conversation', scope: 'Chat' },
  );

  useEffect(() => {
    const removers = items.flatMap((item) => {
      if (item.goKey === null) {
        return [];
      }
      const keys = `g ${item.goKey}`;
      return [
        registry.add({
          id: `go:${item.id}`,
          keys,
          steps: parseKeys(keys),
          label: `Go to ${item.label}`,
          scope: 'Navigation',
          allowInInput: false,
          run: () => {
            void navigate(item.path);
          },
        }),
      ];
    });
    return () => {
      for (const remove of removers) {
        remove();
      }
    };
  }, [items, registry, navigate]);

  const commands = useMemo<readonly PaletteCommand[]>(
    () => [
      {
        id: 'action:new-conversation',
        label: 'New conversation',
        section: 'Actions',
        icon: FiPlus,
        shortcut: 'c',
        run: () => {
          void navigate(paths.chat());
        },
      },
      {
        id: 'action:theme',
        label: 'Switch theme',
        section: 'Actions',
        keywords: ['dark', 'light', 'appearance'],
        icon: FiMoon,
        run: () => {
          themeStore.toggle();
        },
      },
      {
        id: 'action:density',
        label: 'Switch density',
        section: 'Actions',
        keywords: ['compact', 'comfortable'],
        icon: FiLayers,
        run: () => {
          densityStore.set(densityStore.get() === 'compact' ? 'comfortable' : 'compact');
        },
      },
      {
        id: 'action:sidebar',
        label: 'Collapse or expand the sidebar',
        section: 'Actions',
        icon: FiSidebar,
        shortcut: '[',
        run: toggleSidebar,
      },
      {
        id: 'action:shortcuts',
        label: 'Show keyboard shortcuts',
        section: 'Actions',
        icon: FiCommand,
        shortcut: '?',
        run: () => {
          setHelpOpen(true);
        },
      },
      ...items.map(
        (item): PaletteCommand => ({
          id: `go:${item.id}`,
          label: `Go to ${item.label}`,
          section: 'Navigation',
          icon: item.icon,
          ...(item.goKey === null ? {} : { shortcut: `g ${item.goKey}` }),
          run: () => {
            void navigate(item.path);
          },
        }),
      ),
    ],
    [items, navigate, toggleSidebar, setHelpOpen],
  );
  useRegisterCommands(commands);
}
