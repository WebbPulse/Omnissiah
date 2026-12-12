import * as React from 'react';
import * as ToastPrimitive from '@radix-ui/react-toast';

import { cn } from './cn';

/** How a toast reads: a plain confirmation, or a failure announced assertively. */
export type ToastTone = 'info' | 'error';

/** A button a toast carries, such as Undo. */
export interface ToastAction {
  /** The button's text, also read out to screen reader users as the alternative. */
  label: string;
  /** Runs when the button is pressed; the toast then closes. */
  onClick: () => void;
}

/** Extras a toast may carry. */
export interface ToastOptions {
  /** The toast's tone. Defaults to `info`. */
  tone?: ToastTone;
  /** A second line under the message. */
  description?: string;
  /** A button beside the message. */
  action?: ToastAction;
  /** How long the toast stays, in milliseconds, overriding the provider's default. */
  duration?: number;
}

/** What `useToast` hands back: ways to raise and dismiss toasts. */
export interface ToastApi {
  /**
   * Raises a toast and returns its id.
   *
   * @param message - The toast's text.
   * @param options - Its tone, description, action and duration.
   * @returns The toast's id, for `dismiss`.
   */
  show: (message: string, options?: ToastOptions) => number;
  /**
   * Raises an error toast and returns its id.
   *
   * @param message - The toast's text.
   * @param options - Its description, action and duration.
   * @returns The toast's id.
   */
  error: (message: string, options?: Omit<ToastOptions, 'tone'>) => number;
  /**
   * Closes one toast.
   *
   * @param id - The id `show` returned.
   */
  dismiss: (id: number) => void;
  /** Closes every toast. */
  dismissAll: () => void;
}

/** One toast on screen. */
interface ToastEntry extends ToastOptions {
  id: number;
  message: string;
}

/** Props for ToastProvider: the defaults and the app it wraps. */
export interface ToastProviderProps {
  /** How long a toast stays, in milliseconds. Defaults to 5000. */
  duration?: number;
  /** The most toasts shown at once; older ones give way. Defaults to 3. */
  limit?: number;
  /** The name of the region the toasts appear in. Defaults to `Notifications`. */
  label?: string;
  /** The application, whose components call `useToast`. */
  children: React.ReactNode;
}

const ToastContext = React.createContext<ToastApi | null>(null);

/**
 * Holds the toasts and draws them in a corner region on Radix Toast. Mount one
 * near the root; `useToast` raises toasts from anywhere beneath it. Info toasts
 * are announced politely and error toasts assertively, through Radix's live
 * region. F8 moves focus to the region, and a toast closes on its close button,
 * a swipe, Escape while focused, or its timeout, which pauses on hover and focus.
 *
 * @param props - The default duration, the limit, the region label and the app.
 * @returns The app, followed by the toast region.
 */
export function ToastProvider({
  duration = 5000,
  limit = 3,
  label = 'Notifications',
  children,
}: ToastProviderProps): React.JSX.Element {
  const [toasts, setToasts] = React.useState<readonly ToastEntry[]>([]);
  const nextId = React.useRef(1);

  const api = React.useMemo<ToastApi>(() => {
    const dismiss = (id: number): void => {
      setToasts((current) => current.filter((toast) => toast.id !== id));
    };
    const show = (message: string, options: ToastOptions = {}): number => {
      const id = nextId.current;
      nextId.current += 1;
      setToasts((current) =>
        [...current, { ...options, id, message }].slice(-limit)
      );
      return id;
    };
    return {
      show,
      error: (message, options = {}) =>
        show(message, { ...options, tone: 'error' }),
      dismiss,
      dismissAll: () => {
        setToasts([]);
      },
    };
  }, [limit]);

  return (
    <ToastContext.Provider value={api}>
      <ToastPrimitive.Provider duration={duration}>
        {children}
        {toasts.map((toast) => (
          <ToastPrimitive.Root
            key={toast.id}
            className={cn(
              'wp-toast',
              toast.tone === 'error' && 'wp-toast--error'
            )}
            type={toast.tone === 'error' ? 'foreground' : 'background'}
            {...(toast.duration === undefined
              ? {}
              : { duration: toast.duration })}
            onOpenChange={(open) => {
              if (!open) {
                api.dismiss(toast.id);
              }
            }}
          >
            <div className="wp-toast-text">
              <ToastPrimitive.Title className="wp-toast-title">
                {toast.message}
              </ToastPrimitive.Title>
              {toast.description !== undefined && (
                <ToastPrimitive.Description className="wp-toast-description">
                  {toast.description}
                </ToastPrimitive.Description>
              )}
            </div>
            {toast.action !== undefined && (
              <ToastPrimitive.Action
                className="wp-toast-action"
                altText={toast.action.label}
                onClick={toast.action.onClick}
              >
                {toast.action.label}
              </ToastPrimitive.Action>
            )}
            <ToastPrimitive.Close
              className="wp-toast-close"
              aria-label="Dismiss"
            >
              <span aria-hidden="true">×</span>
            </ToastPrimitive.Close>
          </ToastPrimitive.Root>
        ))}
        <ToastPrimitive.Viewport
          className="wp-toast-viewport"
          label={`${label} ({hotkey})`}
        />
      </ToastPrimitive.Provider>
    </ToastContext.Provider>
  );
}

/**
 * Returns the ways to raise and dismiss toasts from the nearest ToastProvider.
 *
 * @returns The toast functions.
 * @throws Error when no ToastProvider is mounted above the caller.
 */
export function useToast(): ToastApi {
  const api = React.useContext(ToastContext);
  if (api === null) {
    throw new Error('useToast must be called inside a ToastProvider');
  }
  return api;
}
