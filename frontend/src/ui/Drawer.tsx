/**
 * A side drawer: a modal panel that slides in from the right edge.
 */

import * as RadixDialog from '@radix-ui/react-dialog';
import { useId, type ReactElement, type ReactNode } from 'react';
import { FiX } from 'react-icons/fi';

import { cn } from '../vendor/webbpulse-ui/src';

/** Props for {@link Drawer}. */
export interface DrawerProps {
  /** Whether it is open. */
  open: boolean;
  /** Called when it should open or close. */
  onOpenChange: (open: boolean) => void;
  /** The heading, also its accessible name. */
  title: string;
  /** A line under the heading. */
  description?: string;
  /** Buttons pinned to the bottom. */
  footer?: ReactNode;
  /** The body. */
  children: ReactNode;
  /** The panel's width in pixels. */
  width?: number;
}

/**
 * Renders a modal drawer on the right edge.
 *
 * @param props - Open state, heading, description, footer, body and width.
 * @returns The drawer.
 */
export function Drawer({
  open,
  onOpenChange,
  title,
  description,
  footer,
  children,
  width = 420,
}: DrawerProps): ReactElement {
  const descriptionId = useId();
  return (
    <RadixDialog.Root open={open} onOpenChange={onOpenChange}>
      <RadixDialog.Portal>
        <RadixDialog.Overlay className="fixed inset-0 z-40 animate-om-fade bg-scrim" />
        <RadixDialog.Content
          aria-describedby={description === undefined ? undefined : descriptionId}
          className={cn(
            'fixed inset-y-0 right-0 z-50 flex max-w-full flex-col border-l border-line',
            'animate-om-fade bg-overlay shadow-overlay',
          )}
          style={{ width }}
        >
          <div className="flex items-start justify-between gap-3 border-b border-line px-5 py-4">
            <div className="min-w-0">
              <RadixDialog.Title className="text-lg font-semibold text-text">
                {title}
              </RadixDialog.Title>
              {description !== undefined && (
                <RadixDialog.Description
                  id={descriptionId}
                  className="mt-1 text-sm text-text-muted"
                >
                  {description}
                </RadixDialog.Description>
              )}
            </div>
            <RadixDialog.Close
              aria-label="Close"
              className="rounded-sm p-1 text-text-muted hover:bg-hover hover:text-text"
            >
              <FiX aria-hidden className="size-4" />
            </RadixDialog.Close>
          </div>
          <div className="min-h-0 flex-1 overflow-y-auto px-5 py-4">{children}</div>
          {footer !== undefined && (
            <div className="flex justify-end gap-2 border-t border-line px-5 py-3">{footer}</div>
          )}
        </RadixDialog.Content>
      </RadixDialog.Portal>
    </RadixDialog.Root>
  );
}
