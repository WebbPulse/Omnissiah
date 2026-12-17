/**
 * The scrolling transcript, centred at a reading measure. It follows new output
 * while the reader is at the bottom, offers a jump back once they scroll up,
 * and scrolls to a linked turn.
 */

import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type ReactElement,
} from 'react';
import { FiArrowDown } from 'react-icons/fi';

import { turnElementId } from './anchors';
import { QueuedItem } from './QueuedItem';
import type { QueuedView, TurnView } from './transcript';
import { TurnItem } from './TurnItem';

const STICK_THRESHOLD_PX = 80;
const NOTHING_QUEUED: readonly QueuedView[] = [];

/** Props for {@link Conversation}. */
export interface ConversationProps {
  /** The turns, oldest first. */
  turns: readonly TurnView[];
  /** The messages waiting behind the running turn, in run order. */
  queued?: readonly QueuedView[];
  /** Cancels a queued message. */
  onCancelQueued?: (queuedId: string) => void;
  /** The name the assistant speaks under. */
  assistantName: string;
  /** The open thread, so switching threads scrolls to its end. */
  threadId: string | null;
  /** A turn to scroll to and highlight, or null. */
  focusTurnId?: string | null;
}

/**
 * Renders the conversation, with the queued messages after its last turn.
 *
 * @param props - The turns, the queue, the assistant's name, the thread and a linked turn.
 * @returns The scrolling log.
 */
export function Conversation({
  turns,
  queued = NOTHING_QUEUED,
  onCancelQueued = () => undefined,
  assistantName,
  threadId,
  focusTurnId = null,
}: ConversationProps): ReactElement {
  const scroller = useRef<HTMLDivElement>(null);
  const stuck = useRef(true);
  const focused = useRef<string | null>(null);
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

  const hasFocusTurn = focusTurnId !== null && turns.some((turn) => turn.turn_id === focusTurnId);

  useEffect(() => {
    if (focusTurnId === null) {
      toBottom(false);
    }
  }, [threadId, focusTurnId, toBottom]);

  useLayoutEffect(() => {
    if (focusTurnId !== null && hasFocusTurn && focused.current !== focusTurnId) {
      focused.current = focusTurnId;
      stuck.current = false;
      const target = document.getElementById(turnElementId(focusTurnId));
      if (target !== null && typeof target.scrollIntoView === 'function') {
        target.scrollIntoView({ block: 'start' });
      }
      return;
    }
    if (stuck.current) {
      toBottom(false);
    }
  }, [turns, queued, hasFocusTurn, focusTurnId, toBottom]);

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
    <div className="relative flex min-h-0 flex-1 flex-col">
      <div
        ref={scroller}
        role="log"
        aria-label="Conversation"
        aria-live="polite"
        aria-relevant="additions"
        tabIndex={0}
        onScroll={onScroll}
        className="min-h-0 flex-1 overflow-y-auto focus-visible:outline-none"
      >
        <div className="mx-auto w-full max-w-(--layout-measure) px-6 py-4">
          {turns.map((turn) => (
            <TurnItem
              key={turn.turn_id}
              turn={turn}
              assistantName={assistantName}
              highlighted={turn.turn_id === focusTurnId}
            />
          ))}
          {queued.map((item) => (
            <QueuedItem key={item.id} item={item} onCancel={onCancelQueued} />
          ))}
        </div>
      </div>
      {away ? (
        <button
          type="button"
          onClick={() => {
            toBottom(true);
          }}
          className="absolute bottom-3 left-1/2 inline-flex -translate-x-1/2 items-center gap-1.5 rounded-full border border-line bg-surface px-3 py-1 text-xs text-text shadow-sm hover:bg-hover"
        >
          <FiArrowDown aria-hidden className="size-3.5" />
          Jump to latest
        </button>
      ) : null}
    </div>
  );
}
