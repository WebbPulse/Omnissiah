/**
 * The message box: Enter sends, Shift+Enter adds a line, Esc stops a running
 * turn. It stays open while a turn or delegation runs, saying that what is
 * sent then waits in the queue, and locks with an explanation when the root
 * agent cannot take turns.
 */

import { useEffect, useRef, type KeyboardEvent, type ReactElement } from 'react';
import { FiArrowUp, FiPauseCircle } from 'react-icons/fi';

import { Shortcut } from '../../ui';
import { Button, cn, Spinner } from '../../vendor/webbpulse-ui/src';

const MAX_HEIGHT_PX = 240;

interface Hint {
  keys: string;
  label: string;
}

const HINTS: readonly Hint[] = [
  { keys: 'enter', label: 'to send' },
  { keys: 'shift+enter', label: 'for a new line' },
];

const RUNNING_HINTS: readonly Hint[] = [...HINTS, { keys: 'escape', label: 'to stop' }];

/** The id of the message field, for focusing it from a shortcut. */
export const COMPOSER_INPUT_ID = 'chat-input';

/** Props for {@link Composer}. */
export interface ComposerProps {
  /** The draft. */
  value: string;
  /** Called as the draft changes. */
  onChange: (value: string) => void;
  /** Called with the draft when the person sends it. */
  onSend: (text: string) => void;
  /** Called when the person asks the running turn to stop. */
  onStop: () => void;
  /** Whether a turn is in flight, so Escape stops it. */
  running: boolean;
  /** Whether a turn or delegation is under way, so a message sent now is queued. */
  working?: boolean;
  /** Why sending is not possible, or null when it is. */
  lockedReason: string | null;
  /** The placeholder text. */
  placeholder: string;
}

/**
 * Renders the composer.
 *
 * @param props - The draft, the callbacks, the running state and the lock state.
 * @returns The composer.
 */
export function Composer({
  value,
  onChange,
  onSend,
  onStop,
  running,
  working = running,
  lockedReason,
  placeholder,
}: ComposerProps): ReactElement {
  const field = useRef<HTMLTextAreaElement>(null);
  const locked = lockedReason !== null;
  const canSend = !locked && value.trim() !== '';
  const hint = locked ? 'Sending is paused' : placeholder;

  useEffect(() => {
    const element = field.current;
    if (element === null) {
      return;
    }
    element.style.height = 'auto';
    element.style.height = `${String(Math.min(element.scrollHeight, MAX_HEIGHT_PX))}px`;
  }, [value]);

  useEffect(() => {
    if (!locked && !running) {
      field.current?.focus();
    }
  }, [locked, running]);

  const send = (): void => {
    if (canSend) {
      onSend(value.trim());
    }
  };

  const onKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>): void => {
    if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
      event.preventDefault();
      send();
    } else if (event.key === 'Escape' && running) {
      event.preventDefault();
      onStop();
    }
  };

  return (
    <form
      data-locked={locked}
      onSubmit={(event) => {
        event.preventDefault();
        send();
      }}
      className="flex flex-col gap-1.5"
    >
      {locked ? (
        <p
          role="status"
          className="m-0 flex items-start gap-2 rounded-md border border-warning/40 bg-warning/10 px-3 py-2 text-sm text-text"
        >
          <FiPauseCircle aria-hidden className="mt-0.5 size-4 shrink-0 text-warning" />
          <span>{lockedReason}</span>
        </p>
      ) : null}
      {working && !locked ? (
        <p
          role="status"
          aria-label="Messages you send now are queued"
          className="m-0 flex items-center gap-2 px-1 text-xs text-text-muted"
        >
          <Spinner size="xs" decorative />
          <span>Working… messages you send now are queued and run next.</span>
        </p>
      ) : null}
      <div
        data-working={working}
        className={cn(
          'flex items-end gap-2 rounded-lg border border-line bg-surface p-2 shadow-sm',
          'focus-within:border-line-strong',
          working && !locked && 'border-accent/50',
          locked && 'opacity-60',
        )}
      >
        <label htmlFor={COMPOSER_INPUT_ID} className="sr-only">
          Message
        </label>
        <textarea
          id={COMPOSER_INPUT_ID}
          ref={field}
          rows={1}
          value={value}
          disabled={locked}
          placeholder={hint}
          onChange={(event) => {
            onChange(event.target.value);
          }}
          onKeyDown={onKeyDown}
          className="max-h-60 min-h-8 flex-1 resize-none border-0 bg-transparent px-1.5 py-1 text-base text-text outline-none placeholder:text-text-faint disabled:cursor-not-allowed"
        />
        <Button
          type="submit"
          size="sm"
          disabled={!canSend}
          aria-keyshortcuts="Enter"
          aria-label="Send"
        >
          <FiArrowUp aria-hidden className="size-4" />
        </Button>
      </div>
      <p aria-hidden="true" className="m-0 flex flex-wrap gap-3 px-1 text-2xs text-text-faint">
        {(running ? RUNNING_HINTS : HINTS).map((hint) => (
          <span key={hint.keys} className="inline-flex items-center gap-1">
            <Shortcut keys={hint.keys} />
            {hint.label}
          </span>
        ))}
      </p>
    </form>
  );
}
