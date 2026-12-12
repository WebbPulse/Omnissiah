/**
 * The agents screen over an injected API client, so tests can drive it with a fake.
 */

import { useCallback, useEffect, useState, type ReactElement } from 'react';

import { Spinner } from '../../vendor/webbpulse-ui/src';
import { agentFromHash, agentRowId } from '../audit/links';
import { AgentsTable } from './AgentsTable';
import type { AgentAction, AgentsApi } from '../../api/agents';
import { SpendSummaryView } from './SpendSummaryView';
import { POLL_INTERVAL_MS, useAgentsData } from './useAgentsData';

/** Props for {@link AgentsScreen}. */
export interface AgentsScreenProps {
  /** The agents API client. */
  api: AgentsApi;
  /** The polling interval. */
  intervalMs?: number;
}

/**
 * Renders the spend header, the kill switch banner, and the agents table, and
 * runs wake, pause and resume through the same control paths as the CLI.
 *
 * @param props - The API client and polling interval.
 * @returns The screen.
 */
export function AgentsScreen({
  api,
  intervalMs = POLL_INTERVAL_MS,
}: AgentsScreenProps): ReactElement {
  const { agents, spend, latest, error, refresh } = useAgentsData(api, intervalMs);
  const [busy, setBusy] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const loaded = agents !== null;

  useEffect(() => {
    const target = agentFromHash(window.location.hash);
    if (!loaded || target === null) {
      return;
    }
    const row = document.getElementById(agentRowId(target));
    if (row !== null && typeof row.scrollIntoView === 'function') {
      row.scrollIntoView({ block: 'center' });
    }
  }, [loaded]);

  const run = useCallback(
    (agentId: string, action: AgentAction): void => {
      setBusy(agentId);
      setActionError(null);
      setNotice(null);
      const request =
        action === 'wake'
          ? api.wake(agentId).then(() => `Queued a wake for ${agentId}.`)
          : api[action](agentId).then((change) =>
              change.changed.length === 0
                ? `${agentId} was already ${change.paused ? 'paused' : 'not paused'}.`
                : `${change.paused ? 'Paused' : 'Resumed'} ${agentId}.`,
            );
      void request
        .then((message) => {
          setNotice(message);
          return refresh();
        })
        .catch((failure: unknown) => {
          setActionError(failure instanceof Error ? failure.message : `The ${action} failed.`);
        })
        .finally(() => {
          setBusy(null);
        });
    },
    [api, refresh],
  );

  return (
    <section aria-labelledby="agents-heading">
      <h2 id="agents-heading">Agents</h2>
      <p>Per-scope caps are not shown yet; spend is measured against the global daily cap.</p>
      {error === null ? null : <p role="alert">Could not read the agents: {error}</p>}
      {actionError === null ? null : <p role="alert">{actionError}</p>}
      {notice === null ? null : <p role="status">{notice}</p>}
      {agents?.kill_switch ? (
        <p role="alert">
          The kill switch is engaged ({agents.kill_switch.reason}). No agent will start a turn.
        </p>
      ) : null}
      {spend === null || agents === null ? null : (
        <SpendSummaryView spend={spend} now={agents.as_of} />
      )}
      {agents === null ? (
        error === null ? (
          <Spinner label="Loading agents…" showLabel />
        ) : null
      ) : agents.agents.length === 0 ? (
        <p>
          No SMEs yet: <code>omnissiah up</code> creates them from the manifest.
        </p>
      ) : (
        <AgentsTable
          agents={agents.agents}
          latest={latest}
          now={agents.as_of}
          busy={busy}
          onAction={run}
        />
      )}
    </section>
  );
}
