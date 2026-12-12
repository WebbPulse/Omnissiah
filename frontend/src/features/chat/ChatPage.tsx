/**
 * The chat page, the landing route: one conversation with Omnissiah, which
 * consults its experts on the person's behalf. The open conversation is the
 * `/chat/:threadId` path segment.
 */

import { useCallback, type ReactElement } from 'react';
import { useNavigate, useParams } from 'react-router-dom';

import { paths } from '../../app/paths';
import { useApis, useAppConfig } from '../../data/apis';
import { ChatScreen } from './ChatScreen';
import './chat.css';

/**
 * Renders the chat screen for the conversation the path names.
 *
 * @returns The page.
 */
export default function ChatPage(): ReactElement {
  const { chat } = useApis();
  const { appName } = useAppConfig();
  const { threadId } = useParams();
  const navigate = useNavigate();
  const onThreadChange = useCallback(
    (next: string | null) => {
      void navigate(paths.chat(next));
    },
    [navigate],
  );
  return (
    <ChatScreen
      api={chat}
      assistantName={appName}
      threadId={threadId ?? null}
      onThreadChange={onThreadChange}
    />
  );
}
