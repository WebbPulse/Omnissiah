/**
 * The message box: Enter sends, Shift+Enter adds a line, Esc stops a running
 * turn. It locks with an explanation when Omnissiah cannot take turns.
 */

import { useEffect, useRef, type KeyboardEvent, type ReactElement } from 'react';

import { Button } from '../../vendor/webbpulse-ui/src';
import { Icon } from './icons';

const MAX_HEIGHT_PX = 240;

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
  /** Whether a turn is in flight. */
  running: boolean;
  /** Why sending is not possible, or null when it is. */
  lockedReason: string | null;
  /** The placeholder text. */
  placeholder: string;
}

/**
 * Renders the composer.
 *
 * @param props - The draft, the callbacks and the lock state.
 * @returns The composer.
 */
export function Composer({
  value,
  onChange,
  onSend,
  onStop,
  running,
  lockedReason,
  placeholder,
}: ComposerProps): ReactElement {
  const field = useRef<HTMLTextAreaElement>(null);
  const locked = lockedReason !== null;
  const canSend = !locked && !running && value.trim() !== '';

  useEffect(() => {
    const element = field.current;
    if (element === null) {
      return;
    }
    element.style.height = 'auto';
    element.style.height = `${Math.min(element.scrollHeight, MAX_HEIGHT_PX)}px`;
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
      className="chat-composer"
      data-locked={locked}
      onSubmit={(event) => {
        event.preventDefault();
        send();
      }}
    >
      {locked ? (
        <p className="chat-locked" role="status">
          <Icon name="alert" size={14} />
          <span>{lockedReason}</span>
        </p>
      ) : null}
      <div className="chat-composer-box">
        <label htmlFor="chat-input" className="wp-sr-only">
          Message
        </label>
        <textarea
          id="chat-input"
          ref={field}
          rows={1}
          value={value}
          disabled={locked}
          placeholder={locked ? 'Sending is paused' : placeholder}
          onChange={(event) => {
            onChange(event.target.value);
          }}
          onKeyDown={onKeyDown}
        />
        {running ? (
          <Button variant="secondary" size="sm" onClick={onStop} aria-keyshortcuts="Escape">
            <Icon name="stop" size={14} />
            Stop
          </Button>
        ) : (
          <Button type="submit" size="sm" disabled={!canSend} aria-keyshortcuts="Enter">
            <Icon name="send" size={14} />
            Send
          </Button>
        )}
      </div>
      <p className="chat-hint" aria-hidden="true">
        <kbd>Enter</kbd> to send · <kbd>Shift</kbd>+<kbd>Enter</kbd> for a new line
        {running ? (
          <>
            {' '}
            · <kbd>Esc</kbd> to stop
          </>
        ) : null}
      </p>
    </form>
  );
}
