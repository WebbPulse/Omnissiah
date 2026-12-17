import * as React from 'react';
import * as DialogPrimitive from '@radix-ui/react-dialog';
import { cva, type VariantProps } from 'class-variance-authority';

import { cn } from './cn';

/**
 * The class names for a dialog panel, by size. `styles.css` styles each one.
 */
export const dialogVariants = cva('wp-dialog', {
  variants: {
    size: {
      sm: 'wp-dialog--sm',
      md: 'wp-dialog--md',
      lg: 'wp-dialog--lg',
      xl: 'wp-dialog--xl',
    },
  },
  defaultVariants: {
    size: 'md',
  },
});

/** The widths a Dialog panel comes in. */
export type DialogSize = NonNullable<
  VariantProps<typeof dialogVariants>['size']
>;

/**
 * Props for Dialog: its open state, its title and description, its content,
 * and DOM attributes such as `data-testid` that pass through to the panel.
 */
export interface DialogProps extends Omit<
  React.HTMLAttributes<HTMLDivElement>,
  'title' | 'children' | 'className'
> {
  /** Whether the dialog is open. Pass it with `onOpenChange` to control the dialog. */
  open?: boolean;
  /** Whether an uncontrolled dialog starts open. Defaults to false. */
  defaultOpen?: boolean;
  /** Called with the next open state on Escape, an outside click, the close button or the trigger. */
  onOpenChange?: (open: boolean) => void;
  /**
   * Whether the dialog is modal. Defaults to true. A non-modal dialog draws no
   * overlay, does not trap focus and leaves the page behind it interactive.
   */
  modal?: boolean;
  /** A test id for the panel. */
  'data-testid'?: string | undefined;
  /**
   * The element that opens the dialog, such as a Button. It is rendered in place
   * with the trigger's ARIA attributes merged onto it, and focus returns to it on close.
   */
  trigger?: React.ReactElement | undefined;
  /** The dialog's title, which names it for assistive technology. */
  title: React.ReactNode;
  /** A sentence under the title, which describes the dialog for assistive technology. */
  description?: React.ReactNode;
  /** Hide the title visually while keeping it as the dialog's accessible name. */
  hideTitle?: boolean | undefined;
  /** The panel width. Defaults to `md`. */
  size?: DialogSize | undefined;
  /** Actions shown at the foot of the panel, such as Cancel and Save buttons. */
  footer?: React.ReactNode;
  /** The accessible name of the close button in the corner. Defaults to `Close`. */
  closeLabel?: string | undefined;
  /** Leave out the close button in the corner, when the footer offers a way out. */
  hideClose?: boolean | undefined;
  /** Extra classes for the panel, appended after its own. */
  className?: string | undefined;
  /** The dialog's body. */
  children?: React.ReactNode;
}

/**
 * A modal dialog on Radix Dialog: an overlay, a titled panel that traps focus,
 * Escape and an outside click to close, and focus returned on close to the element
 * that held it when the dialog opened, whether or not that was the trigger.
 * It works controlled, through `open` and `onOpenChange`, or uncontrolled, through
 * `trigger` and `defaultOpen`. Other DOM attributes go to the panel.
 *
 * @param props - The dialog's open state, title, description, size, footer, body and panel attributes.
 * @returns The trigger, if any, and the dialog in a portal while it is open.
 */
export function Dialog({
  open,
  defaultOpen,
  onOpenChange,
  modal,
  trigger,
  title,
  description,
  hideTitle = false,
  size,
  footer,
  closeLabel = 'Close',
  hideClose = false,
  className,
  children,
  ...panel
}: DialogProps): React.JSX.Element {
  const hasDescription = description !== undefined && description !== null;
  const describedElsewhere = panel['aria-describedby'] !== undefined;
  const returnFocus = React.useRef<HTMLElement | null>(null);
  return (
    <DialogPrimitive.Root
      {...(open === undefined ? {} : { open })}
      {...(defaultOpen === undefined ? {} : { defaultOpen })}
      {...(onOpenChange === undefined ? {} : { onOpenChange })}
      {...(modal === undefined ? {} : { modal })}
    >
      {trigger !== undefined && (
        <DialogPrimitive.Trigger asChild>{trigger}</DialogPrimitive.Trigger>
      )}
      <DialogPrimitive.Portal>
        <DialogPrimitive.Overlay className="wp-dialog-overlay" />
        <DialogPrimitive.Content
          {...panel}
          className={cn(dialogVariants({ size }), className)}
          {...(hasDescription || describedElsewhere
            ? {}
            : { 'aria-describedby': undefined })}
          onOpenAutoFocus={() => {
            const active = document.activeElement;
            returnFocus.current = active instanceof HTMLElement ? active : null;
          }}
          onCloseAutoFocus={(event) => {
            const target = returnFocus.current;
            if (target?.isConnected === true) {
              event.preventDefault();
              target.focus();
            }
          }}
        >
          <div className="wp-dialog-header">
            <div className={hideTitle ? 'wp-sr-only' : 'wp-dialog-heading'}>
              <DialogPrimitive.Title className="wp-dialog-title">
                {title}
              </DialogPrimitive.Title>
              {hasDescription && (
                <DialogPrimitive.Description className="wp-dialog-description">
                  {description}
                </DialogPrimitive.Description>
              )}
            </div>
            {!hideClose && (
              <DialogPrimitive.Close
                className="wp-dialog-close"
                aria-label={closeLabel}
              >
                <span aria-hidden="true">×</span>
              </DialogPrimitive.Close>
            )}
          </div>
          <div className="wp-dialog-body">{children}</div>
          {footer !== undefined && footer !== null && (
            <div className="wp-dialog-footer">{footer}</div>
          )}
        </DialogPrimitive.Content>
      </DialogPrimitive.Portal>
    </DialogPrimitive.Root>
  );
}

/** Props for DialogClose: the single child element that closes the dialog it sits in. */
export interface DialogCloseProps {
  /** The element, such as a Cancel Button, that closes the dialog when activated. */
  children: React.ReactElement;
}

/**
 * Closes the enclosing Dialog when its child is activated, so a footer button
 * can dismiss an uncontrolled dialog without state of its own.
 *
 * @param props - The child element to make a close control.
 * @returns The child with the close behaviour merged onto it.
 */
export function DialogClose({ children }: DialogCloseProps): React.JSX.Element {
  return <DialogPrimitive.Close asChild>{children}</DialogPrimitive.Close>;
}
