/**
 * The command palette (`mod+k`) and the provider that holds its registry and
 * open state. Registered commands are joined by conversations, agents and
 * scopes, fetched only while the palette is open.
 */

import { useMemo, useState, type ReactElement, type ReactNode } from 'react';
import { FiCpu, FiLayers, FiMessageSquare } from 'react-icons/fi';
import { useNavigate } from 'react-router-dom';

import { paths } from '../app/paths';
import { useAgentsQuery, useScopesQuery, useThreadsQuery } from '../data/queries';
import { ComboboxList, Dialog, type ComboboxOption } from '../vendor/webbpulse-ui/src';
import {
  CommandContext,
  createCommandRegistry,
  filterCommands,
  usePalette,
  usePaletteCommands,
  type CommandContextValue,
  type CommandRegistry,
  type PaletteCommand,
} from './commands';

/** Props for {@link CommandProvider}. */
export interface CommandProviderProps {
  /** The registry to use; a fresh one by default. Tests pass their own. */
  registry?: CommandRegistry;
  /** The tree that registers commands. */
  children: ReactNode;
}

/**
 * Provides the palette's registry and open state.
 *
 * @param props - The registry and children.
 * @returns The provider.
 */
export function CommandProvider({ registry, children }: CommandProviderProps): ReactElement {
  const [ownRegistry] = useState(createCommandRegistry);
  const [open, setOpen] = useState(false);
  const active = registry ?? ownRegistry;
  const value = useMemo<CommandContextValue>(
    () => ({ registry: active, open, setOpen }),
    [active, open],
  );
  return <CommandContext value={value}>{children}</CommandContext>;
}

const ENTITY_LIMIT = 8;

/**
 * Builds the conversation, agent and scope commands, fetching only while open.
 *
 * @param open - Whether the palette is open.
 * @returns The commands.
 */
function useEntityCommands(open: boolean): readonly PaletteCommand[] {
  const navigate = useNavigate();
  const threads = useThreadsQuery({ enabled: open });
  const agents = useAgentsQuery({ enabled: open });
  const scopes = useScopesQuery({ enabled: open });

  return useMemo(() => {
    const commands: PaletteCommand[] = [];
    for (const thread of threads.data ?? []) {
      commands.push({
        id: `thread:${thread.id}`,
        label: thread.title === '' ? 'Untitled conversation' : thread.title,
        section: 'Conversations',
        icon: FiMessageSquare,
        run: () => {
          void navigate(paths.chat(thread.id));
        },
      });
    }
    for (const agent of agents.data?.agents ?? []) {
      commands.push({
        id: `agent:${agent.agent_id}`,
        label: agent.name,
        section: 'Agents',
        detail: agent.status,
        keywords: [agent.agent_id, ...agent.scope_ids],
        icon: FiCpu,
        run: () => {
          void navigate(paths.agent(agent.agent_id));
        },
      });
    }
    for (const scope of scopes.data?.scopes ?? []) {
      commands.push({
        id: `scope:${scope.scope_id}`,
        label: scope.scope_id,
        section: 'Scopes',
        detail: scope.tracker,
        keywords: [scope.description],
        icon: FiLayers,
        run: () => {
          void navigate(paths.scope(scope.scope_id));
        },
      });
    }
    return commands;
  }, [threads.data, agents.data, scopes.data, navigate]);
}

/**
 * Caps each entity section so the palette stays short.
 *
 * @param commands - The filtered commands.
 * @returns The commands with at most a few per entity section.
 */
function capEntities(commands: readonly PaletteCommand[]): readonly PaletteCommand[] {
  const counts = new Map<string, number>();
  return commands.filter((command) => {
    if (command.section === 'Actions' || command.section === 'Navigation') {
      return true;
    }
    const count = (counts.get(command.section) ?? 0) + 1;
    counts.set(command.section, count);
    return count <= ENTITY_LIMIT;
  });
}

/**
 * The palette body, mounted only while open so its query resets on close.
 *
 * @returns The search field and results.
 */
function PaletteBody(): ReactElement {
  const { open, setOpen } = usePalette();
  const registered = usePaletteCommands();
  const entities = useEntityCommands(open);
  const [query, setQuery] = useState('');

  const results = useMemo(
    () => capEntities(filterCommands([...registered, ...entities], query)),
    [registered, entities, query],
  );

  const options = useMemo<readonly ComboboxOption[]>(
    () =>
      results.map((command) => {
        const Icon = command.icon;
        return {
          value: command.id,
          label: command.label,
          group: command.section,
          detail: command.detail,
          icon: Icon === undefined ? undefined : <Icon aria-hidden className="size-3.5" />,
        };
      }),
    [results],
  );

  const onSelect = (id: string): void => {
    const command = results.find((candidate) => candidate.id === id);
    setOpen(false);
    command?.run();
  };

  return (
    <ComboboxList
      label="Command"
      options={options}
      selected={[]}
      onSelect={onSelect}
      filter={false}
      onQueryChange={setQuery}
      placeholder="Type a command or search"
      emptyMessage="No matches"
      autoFocus
    />
  );
}

/**
 * The command palette dialog.
 *
 * @returns The dialog.
 */
export function CommandPalette(): ReactElement {
  const { open, setOpen } = usePalette();
  return (
    <Dialog
      open={open}
      onOpenChange={setOpen}
      title="Command palette"
      hideTitle
      hideClose
      size="lg"
    >
      {open && <PaletteBody />}
    </Dialog>
  );
}
