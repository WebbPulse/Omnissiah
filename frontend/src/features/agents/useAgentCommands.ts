/**
 * Palette commands to pause, resume and wake each agent.
 */

import { useMemo } from 'react';
import { FiPause, FiPlay, FiZap } from 'react-icons/fi';

import type { Agent } from '../../api/agents';
import { useRegisterCommands, type PaletteCommand } from '../../shell/commands';
import { canPause, canWake, type AgentActions } from './useAgentActions';

/**
 * Builds the palette commands for some agents.
 *
 * @param agents - The agents.
 * @param actions - The agent actions.
 * @param onWake - Opens the wake dialog for an agent.
 * @returns One pause or resume command and one wake command per agent.
 */
export function agentCommands(
  agents: readonly Agent[],
  actions: Pick<AgentActions, 'pause' | 'resume'>,
  onWake: (agent: Agent) => void,
): PaletteCommand[] {
  const commands: PaletteCommand[] = [];
  for (const agent of agents) {
    const keywords = [agent.agent_id, ...agent.scope_ids];
    if (canPause(agent)) {
      commands.push({
        id: `agent-pause-${agent.agent_id}`,
        label: `Pause ${agent.name}`,
        section: 'Agents',
        detail: agent.agent_id,
        keywords,
        shortcut: 'p',
        icon: FiPause,
        run: () => {
          void actions.pause(agent);
        },
      });
    } else if (agent.status === 'paused') {
      commands.push({
        id: `agent-resume-${agent.agent_id}`,
        label: `Resume ${agent.name}`,
        section: 'Agents',
        detail: agent.agent_id,
        keywords,
        shortcut: 'p',
        icon: FiPlay,
        run: () => {
          void actions.resume(agent);
        },
      });
    }
    if (canWake(agent)) {
      commands.push({
        id: `agent-wake-${agent.agent_id}`,
        label: `Wake ${agent.name}`,
        section: 'Agents',
        detail: agent.agent_id,
        keywords,
        shortcut: 'w',
        icon: FiZap,
        run: () => {
          onWake(agent);
        },
      });
    }
  }
  return commands;
}

/**
 * Registers pause, resume and wake commands for some agents while mounted.
 *
 * @param agents - The agents.
 * @param actions - The agent actions.
 * @param onWake - Opens the wake dialog for an agent.
 */
export function useAgentCommands(
  agents: readonly Agent[],
  actions: AgentActions,
  onWake: (agent: Agent) => void,
): void {
  const { pause, resume } = actions;
  const commands = useMemo(
    () => agentCommands(agents, { pause, resume }, onWake),
    [agents, pause, resume, onWake],
  );
  useRegisterCommands(commands);
}
