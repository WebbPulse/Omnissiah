import type * as React from 'react';
import { useCallback, useEffect, useState } from 'react';

import { Button, type ButtonProps } from './button';

/** Where a copy stands: nothing yet, taken by the clipboard, or refused. */
export type CopyStatus = 'idle' | 'copied' | 'failed';

/** How useCopy reports and resets a copy. */
export interface UseCopyOptions {
  /** Milliseconds a copied or failed status holds before returning to idle. Defaults to 1500. */
  resetAfter?: number;
  /** Called when the clipboard refuses the text or is missing. */
  onError?: (error: unknown) => void;
}

/** What useCopy returns. */
export interface UseCopyResult {
  /** Where the last copy stands. */
  status: CopyStatus;
  /** Whether the last copy was taken and is still being confirmed. */
  copied: boolean;
  /**
   * Writes the text to the clipboard.
   *
   * @param text - The text to copy.
   * @returns Whether the clipboard took it.
   */
  copy: (text: string) => Promise<boolean>;
}

/** How long a copy's status holds by default. */
const DEFAULT_RESET_MS = 1500;

/** Raised when the page has no clipboard API to write to. */
class ClipboardUnavailableError extends Error {
  /** Names the error. */
  constructor() {
    super('The clipboard API is not available');
    this.name = 'ClipboardUnavailableError';
  }
}

/**
 * Writes text to the clipboard.
 *
 * @param text - The text to copy.
 * @returns A promise that settles once the clipboard has the text.
 * @throws ClipboardUnavailableError when the page has no clipboard API, or the
 *   clipboard's own error when it refuses.
 */
async function writeClipboard(text: string): Promise<void> {
  const clipboard: Clipboard | undefined =
    typeof navigator === 'undefined' ? undefined : navigator.clipboard;
  if (clipboard === undefined) {
    throw new ClipboardUnavailableError();
  }
  await clipboard.writeText(text);
}

/**
 * Tracks a copy to the clipboard: `copy` writes the text and sets `status` to
 * `copied` or `failed` for a moment, then back to `idle`.
 *
 * @param options - How long the status holds and what to call on failure.
 * @returns The status and the copy function.
 */
export function useCopy(options: UseCopyOptions = {}): UseCopyResult {
  const { resetAfter = DEFAULT_RESET_MS, onError } = options;
  const [status, setStatus] = useState<CopyStatus>('idle');

  useEffect(() => {
    if (status === 'idle') {
      return undefined;
    }
    const timer = setTimeout(() => {
      setStatus('idle');
    }, resetAfter);
    return () => {
      clearTimeout(timer);
    };
  }, [status, resetAfter]);

  const copy = useCallback(
    async (text: string): Promise<boolean> => {
      try {
        await writeClipboard(text);
        setStatus('copied');
        return true;
      } catch (error: unknown) {
        setStatus('failed');
        onError?.(error);
        return false;
      }
    },
    [onError]
  );

  return { status, copied: status === 'copied', copy };
}

/** Props for CopyButton: what to copy, its labels and button attributes. */
export interface CopyButtonProps extends Omit<
  ButtonProps,
  'children' | 'onClick' | 'asChild' | 'loading' | 'aria-label'
> {
  /** The text to copy. */
  value: string;
  /** The label before a copy. Defaults to `Copy`. */
  label?: string;
  /** The label while a copy is confirmed. Defaults to `Copied`. */
  copiedLabel?: string;
  /** The label after the clipboard refused. Defaults to `Copy failed`. */
  failedLabel?: string;
  /** What the value is, such as `API key`, appended to the accessible name. */
  subject?: string;
  /** Milliseconds the confirmation holds. Defaults to 1500. */
  resetAfter?: number;
  /** Called after each copy with whether the clipboard took it. */
  onCopied?: (copied: boolean) => void;
  /** Called when the clipboard refuses the text or is missing. */
  onCopyError?: (error: unknown) => void;
}

/**
 * A button that copies `value` to the clipboard and says so in place for a
 * moment, or says the copy failed. The label change is announced politely.
 *
 * @param props - The value, labels, callbacks and button attributes.
 * @returns The copy button.
 */
export function CopyButton({
  value,
  label = 'Copy',
  copiedLabel = 'Copied',
  failedLabel = 'Copy failed',
  subject,
  resetAfter,
  onCopied,
  onCopyError,
  variant = 'ghost',
  size = 'sm',
  ...props
}: CopyButtonProps): React.JSX.Element {
  const { status, copy } = useCopy({
    ...(resetAfter === undefined ? {} : { resetAfter }),
    ...(onCopyError === undefined ? {} : { onError: onCopyError }),
  });
  const text =
    status === 'copied'
      ? copiedLabel
      : status === 'failed'
        ? failedLabel
        : label;
  return (
    <Button
      variant={variant}
      size={size}
      aria-live="polite"
      aria-label={subject === undefined ? undefined : `${text} ${subject}`}
      data-copy-status={status}
      onClick={() => {
        void copy(value).then((took) => {
          onCopied?.(took);
        });
      }}
      {...props}
    >
      {text}
    </Button>
  );
}
