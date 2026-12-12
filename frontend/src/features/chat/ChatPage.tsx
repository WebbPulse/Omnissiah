/**
 * The chat page, the landing route: one conversation with Omnissiah, which
 * consults its experts on the person's behalf. The open conversation is the
 * `/chat/:threadId` path segment; `?turn=` scrolls to a turn and `?inspect=1`
 * opens the delegation inspector.
 */

import { useCallback, type ReactElement } from 'react';
import { useNavigate, useParams, useSearchParams } from 'react-router-dom';

import { paths } from '../../app/paths';
import { useApis, useAppConfig } from '../../data/apis';
import { ChatScreen } from './ChatScreen';

/**
 * Renders the chat screen for the conversation the path names.
 *
 * @returns The page.
 */
export default function ChatPage(): ReactElement {
  const { chat } = useApis();
  const { appName } = useAppConfig();
  const { threadId } = useParams();
  const [search] = useSearchParams();
  const navigate = useNavigate();
  const turn = search.get('turn');
  const inspect = search.get('inspect') === '1';
  const current = threadId ?? null;

  const onThreadChange = useCallback(
    (next: string | null) => {
      void navigate(paths.chat(next, { inspect }));
    },
    [navigate, inspect],
  );

  const onInspectChange = useCallback(
    (open: boolean) => {
      const target = paths.chat(current, turn ? { turn, inspect: open } : { inspect: open });
      void navigate(target, { replace: true });
    },
    [navigate, current, turn],
  );

  return (
    <ChatScreen
      api={chat}
      assistantName={appName}
      threadId={current}
      onThreadChange={onThreadChange}
      inspectOpen={inspect}
      onInspectChange={onInspectChange}
      focusTurnId={turn}
    />
  );
}
