import * as React from 'react';

import { cn } from './cn';

/** The direction a sorted column runs in, named as `aria-sort` names it. */
export type SortDirection = 'ascending' | 'descending';

/** Which column a table is sorted by, and which way. */
export interface TableSort {
  /** The sorted column's `key`. */
  key: string;
  /** The direction it runs in. */
  direction: SortDirection;
}

/** Where a column's body cells sit vertically. */
export type TableVerticalAlign = 'top' | 'middle' | 'bottom';

/** A value a sortable column orders its rows by. */
export type SortValue = string | number;

/** The fields every column has, sortable or not. */
interface TableColumnBase<Row> {
  /** Identifies the column; unique within the table. */
  key: string;
  /** The header cell's content. */
  header: React.ReactNode;
  /** Renders the column's cell for a row. */
  cell: (row: Row) => React.ReactNode;
  /** Right-align the column, as for numbers. Defaults to the start edge. */
  align?: 'start' | 'end';
  /** Where the column's body cells sit vertically. Defaults to `middle`. */
  verticalAlign?: TableVerticalAlign;
  /** The column's width, as a CSS length such as `12rem` or `30%`, set on its header cell. */
  width?: string;
  /** Extra classes for the column's header cell and every body cell, appended after their own. */
  className?: string;
  /** Extra classes for one row's cell in this column, appended after `className`. */
  cellClassName?: (row: Row) => string | undefined;
}

/** A column whose header sorts the rows by `sortValue` when activated. */
export interface SortableTableColumn<Row> extends TableColumnBase<Row> {
  /** Marks the column sortable. */
  sortable: true;
  /** The value the rows are ordered by: strings by locale, numbers numerically. */
  sortValue: (row: Row) => SortValue;
}

/** A column that does not sort. */
export interface StaticTableColumn<Row> extends TableColumnBase<Row> {
  /** Leave unset, or false, for a column that does not sort. */
  sortable?: false;
}

/** One column of a Table: its key, header, cell renderer and, optionally, how it sorts. */
export type TableColumn<Row> =
  SortableTableColumn<Row> | StaticTableColumn<Row>;

/** Props for Table: the columns, the rows, the sort state and the empty state. */
export interface TableProps<Row> {
  /** The columns, in display order. */
  columns: readonly TableColumn<Row>[];
  /** The rows, in their unsorted order. */
  rows: readonly Row[];
  /** A stable, unique key for a row. */
  rowKey: (row: Row) => string;
  /** The table's accessible name. */
  label: string;
  /** The sort to apply. Pass it with `onSortChange` to control sorting; null means unsorted. */
  sort?: TableSort | null;
  /** The sort an uncontrolled table starts with. Defaults to unsorted. */
  defaultSort?: TableSort | null;
  /** Called with the next sort when a sortable header is activated. */
  onSortChange?: (sort: TableSort) => void;
  /** What the body shows when there are no rows. Defaults to `Nothing to show.` */
  emptyState?: React.ReactNode;
  /** Extra classes for the scrolling wrapper, appended after its own. */
  className?: string;
}

/**
 * Orders two sort values: strings by locale, numbers numerically, numbers before strings.
 *
 * @param left - The first value.
 * @param right - The second value.
 * @returns A negative number, zero or a positive number, as for Array.prototype.sort.
 */
function compare(left: SortValue, right: SortValue): number {
  if (typeof left === 'number' && typeof right === 'number') {
    return left - right;
  }
  if (typeof left === 'string' && typeof right === 'string') {
    return left.localeCompare(right);
  }
  return typeof left === 'number' ? -1 : 1;
}

/**
 * Returns the rows ordered by the sorted column, or as given when unsorted.
 *
 * @param rows - The rows.
 * @param columns - The columns, to find the sorted one.
 * @param sort - The sort, or null.
 * @returns A new, sorted array, or the rows unchanged.
 */
function sortRows<Row>(
  rows: readonly Row[],
  columns: readonly TableColumn<Row>[],
  sort: TableSort | null
): readonly Row[] {
  const column = columns.find((candidate) => candidate.key === sort?.key);
  if (sort === null || column?.sortable !== true) {
    return rows;
  }
  const sign = sort.direction === 'ascending' ? 1 : -1;
  return [...rows].sort(
    (left, right) =>
      sign * compare(column.sortValue(left), column.sortValue(right))
  );
}

/**
 * The modifier class for a column's vertical alignment, or none for the default.
 *
 * @param verticalAlign - The column's vertical alignment.
 * @returns The modifier class, or undefined for `middle`.
 */
function verticalAlignClass(
  verticalAlign: TableVerticalAlign | undefined
): string | undefined {
  return verticalAlign === 'top' || verticalAlign === 'bottom'
    ? `wp-table-cell--${verticalAlign}`
    : undefined;
}

/**
 * The sort that activating a column's header leads to: ascending first, then
 * flipping direction on each activation.
 *
 * @param key - The activated column's key.
 * @param current - The current sort, or null.
 * @returns The next sort.
 */
function nextSort(key: string, current: TableSort | null): TableSort {
  return current?.key === key && current.direction === 'ascending'
    ? { key, direction: 'descending' }
    : { key, direction: 'ascending' };
}

/**
 * A data table: typed columns over typed rows, sortable headers that are real
 * buttons with `aria-sort` on their cells, and an empty state. It renders every
 * row; there is no virtualisation. Sorting works controlled, through `sort` and
 * `onSortChange`, or uncontrolled, through `defaultSort`.
 *
 * @param props - The columns, rows, row key, label, sort state and empty state.
 * @returns The table inside a horizontally scrolling wrapper.
 */
export function Table<Row>({
  columns,
  rows,
  rowKey,
  label,
  sort,
  defaultSort = null,
  onSortChange,
  emptyState = 'Nothing to show.',
  className,
}: TableProps<Row>): React.JSX.Element {
  const [uncontrolledSort, setUncontrolledSort] =
    React.useState<TableSort | null>(defaultSort);
  const activeSort = sort === undefined ? uncontrolledSort : sort;
  const sorted = sortRows(rows, columns, activeSort);

  const activate = (key: string): void => {
    const next = nextSort(key, activeSort);
    setUncontrolledSort(next);
    onSortChange?.(next);
  };

  return (
    <div className={cn('wp-table-wrapper', className)}>
      <table className="wp-table" aria-label={label}>
        <thead>
          <tr>
            {columns.map((column) => {
              const direction =
                activeSort?.key === column.key ? activeSort.direction : null;
              return (
                <th
                  key={column.key}
                  scope="col"
                  className={cn(
                    'wp-table-head',
                    column.align === 'end' && 'wp-table-cell--end',
                    column.className
                  )}
                  style={
                    column.width === undefined
                      ? undefined
                      : { width: column.width }
                  }
                  {...(column.sortable === true
                    ? { 'aria-sort': direction ?? 'none' }
                    : {})}
                >
                  {column.sortable === true ? (
                    <button
                      type="button"
                      className="wp-table-sort"
                      onClick={() => {
                        activate(column.key);
                      }}
                    >
                      {column.header}
                      <span aria-hidden="true" className="wp-table-sort-icon">
                        {direction === 'ascending'
                          ? '▲'
                          : direction === 'descending'
                            ? '▼'
                            : '↕'}
                      </span>
                    </button>
                  ) : (
                    column.header
                  )}
                </th>
              );
            })}
          </tr>
        </thead>
        <tbody>
          {sorted.length === 0 ? (
            <tr>
              <td className="wp-table-empty" colSpan={columns.length}>
                {emptyState}
              </td>
            </tr>
          ) : (
            sorted.map((row) => (
              <tr key={rowKey(row)} className="wp-table-row">
                {columns.map((column) => (
                  <td
                    key={column.key}
                    className={cn(
                      'wp-table-cell',
                      column.align === 'end' && 'wp-table-cell--end',
                      verticalAlignClass(column.verticalAlign),
                      column.className,
                      column.cellClassName?.(row)
                    )}
                  >
                    {column.cell(row)}
                  </td>
                ))}
              </tr>
            ))
          )}
        </tbody>
      </table>
    </div>
  );
}
