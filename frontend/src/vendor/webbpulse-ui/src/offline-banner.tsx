import type * as React from 'react';
import { useSyncExternalStore } from 'react';

import { cn } from './cn';

/**
 * Registers a listener for the window's `online` and `offline` events.
 *
 * @param listener - Called on either event.
 * @returns A function that removes the listener.
 */
function subscribeToBrowserOnline(listener: () => void): () => void {
  window.addEventListener('online', listener);
  window.addEventListener('offline', listener);
  return () => {
    window.removeEventListener('online', listener);
    window.removeEventListener('offline', listener);
  };
}

/**
 * Reads whether the browser reports a connection.
 *
 * @returns `navigator.onLine`.
 */
function browserOnline(): boolean {
  return navigator.onLine;
}

/**
 * What a server render assumes: online, so no banner is prerendered.
 *
 * @returns True.
 */
function serverOnline(): boolean {
  return true;
}

/**
 * Whether the browser reports a connection, re-rendering on the window's
 * `online` and `offline` events. A server render reads online.
 *
 * @returns True while the browser reports a connection.
 */
export function useBrowserOnline(): boolean {
  return useSyncExternalStore(
    subscribeToBrowserOnline,
    browserOnline,
    serverOnline
  );
}

/** Props for OfflineBanner: the online state, its text and div attributes. */
export interface OfflineBannerProps extends Omit<
  React.HTMLAttributes<HTMLDivElement>,
  'children' | 'role' | 'title'
> {
  /**
   * Whether the app is online. Pass the confirmed signal from
   * `@webbpulse/api-client` (`isOnline` with `subscribeToOnline`) where the
   * app has one; left out, the banner follows the browser's own
   * `navigator.onLine`.
   */
  online?: boolean | undefined;
  /** The banner's lead word. Defaults to `Offline`. */
  title?: string;
  /** What being offline means here. */
  message?: React.ReactNode;
  /** A ref to the banner. */
  ref?: React.Ref<HTMLDivElement>;
}

/**
 * The slim notice, fixed at the foot of the window, that the app has lost its
 * connection. It is a polite status, shown only while offline and gone as soon
 * as the connection is back.
 *
 * @param props - The online state, text and div attributes.
 * @returns The banner while offline, otherwise nothing.
 */
export function OfflineBanner({
  online,
  title = 'Offline',
  message = 'Changes will not save until you reconnect.',
  className,
  ref,
  ...props
}: OfflineBannerProps): React.JSX.Element | null {
  const browser = useBrowserOnline();
  if (online ?? browser) {
    return null;
  }
  return (
    <div
      ref={ref}
      role="status"
      aria-live="polite"
      className={cn('wp-offline-banner', className)}
      {...props}
    >
      <span className="wp-offline-banner-title">{title}</span>
      <span className="wp-offline-banner-message">{message}</span>
    </div>
  );
}
