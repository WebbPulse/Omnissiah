/**
 * The chat's layout route. It owns the conversations' event streams, so a
 * turn keeps streaming while the person opens another conversation, and the
 * sidebar can mark every conversation with a turn still running.
 */

import { useEffect, useMemo, type ReactElement } from 'react';
import { Outlet } from 'react-router-dom';

import { useApis } from '../../data/apis';
import { queryKeys } from '../../data/queryKeys';
import { invalidateQueries } from '../../vendor/webbpulse-api-client/src';
import { ChatStreams, ChatStreamsContext } from './streams';

/**
 * Renders the routed chat page inside the shared streams.
 *
 * @returns The layout.
 */
export default function ChatLayout(): ReactElement {
  const { chat } = useApis();
  const streams = useMemo(() => new ChatStreams(chat), [chat]);

  useEffect(() => {
    const stopListening = streams.onTurnEnded(() => {
      invalidateQueries(queryKeys.threads);
    });
    return () => {
      stopListening();
      streams.dispose();
    };
  }, [streams]);

  return (
    <ChatStreamsContext value={streams}>
      <div className="flex h-full min-h-0 flex-col">
        <Outlet />
      </div>
    </ChatStreamsContext>
  );
}
