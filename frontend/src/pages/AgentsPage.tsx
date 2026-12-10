/**
 * The agents page: every SME's status, today's spend, and wake, pause and resume.
 */

import { useMemo, type ReactElement } from 'react';

import { loadOmnissiahConfig } from '../config';
import { createAgentsApi } from './agents/api';
import { AgentsScreen } from './agents/AgentsScreen';

/**
 * Renders the agents screen against the configured API.
 *
 * @returns The page.
 */
export default function AgentsPage(): ReactElement {
  const api = useMemo(
    () => createAgentsApi({ baseUrl: loadOmnissiahConfig(import.meta.env).apiBaseUrl }),
    [],
  );
  return <AgentsScreen api={api} />;
}
