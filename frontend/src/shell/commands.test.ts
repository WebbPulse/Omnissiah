import { describe, expect, it } from 'vitest';

import { filterCommands, type PaletteCommand } from './commands';

function command(id: string, label: string, section: PaletteCommand['section']): PaletteCommand {
  return { id, label, section, run: () => undefined };
}

const COMMANDS: readonly PaletteCommand[] = [
  command('nav-agents', 'Go to agents', 'Navigation'),
  command('theme', 'Switch theme', 'Actions'),
  { ...command('new', 'New conversation', 'Actions'), keywords: ['chat'] },
  command('agent-car', 'project-CAR', 'Agents'),
];

describe('filterCommands', () => {
  it('lists everything by section for an empty query', () => {
    expect(filterCommands(COMMANDS, '').map((c) => c.id)).toEqual([
      'theme',
      'new',
      'nav-agents',
      'agent-car',
    ]);
  });

  it('matches every word against labels and keywords', () => {
    expect(filterCommands(COMMANDS, 'chat').map((c) => c.id)).toEqual(['new']);
    expect(filterCommands(COMMANDS, 'go agents').map((c) => c.id)).toEqual(['nav-agents']);
  });

  it('narrows to actions after a leading >', () => {
    expect(filterCommands(COMMANDS, '> ').map((c) => c.id)).toEqual(['theme', 'new']);
    expect(filterCommands(COMMANDS, '>agents')).toEqual([]);
  });
});
