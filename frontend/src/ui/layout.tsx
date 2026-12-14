/**
 * Page layout pieces: a padded page, the page header, a bordered panel and its
 * label and value rows, a two-pane split and the loading skeleton a page shows
 * before its first data. Each piece reads the inset of the surface it sits on,
 * so headers, rows, tables and loading states line up with their container.
 */

import type { ReactElement, ReactNode } from 'react';

import { cn, SkeletonRows } from '../vendor/webbpulse-ui/src';
import { InsetContext, useInset, type Inset } from './inset';

const HEADER_PADDING: Readonly<Record<Inset, string>> = {
  page: 'px-6 pt-5 pb-4',
  panel: 'px-4 pt-4 pb-3',
  none: '',
};

/** Props for {@link PageHeader}. */
export interface PageHeaderProps {
  /** The page title. */
  title: string;
  /** A line under the title. */
  description?: ReactNode;
  /** Controls at the right, such as filters or a primary action. */
  actions?: ReactNode;
  /** The heading level; 2 by default, since the shell owns the page's h1. */
  level?: 1 | 2 | 3;
  /** Extra classes. */
  className?: string;
}

/**
 * Renders a page title with an optional description and actions.
 *
 * @param props - The title, description, actions, level and classes.
 * @returns The header.
 */
export function PageHeader({
  title,
  description,
  actions,
  level = 2,
  className,
}: PageHeaderProps): ReactElement {
  const Heading = level === 1 ? 'h1' : level === 3 ? 'h3' : 'h2';
  const inset = useInset();
  return (
    <header
      className={cn('flex items-start justify-between gap-4', HEADER_PADDING[inset], className)}
    >
      <div className="min-w-0">
        <Heading className="text-xl font-semibold tracking-tight text-text">{title}</Heading>
        {description !== undefined && <p className="mt-1 text-sm text-text-muted">{description}</p>}
      </div>
      {actions !== undefined && <div className="flex shrink-0 items-center gap-2">{actions}</div>}
    </header>
  );
}

/** Props for {@link Page}. */
export interface PageProps {
  /** The page title. */
  title: string;
  /** A line under the title. */
  description?: ReactNode;
  /** Controls at the right of the title. */
  actions?: ReactNode;
  /** `full` spans the content area; `narrow` centres a reading-width column. */
  width?: 'full' | 'narrow';
  /** The page's panels and content. */
  children: ReactNode;
  /** Extra classes. */
  className?: string;
}

/**
 * Renders a padded page: the header and every panel below it share one left
 * edge, 24px in from the content area.
 *
 * @param props - The title, description, actions, width, content and classes.
 * @returns The page.
 */
export function Page({
  title,
  description,
  actions,
  width = 'full',
  children,
  className,
}: PageProps): ReactElement {
  return (
    <div
      className={cn(
        'flex w-full flex-col gap-6 px-6 pt-5 pb-10',
        width === 'narrow' && 'mx-auto max-w-(--layout-page-narrow)',
        className,
      )}
    >
      <InsetContext.Provider value="none">
        <PageHeader title={title} description={description} actions={actions} />
        {children}
      </InsetContext.Provider>
    </div>
  );
}

/** Props for {@link Panel}. */
export interface PanelProps {
  /** A heading shown in the panel's top bar. */
  title?: string;
  /** Controls in the panel's top bar. */
  actions?: ReactNode;
  /** The content. */
  children: ReactNode;
  /** Extra classes. */
  className?: string;
}

/**
 * Renders a bordered surface with an optional title bar. Content inside lines
 * up with the title at 16px: rows, tables and loading states take the panel's
 * inset, and a table drops its own border to sit flush in the panel.
 *
 * @param props - The title, actions, content and classes.
 * @returns The panel.
 */
export function Panel({ title, actions, children, className }: PanelProps): ReactElement {
  return (
    <section
      aria-label={title}
      className={cn('om-flush-tables rounded-lg border border-line bg-surface', className)}
    >
      {(title !== undefined || actions !== undefined) && (
        <div className="flex h-10 items-center justify-between gap-2 border-b border-line px-4">
          {title !== undefined && (
            <h3 className="text-xs font-medium tracking-wide text-text-muted uppercase">{title}</h3>
          )}
          {actions !== undefined && <div className="flex items-center gap-1">{actions}</div>}
        </div>
      )}
      <InsetContext.Provider value="panel">{children}</InsetContext.Provider>
    </section>
  );
}

/** Props for {@link PanelRow}. */
export interface PanelRowProps {
  /** What the row sets or shows. */
  label: ReactNode;
  /** A muted line under the label. */
  description?: ReactNode;
  /** The value or control, right-aligned. */
  children?: ReactNode;
  /** Extra classes. */
  className?: string;
}

/**
 * Renders one label and value row of a {@link Panel}, divided from the next
 * by a rule. Rows share a minimum height so a list of them reads evenly.
 *
 * @param props - The label, description, value and classes.
 * @returns The row.
 */
export function PanelRow({
  label,
  description,
  children,
  className,
}: PanelRowProps): ReactElement {
  return (
    <div
      className={cn(
        'flex min-h-11 items-center justify-between gap-6 border-b border-line px-4 py-2 last:border-b-0',
        className,
      )}
    >
      <div className="min-w-0 flex-1">
        <div className="text-sm text-text">{label}</div>
        {description !== undefined && (
          <p className="mt-0.5 text-xs text-text-muted">{description}</p>
        )}
      </div>
      {children !== undefined && (
        <div className="flex max-w-[60%] min-w-0 items-center justify-end gap-2 text-sm text-text">
          {children}
        </div>
      )}
    </div>
  );
}

/** Props for {@link SplitPane}. */
export interface SplitPaneProps {
  /** The narrow list side. */
  list: ReactNode;
  /** The wide detail side. */
  detail: ReactNode;
  /** The list side's width in pixels. */
  listWidth?: number;
  /** Extra classes. */
  className?: string;
}

/**
 * Renders a fixed-width list beside a flexible detail pane, each scrolling on its own.
 *
 * @param props - The list, detail, list width and classes.
 * @returns The split.
 */
export function SplitPane({
  list,
  detail,
  listWidth = 320,
  className,
}: SplitPaneProps): ReactElement {
  return (
    <div className={cn('flex h-full min-h-0', className)}>
      <div
        className="min-h-0 shrink-0 overflow-y-auto border-r border-line"
        style={{ width: listWidth }}
      >
        {list}
      </div>
      <div className="min-h-0 min-w-0 flex-1 overflow-y-auto">{detail}</div>
    </div>
  );
}

/** Props for {@link PageSkeleton}. */
export interface PageSkeletonProps {
  /** How many placeholder rows to draw. */
  rows?: number;
  /** The accessible loading label. */
  label?: string;
}

/**
 * Renders the placeholder a page shows before its first data arrives.
 *
 * @param props - The row count and label.
 * @returns The skeleton.
 */
export function PageSkeleton({ rows = 8, label = 'Loading' }: PageSkeletonProps): ReactElement {
  const inset = useInset();
  if (inset !== 'page') {
    return (
      <div className={inset === 'panel' ? 'px-4 py-3' : undefined}>
        <SkeletonRows count={rows} label={label} />
      </div>
    );
  }
  return (
    <div className="px-6 py-5">
      <div className="mb-6 h-6 w-48 animate-om-pulse rounded-md bg-raised" aria-hidden />
      <SkeletonRows count={rows} label={label} />
    </div>
  );
}
