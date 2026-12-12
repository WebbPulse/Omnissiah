/**
 * A dense, keyboard-driven list: `j` and `k` (or the arrow keys) move between
 * rows, Enter opens the focused row, and Home and End jump to either end.
 */

import { useRef, useState, type KeyboardEvent, type ReactElement, type ReactNode } from 'react';

import { cn } from '../vendor/webbpulse-ui/src';

/** Props for {@link DataList}. */
export interface DataListProps<Item> {
  /** The list's accessible name. */
  label: string;
  /** The rows. */
  items: readonly Item[];
  /** A stable key for a row. */
  getKey: (item: Item) => string;
  /** Renders a row's content. */
  renderItem: (item: Item, state: { active: boolean; selected: boolean }) => ReactNode;
  /** Opens a row, on click or Enter. */
  onOpen?: (item: Item) => void;
  /** The key of the row shown as selected, such as the one open in a detail pane. */
  selectedKey?: string | null;
  /** Shown when there are no rows. */
  emptyState?: ReactNode;
  /** Extra classes on the list. */
  className?: string;
}

const NEXT_KEYS = new Set(['j', 'ArrowDown']);
const PREVIOUS_KEYS = new Set(['k', 'ArrowUp']);

/**
 * Renders a keyboard-navigable list of rows.
 *
 * @param props - The rows, how to key and render them, and what opening one does.
 * @returns The list, or the empty state when there are no rows.
 */
export function DataList<Item>({
  label,
  items,
  getKey,
  renderItem,
  onOpen,
  selectedKey = null,
  emptyState,
  className,
}: DataListProps<Item>): ReactElement {
  const [activeIndex, setActiveIndex] = useState(0);
  const rowRefs = useRef<(HTMLLIElement | null)[]>([]);

  if (items.length === 0) {
    return <>{emptyState}</>;
  }

  const current = Math.min(activeIndex, items.length - 1);

  const focusRow = (index: number): void => {
    const target = Math.min(Math.max(index, 0), items.length - 1);
    setActiveIndex(target);
    rowRefs.current[target]?.focus();
  };

  const onKeyDown = (event: KeyboardEvent<HTMLUListElement>): void => {
    if (event.metaKey || event.ctrlKey || event.altKey) {
      return;
    }
    if (NEXT_KEYS.has(event.key)) {
      event.preventDefault();
      focusRow(current + 1);
    } else if (PREVIOUS_KEYS.has(event.key)) {
      event.preventDefault();
      focusRow(current - 1);
    } else if (event.key === 'Home') {
      event.preventDefault();
      focusRow(0);
    } else if (event.key === 'End') {
      event.preventDefault();
      focusRow(items.length - 1);
    } else if (event.key === 'Enter' && onOpen !== undefined) {
      const item = items[current];
      if (item !== undefined) {
        event.preventDefault();
        onOpen(item);
      }
    }
  };

  return (
    <ul aria-label={label} onKeyDown={onKeyDown} className={cn('flex flex-col', className)}>
      {items.map((item, index) => {
        const key = getKey(item);
        const active = index === current;
        const selected = key === selectedKey;
        return (
          <li
            key={key}
            ref={(element) => {
              rowRefs.current[index] = element;
            }}
            tabIndex={active ? 0 : -1}
            aria-current={selected ? 'true' : undefined}
            onFocus={() => {
              setActiveIndex(index);
            }}
            onClick={onOpen === undefined ? undefined : () => onOpen(item)}
            className={cn(
              'flex min-h-(--layout-row) cursor-default items-center gap-3 border-b border-line px-6',
              'outline-none hover:bg-hover focus-visible:bg-hover',
              'focus-visible:shadow-[inset_2px_0_0_var(--om-accent)]',
              selected && 'bg-accent-soft',
              onOpen !== undefined && 'cursor-pointer',
            )}
          >
            {renderItem(item, { active, selected })}
          </li>
        );
      })}
    </ul>
  );
}
