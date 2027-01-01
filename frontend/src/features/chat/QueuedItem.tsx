/**
 * A message waiting behind the running turn: the person's words, where they
 * stand (queued, sending or delivered), and a way to cancel them while they
 * still wait.
 */

import type { ReactElement } from 'react';
import { FiClock, FiX } from 'react-icons/fi';

import { Button, Spinner } from '../../vendor/webbpulse-ui/src';
import type { QueuedView } from './transcript';

const LABELS: Record<QueuedView['state'], string> = {
  queued: 'Queued',
  sending: 'Sending',
  delivered: 'Delivered',
};

/** Props for {@link QueuedItem}. */
export interface QueuedItemProps {
  /** The queued message. */
  item: QueuedView;
  /** Cancels it, by its queued id. */
  onCancel: (queuedId: string) => void;
}

/**
 * Renders one queued message.
 *
 * @param props - The message and the cancel callback.
 * @returns The message, with its state and cancel control.
 */
export function QueuedItem({ item, onCancel }: QueuedItemProps): ReactElement {
  const label = LABELS[item.state];
  const cancellable = item.state === 'queued';
  return (
    <div
      role="group"
      aria-label={`${label} message`}
      data-state={item.state}
      className="flex flex-col items-end gap-1 py-2"
    >
      <p className="m-0 max-w-[85%] rounded-lg border border-dashed border-line-strong bg-raised/60 px-3.5 py-2 text-base whitespace-pre-wrap text-text-muted">
        {item.text}
      </p>
      <div className="flex items-center gap-2 text-2xs text-text-faint">
        {item.cancelling ? (
          <Spinner size="xs" decorative />
        ) : (
          <FiClock aria-hidden className="size-3" />
        )}
        <span>{label}</span>
        {cancellable ? (
          <Button
            variant="ghost"
            size="sm"
            disabled={item.local || item.cancelling}
            onClick={() => {
              onCancel(item.id);
            }}
          >
            <FiX aria-hidden className="size-3" />
            Cancel
          </Button>
        ) : null}
      </div>
      {item.error === null ? null : (
        <p role="alert" className="m-0 text-xs text-danger">
          {item.error}
        </p>
      )}
    </div>
  );
}
