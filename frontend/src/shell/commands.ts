/**
 * The command palette's command registry. The shell registers navigation and
 * global actions; a feature registers its own commands while it is mounted
 * with {@link useRegisterCommands}.
 */

import { createContext, useContext, useEffect, useSyncExternalStore } from 'react';
import type { IconType } from 'react-icons';

/** The palette heading a command is listed under, in display order. */
export const COMMAND_SECTIONS = [
  'Actions',
  'Navigation',
  'Conversations',
  'Agents',
  'Scopes',
] as const;

/** A palette heading. */
export type CommandSection = (typeof COMMAND_SECTIONS)[number];

/** One command in the palette. */
export interface PaletteCommand {
  /** Unique id across the palette. */
  id: string;
  /** What the palette shows and matches. */
  label: string;
  /** The heading it is listed under. */
  section: CommandSection;
  /** Runs the command; the palette closes first. */
  run: () => void;
  /** Extra words it matches. */
  keywords?: readonly string[];
  /** Secondary text shown after the label. */
  detail?: string;
  /** The key spec of an equivalent shortcut, shown at the right. */
  shortcut?: string;
  /** The icon. */
  icon?: IconType;
}

/** The live set of palette commands. */
export interface CommandRegistry {
  /** Adds commands and returns a function that removes them. */
  add: (commands: readonly PaletteCommand[]) => () => void;
  /** Every command, earliest registration first. */
  list: () => readonly PaletteCommand[];
  /** Subscribes to changes; returns the unsubscribe function. */
  subscribe: (listener: () => void) => () => void;
}

/**
 * Builds an empty command registry.
 *
 * @returns The registry.
 */
export function createCommandRegistry(): CommandRegistry {
  const groups = new Map<symbol, readonly PaletteCommand[]>();
  const listeners = new Set<() => void>();
  let snapshot: readonly PaletteCommand[] = [];

  const publish = (): void => {
    snapshot = [...groups.values()].flat();
    for (const listener of listeners) {
      listener();
    }
  };

  return {
    add: (commands) => {
      const token = Symbol('commands');
      groups.set(token, commands);
      publish();
      return () => {
        groups.delete(token);
        publish();
      };
    },
    list: () => snapshot,
    subscribe: (listener) => {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
  };
}

/** What the palette provider shares. */
export interface CommandContextValue {
  /** The live registry. */
  registry: CommandRegistry;
  /** Whether the palette is open. */
  open: boolean;
  /** Opens or closes the palette. */
  setOpen: (open: boolean) => void;
}

const fallback: CommandContextValue = {
  registry: createCommandRegistry(),
  open: false,
  setOpen: () => undefined,
};

/** The palette context; null outside a provider. */
export const CommandContext = createContext<CommandContextValue | null>(null);

/**
 * Reads the palette context, falling back to an inert one outside a provider.
 *
 * @returns The context value.
 */
export function usePalette(): CommandContextValue {
  return useContext(CommandContext) ?? fallback;
}

/**
 * Registers palette commands while the calling component is mounted. Pass a
 * memoized array: a new array re-registers.
 *
 * @param commands - The commands.
 */
export function useRegisterCommands(commands: readonly PaletteCommand[]): void {
  const { registry } = usePalette();
  useEffect(() => registry.add(commands), [registry, commands]);
}

/**
 * Reads every registered palette command, re-rendering when they change.
 *
 * @returns The commands.
 */
export function usePaletteCommands(): readonly PaletteCommand[] {
  const { registry } = usePalette();
  return useSyncExternalStore(registry.subscribe, registry.list, registry.list);
}

/**
 * Filters and orders commands for a query. Every word of the query must
 * appear in the label, detail or keywords; label prefix matches rank first. A
 * leading `>` narrows to actions.
 *
 * @param commands - The commands.
 * @param query - What was typed.
 * @returns The matching commands, by section and then by rank.
 */
export function filterCommands(
  commands: readonly PaletteCommand[],
  query: string,
): readonly PaletteCommand[] {
  let text = query.trim().toLowerCase();
  let pool = commands;
  if (text.startsWith('>')) {
    text = text.slice(1).trim();
    pool = commands.filter((command) => command.section === 'Actions');
  }
  const words = text.split(/\s+/).filter(Boolean);
  const scored = pool
    .map((command, index) => {
      const label = command.label.toLowerCase();
      const haystack = [label, command.detail ?? '', ...(command.keywords ?? [])]
        .join(' ')
        .toLowerCase();
      const matches = words.every((word) => haystack.includes(word));
      const rank = words.length === 0 ? 0 : label.startsWith(words[0] ?? '') ? 0 : 1;
      return { command, index, matches, rank };
    })
    .filter((entry) => entry.matches);
  scored.sort(
    (a, b) =>
      COMMAND_SECTIONS.indexOf(a.command.section) - COMMAND_SECTIONS.indexOf(b.command.section) ||
      a.rank - b.rank ||
      a.index - b.index,
  );
  return scored.map((entry) => entry.command);
}
