/**
 * The agents page: every SME's status, today's spend, and wake, pause and resume.
 */

import type { ReactElement } from 'react';

import { useApis } from '../../data/apis';
import { AgentsScreen } from './AgentsScreen';

/**
 * Renders the agents screen against the provider's API.
 *
 * @returns The page.
 */
export default function AgentsPage(): ReactElement {
  const { agents } = useApis();
  return <AgentsScreen api={agents} />;
}
