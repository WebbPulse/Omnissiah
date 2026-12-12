/**
 * The scrolling list of turns. It follows new output while the reader is at the
 * bottom, and offers a jump back once they scroll up.
 */

import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type ReactElement,
} from 'react';

import { Icon } from './icons';
import type { TurnView } from './transcript';
import { TurnItem } from './TurnItem';

const STICK_THRESHOLD_PX = 80;

/** Props for {@link Conversation}. */
export interface ConversationProps {
  /** The turns, oldest first. */
  turns: readonly TurnView[];
  /** The name the assistant speaks under. */
  assistantName: string;
  /** The open thread, so switching threads scrolls to its end. */
  threadId: string | null;
}

/**
 * Renders the conversation.
 *
 * @param props - The turns, the assistant's name and the thread.
 * @returns The scrolling log.
 */
export function Conversation({ turns, assistantName, threadId }: ConversationProps): ReactElement {
  const scroller = useRef<HTMLDivElement>(null);
  const stuck = useRef(true);
  const [away, setAway] = useState(false);

  const toBottom = useCallback((smooth: boolean): void => {
    const element = scroller.current;
    if (element === null) {
      return;
    }
    if (typeof element.scrollTo === 'function') {
      element.scrollTo({ top: element.scrollHeight, behavior: smooth ? 'smooth' : 'auto' });
    } else {
      element.scrollTop = element.scrollHeight;
    }
    stuck.current = true;
    setAway(false);
  }, []);

  useEffect(() => {
    toBottom(false);
  }, [threadId, toBottom]);

  useLayoutEffect(() => {
    if (stuck.current) {
      toBottom(false);
    }
  }, [turns, toBottom]);

  const onScroll = (): void => {
    const element = scroller.current;
    if (element === null) {
      return;
    }
    const gap = element.scrollHeight - element.scrollTop - element.clientHeight;
    stuck.current = gap < STICK_THRESHOLD_PX;
    setAway(!stuck.current);
  };

  return (
    <div className="chat-log-frame">
      <div
        ref={scroller}
        className="chat-log"
        role="log"
        aria-label="Conversation"
        aria-live="polite"
        aria-relevant="additions"
        tabIndex={0}
        onScroll={onScroll}
      >
        <div className="chat-log-inner">
          {turns.map((turn) => (
            <TurnItem key={turn.turn_id} turn={turn} assistantName={assistantName} />
          ))}
        </div>
      </div>
      {away ? (
        <button
          type="button"
          className="chat-jump"
          onClick={() => {
            toBottom(true);
          }}
        >
          <Icon name="arrowDown" size={14} />
          Jump to latest
        </button>
      ) : null}
    </div>
  );
}
