/**
 * The chat page, the landing route: one conversation with Omnissiah, which
 * consults its experts on the person's behalf.
 */

import { useMemo, type ReactElement } from 'react';

import { createChatApi } from '../api/chat';
import { loadOmnissiahConfig } from '../config';
import { ChatScreen } from './chat/ChatScreen';
import './chat/chat.css';

/**
 * Renders the chat screen against the configured API.
 *
 * @returns The page.
 */
export default function ChatPage(): ReactElement {
  const config = useMemo(() => loadOmnissiahConfig(import.meta.env), []);
  const api = useMemo(() => createChatApi({ baseUrl: config.apiBaseUrl }), [config]);
  return <ChatScreen api={api} assistantName={config.appName} />;
}
