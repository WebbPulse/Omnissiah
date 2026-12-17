import * as React from 'react';
import * as PopoverPrimitive from '@radix-ui/react-popover';

import { cn } from './cn';

/** One choice in a Combobox or ComboboxList. */
export interface ComboboxOption {
  /** The value handed back on selection. Unique within the list and not empty. */
  value: string;
  /** The text shown, and matched by the default filter. */
  label: string;
  /** A glyph drawn before the label. */
  icon?: React.ReactNode | undefined;
  /** Quieter text drawn after the label, also matched by the default filter. */
  detail?: string | undefined;
  /** The heading the option sits under. Groups keep the order they are first seen in. */
  group?: string | undefined;
  /** Extra words the default filter matches, such as an email behind a name. */
  keywords?: readonly string[] | undefined;
  /** A single key that picks the option while the search text is empty. */
  shortcut?: string | undefined;
  /** Shown but not choosable. */
  disabled?: boolean | undefined;
  /** Draws the option one step in, under the option before it. */
  indent?: boolean | undefined;
  /** In multiple mode, draws a radio mark rather than a checkbox, for an option that replaces the others. */
  exclusive?: boolean | undefined;
}

/** Decides whether an option stays in the list for the search text. */
export type ComboboxFilter = (option: ComboboxOption, query: string) => boolean;

/** Loads the options for the search text, for a list read from a server. */
export type ComboboxLoader = (
  query: string,
  signal: AbortSignal
) => Promise<readonly ComboboxOption[]>;

/** The value the create row carries, outside any real option's range. */
const CREATE_VALUE = '\u0000create';

/** The group key for options with no group. */
const NO_GROUP = '\u0000';

/**
 * The default filter: a case-insensitive substring match over the label,
 * detail, group and keywords.
 *
 * @param option - The option to test.
 * @param query - The search text.
 * @returns Whether the option matches.
 */
export function matchComboboxOption(
  option: ComboboxOption,
  query: string
): boolean {
  const needle = query.trim().toLowerCase();
  if (needle === '') {
    return true;
  }
  return [
    option.label,
    option.detail ?? '',
    option.group ?? '',
    ...(option.keywords ?? []),
  ]
    .join(' ')
    .toLowerCase()
    .includes(needle);
}

/**
 * Orders rows so that every group's rows sit together, groups in the order they
 * are first seen, keeping each group's own order.
 *
 * @param rows - The rows in their given order.
 * @returns The rows grouped.
 */
function groupRows(rows: readonly ComboboxOption[]): ComboboxOption[] {
  const groups = new Map<string, ComboboxOption[]>();
  for (const row of rows) {
    const key = row.group ?? NO_GROUP;
    const held = groups.get(key);
    if (held === undefined) {
      groups.set(key, [row]);
    } else {
      held.push(row);
    }
  }
  return [...groups.values()].flat();
}

/**
 * Finds the next choosable row from a start index, stepping and wrapping.
 *
 * @param rows - The rows.
 * @param from - The index to step from.
 * @param step - 1 to move down, -1 to move up.
 * @returns The index of the next enabled row, or `from` when none is enabled.
 */
function stepEnabled(
  rows: readonly ComboboxOption[],
  from: number,
  step: 1 | -1
): number {
  let next = from;
  for (let tries = 0; tries < rows.length; tries += 1) {
    next = (next + step + rows.length) % rows.length;
    if (rows[next]?.disabled !== true) {
      return next;
    }
  }
  return from;
}

/**
 * Finds the first choosable row, searching from the top or from the bottom.
 *
 * @param rows - The rows.
 * @param fromEnd - Search from the bottom instead.
 * @returns The index of the first enabled row, or 0 when none is enabled.
 */
function edgeEnabled(
  rows: readonly ComboboxOption[],
  fromEnd: boolean
): number {
  if (rows.length === 0) {
    return 0;
  }
  const found = fromEnd
    ? stepEnabled(rows, 0, -1)
    : stepEnabled(rows, rows.length - 1, 1);
  return found;
}

/** Props for ComboboxList: the options, what is selected and what picking does. */
export interface ComboboxListProps {
  /** The accessible name of the search field and the listbox. */
  label: string;
  /** The choices, in order. */
  options: readonly ComboboxOption[];
  /** The values currently chosen, drawn with a check. */
  selected: readonly string[];
  /** Lets several values be chosen: options carry a checkbox and picking toggles. */
  multiple?: boolean | undefined;
  /** Called with the picked value. */
  onSelect: (value: string) => void;
  /** Called in place of `onSelect` when a value is picked with Alt held. */
  onSelectOnly?: ((value: string) => void) | undefined;
  /** Offers a create row for search text that matches no option's label. */
  onCreate?: ((text: string) => void) | undefined;
  /** How the create row reads for the typed text. */
  createLabel?: ((text: string) => string) | undefined;
  /** The search field's placeholder. */
  placeholder?: string | undefined;
  /** Shown when nothing matches and nothing can be created. */
  emptyMessage?: React.ReactNode;
  /** Shows `loadingMessage` in place of the options. */
  loading?: boolean | undefined;
  /** Shown while `loading`. */
  loadingMessage?: React.ReactNode;
  /** Shown in place of the options when loading failed. */
  error?: React.ReactNode;
  /** Decides which options the search text keeps; `false` keeps them all, for options a server already filtered. */
  filter?: ComboboxFilter | false | undefined;
  /** Hears the search text as it changes. */
  onQueryChange?: ((query: string) => void) | undefined;
  /** Reads the search text as an option of its own, such as a typed date, and leads the list with it. */
  leadOption?: ((query: string) => ComboboxOption | null) | undefined;
  /** Content drawn under the list, such as a custom field. */
  footer?: React.ReactNode;
  /** Focuses the search field on mount. Defaults to true. */
  autoFocus?: boolean | undefined;
  /** Extra classes for the root, appended after its own. */
  className?: string | undefined;
}

/**
 * A search field over a listbox, in the ARIA combobox pattern: the field is a
 * `role="combobox"` that owns the `role="listbox"` through `aria-controls`, and
 * marks the active option with `aria-activedescendant` while focus stays in
 * the field. Typing filters; the up and down arrows move, wrapping and skipping
 * disabled options; Home and End jump; Enter picks. A shortcut key picks its
 * option while the field is empty. In multiple mode each option carries a
 * checkbox and picking toggles.
 *
 * It draws no floating chrome, so it sits inline, inside a popover of an
 * application's own, or inside a command palette. `Combobox` wraps it in a
 * trigger and a popover.
 *
 * @param props - The options, selection, handlers and messages.
 * @returns The search field, the listbox and the footer.
 */
export function ComboboxList({
  label,
  options,
  selected,
  multiple = false,
  onSelect,
  onSelectOnly,
  onCreate,
  createLabel = (text) => `Create "${text}"`,
  placeholder = 'Search',
  emptyMessage = 'No results',
  loading = false,
  loadingMessage = 'Loading…',
  error,
  filter = matchComboboxOption,
  onQueryChange,
  leadOption,
  footer,
  autoFocus = true,
  className,
}: ComboboxListProps): React.JSX.Element {
  const [query, setQuery] = React.useState('');
  const listId = React.useId();
  const list = React.useRef<HTMLDivElement>(null);
  const trimmed = query.trim();

  const lead = trimmed === '' ? null : (leadOption?.(query) ?? null);
  const kept =
    filter === false
      ? options
      : options.filter((option) => filter(option, query));
  const filtered = groupRows(
    lead === null
      ? kept
      : [lead, ...kept.filter((option) => option.value !== lead.value)]
  );
  const blocked = loading || error !== undefined;
  const canCreate =
    !blocked &&
    onCreate !== undefined &&
    trimmed !== '' &&
    !options.some(
      (option) => option.label.toLowerCase() === trimmed.toLowerCase()
    );
  const rows: ComboboxOption[] = blocked
    ? []
    : canCreate
      ? [...filtered, { value: CREATE_VALUE, label: createLabel(trimmed) }]
      : filtered;

  const [active, setActive] = React.useState<number | null>(null);
  const firstSelected = rows.findIndex(
    (row) => row.disabled !== true && selected.includes(row.value)
  );
  const activeIndex =
    rows.length === 0
      ? -1
      : active === null
        ? firstSelected >= 0
          ? firstSelected
          : edgeEnabled(rows, false)
        : Math.min(active, rows.length - 1);
  const activeRow = activeIndex >= 0 ? rows[activeIndex] : undefined;
  const optionId = (index: number): string => `${listId}-${String(index)}`;

  React.useEffect(() => {
    if (activeIndex < 0) {
      return;
    }
    list.current
      ?.querySelector<HTMLElement>(`[data-index="${String(activeIndex)}"]`)
      ?.scrollIntoView({ block: 'nearest' });
  }, [activeIndex]);

  const pick = (row: ComboboxOption | undefined, only: boolean): void => {
    if (row === undefined || row.disabled === true) {
      return;
    }
    if (row.value === CREATE_VALUE) {
      onCreate?.(trimmed);
      setQuery('');
      onQueryChange?.('');
      return;
    }
    if (only && onSelectOnly !== undefined) {
      onSelectOnly(row.value);
    } else {
      onSelect(row.value);
    }
  };

  const onKeyDown = (event: React.KeyboardEvent<HTMLInputElement>): void => {
    if (event.nativeEvent.isComposing) {
      return;
    }
    const keys: Record<string, (() => void) | undefined> = {
      ArrowDown: () => {
        setActive(stepEnabled(rows, activeIndex, 1));
      },
      ArrowUp: () => {
        setActive(stepEnabled(rows, activeIndex < 0 ? 0 : activeIndex, -1));
      },
      Home: () => {
        setActive(edgeEnabled(rows, false));
      },
      End: () => {
        setActive(edgeEnabled(rows, true));
      },
      Enter: () => {
        event.stopPropagation();
        pick(activeRow, event.altKey);
      },
    };
    const action = keys[event.key];
    if (action !== undefined) {
      event.preventDefault();
      if (rows.length > 0 || event.key === 'Enter') {
        action();
      }
      return;
    }
    if (
      query === '' &&
      event.key.length === 1 &&
      !event.metaKey &&
      !event.ctrlKey &&
      !event.altKey
    ) {
      const hit = options.find(
        (option) => option.shortcut === event.key && option.disabled !== true
      );
      if (hit !== undefined) {
        event.preventDefault();
        onSelect(hit.value);
      }
    }
  };

  const groups: { name: string | undefined; indexes: number[] }[] = [];
  rows.forEach((row, index) => {
    const name = row.value === CREATE_VALUE ? undefined : row.group;
    const last = groups.at(-1);
    if (last !== undefined && last.name === name) {
      last.indexes.push(index);
    } else {
      groups.push({ name, indexes: [index] });
    }
  });

  const message = loading
    ? loadingMessage
    : error !== undefined
      ? error
      : rows.length === 0
        ? emptyMessage
        : null;

  return (
    <div className={cn('wp-combobox', className)}>
      <input
        type="text"
        role="combobox"
        className="wp-combobox-input"
        aria-label={label}
        aria-expanded="true"
        aria-controls={listId}
        aria-autocomplete="list"
        aria-busy={loading ? 'true' : undefined}
        aria-activedescendant={
          activeRow === undefined ? undefined : optionId(activeIndex)
        }
        autoFocus={autoFocus}
        autoComplete="off"
        spellCheck={false}
        placeholder={placeholder}
        value={query}
        onChange={(event) => {
          setQuery(event.target.value);
          setActive(null);
          onQueryChange?.(event.target.value);
        }}
        onKeyDown={onKeyDown}
      />
      <div
        ref={list}
        id={listId}
        role="listbox"
        className="wp-combobox-listbox"
        aria-label={label}
        aria-multiselectable={multiple ? 'true' : undefined}
      >
        {groups.map((group) => {
          const headingId =
            group.name === undefined
              ? undefined
              : `${listId}-group-${String(group.indexes[0] ?? 0)}`;
          return (
            <div
              key={headingId ?? `${listId}-plain-${String(group.indexes[0])}`}
              role={group.name === undefined ? 'presentation' : 'group'}
              aria-labelledby={headingId}
            >
              {group.name !== undefined && (
                <div
                  id={headingId}
                  role="presentation"
                  className="wp-combobox-group-label"
                >
                  {group.name}
                </div>
              )}
              {group.indexes.map((index) => {
                const row = rows[index];
                if (row === undefined) {
                  return null;
                }
                const creating = row.value === CREATE_VALUE;
                const isSelected = !creating && selected.includes(row.value);
                return (
                  <div
                    key={`${row.value}-${String(index)}`}
                    id={optionId(index)}
                    data-index={index}
                    role="option"
                    className="wp-combobox-option"
                    aria-selected={isSelected}
                    aria-disabled={row.disabled === true ? 'true' : undefined}
                    data-active={index === activeIndex ? '' : undefined}
                    data-indent={row.indent === true ? '' : undefined}
                    onMouseDown={(event) => {
                      event.preventDefault();
                    }}
                    onMouseMove={() => {
                      if (index !== activeIndex && row.disabled !== true) {
                        setActive(index);
                      }
                    }}
                    onClick={(event) => {
                      pick(row, event.altKey);
                    }}
                  >
                    {multiple && !creating && (
                      <span
                        aria-hidden="true"
                        className={
                          row.exclusive === true
                            ? 'wp-combobox-radio'
                            : 'wp-combobox-check'
                        }
                        data-state={isSelected ? 'checked' : 'unchecked'}
                      />
                    )}
                    {creating ? (
                      <span aria-hidden="true" className="wp-combobox-icon">
                        +
                      </span>
                    ) : (
                      row.icon !== undefined && (
                        <span aria-hidden="true" className="wp-combobox-icon">
                          {row.icon}
                        </span>
                      )
                    )}
                    <span className="wp-combobox-label">
                      {row.label}
                      {row.detail !== undefined && (
                        <span className="wp-combobox-detail">{row.detail}</span>
                      )}
                    </span>
                    {!multiple && isSelected && (
                      <span
                        aria-hidden="true"
                        className="wp-combobox-indicator"
                      >
                        ✓
                      </span>
                    )}
                    {row.shortcut !== undefined && (
                      <kbd className="wp-combobox-shortcut">{row.shortcut}</kbd>
                    )}
                  </div>
                );
              })}
            </div>
          );
        })}
      </div>
      {message !== null && (
        <div
          className="wp-combobox-message"
          role={error !== undefined && !loading ? 'alert' : 'status'}
        >
          {message}
        </div>
      )}
      {footer !== undefined && footer !== null && (
        <div className="wp-combobox-footer">{footer}</div>
      )}
    </div>
  );
}

/** The parts of ComboboxProps that single and multiple mode share. */
interface ComboboxBaseProps {
  /** The accessible name of the search field and the listbox. */
  label: string;
  /** The choices. With `loadOptions`, the options known before any load, used to name the chosen values. */
  options?: readonly ComboboxOption[] | undefined;
  /** Loads the options for the search text each time it changes while open. Turns the default filter off. */
  loadOptions?: ComboboxLoader | undefined;
  /** Milliseconds to wait after typing stops before calling `loadOptions`. Defaults to 200. */
  loadDelay?: number | undefined;
  /** Whether the popover is open. Pass it with `onOpenChange` to control it. */
  open?: boolean | undefined;
  /** Whether an uncontrolled popover starts open. */
  defaultOpen?: boolean | undefined;
  /** Called with the next open state. */
  onOpenChange?: ((open: boolean) => void) | undefined;
  /** Shown in the trigger while nothing is chosen. */
  placeholder?: React.ReactNode;
  /** Draws the chosen options in the trigger. Defaults to their labels, joined by commas. */
  renderValue?:
    ((selected: readonly ComboboxOption[]) => React.ReactNode) | undefined;
  /** The search field's placeholder. */
  searchPlaceholder?: string | undefined;
  /** Shown when nothing matches and nothing can be created. */
  emptyMessage?: React.ReactNode;
  /** Shown while options load. */
  loadingMessage?: React.ReactNode;
  /** Shown when `loadOptions` rejects. Defaults to "Could not load options". */
  errorMessage?: React.ReactNode;
  /** Shows `loadingMessage`, for options the application is still fetching. */
  loading?: boolean | undefined;
  /** Decides which options the search text keeps; `false` keeps them all. */
  filter?: ComboboxFilter | false | undefined;
  /** Offers a create row for search text that matches no option's label. In single mode the popover then closes. */
  onCreate?: ((text: string) => void) | undefined;
  /** How the create row reads for the typed text. */
  createLabel?: ((text: string) => string) | undefined;
  /** Content drawn under the list. */
  footer?: React.ReactNode;
  /** Disable the trigger. */
  disabled?: boolean | undefined;
  /** The form field name, which renders a hidden input per chosen value. */
  name?: string | undefined;
  /** The trigger's id, which a Field's label points at. */
  id?: string | undefined;
  /** The trigger's accessible name, when no label points at it. */
  'aria-label'?: string | undefined;
  /** The ids that describe the trigger, such as a Field's hint and error. */
  'aria-describedby'?: string | undefined;
  /** Marks the trigger invalid. */
  'aria-invalid'?: boolean | undefined;
  /** Marks the trigger required, as Field does for a required field. */
  'aria-required'?: boolean | undefined;
  /** Extra classes for the trigger, appended after its own. */
  className?: string | undefined;
}

/** Props for a Combobox that chooses one value. */
export interface ComboboxSingleProps extends ComboboxBaseProps {
  /** Chooses one value; picking closes the popover. */
  multiple?: false | undefined;
  /** The chosen value, or null for none. Pass it with `onValueChange` to control the combobox. */
  value?: string | null | undefined;
  /** The value an uncontrolled combobox starts with. */
  defaultValue?: string | null | undefined;
  /** Called with the chosen value, or null when it is cleared. */
  onValueChange?: ((value: string | null) => void) | undefined;
  /** Lets picking the chosen option again clear it. */
  clearable?: boolean | undefined;
}

/** Props for a Combobox that chooses several values. */
export interface ComboboxMultipleProps extends ComboboxBaseProps {
  /** Chooses several values; picking toggles and the popover stays open. */
  multiple: true;
  /** The chosen values. Pass it with `onValueChange` to control the combobox. */
  value?: readonly string[] | undefined;
  /** The values an uncontrolled combobox starts with. */
  defaultValue?: readonly string[] | undefined;
  /** Called with the chosen values. */
  onValueChange?: ((value: string[]) => void) | undefined;
}

/** Props for Combobox: single or multiple mode, the options and the trigger's attributes. */
export type ComboboxProps = ComboboxSingleProps | ComboboxMultipleProps;

/**
 * Turns either mode's value into the list of chosen values.
 *
 * @param value - A single value, null, or a list of values.
 * @returns The chosen values, or undefined when the value is undefined.
 */
function toValues(
  value: string | null | readonly string[] | undefined
): readonly string[] | undefined {
  if (value === undefined) {
    return undefined;
  }
  if (value === null) {
    return [];
  }
  return typeof value === 'string' ? [value] : value;
}

/** What a Combobox's async loader has produced so far. */
type LoadState =
  | { status: 'idle' }
  | { status: 'loading' }
  | { status: 'ready'; options: readonly ComboboxOption[] }
  | { status: 'error' };

/**
 * A searchable select on Radix Popover. The trigger is a button that opens a
 * popover holding a ComboboxList, so the search field inside is the ARIA
 * combobox: typing filters, the arrows, Home and End move, Enter picks, and
 * Escape closes and returns focus to the trigger. Works controlled, through
 * `value` and `onValueChange`, or uncontrolled, through `defaultValue`; the
 * open state likewise. With `loadOptions` it fetches options for the search
 * text, waiting `loadDelay` after typing and aborting stale requests.
 *
 * @param props - Single or multiple mode, the options, the loader and the trigger's attributes.
 * @returns The trigger, hidden form inputs, and the list in a portal while open.
 */
export function Combobox(props: ComboboxProps): React.JSX.Element {
  const {
    label,
    options = [],
    loadOptions,
    loadDelay = 200,
    placeholder = 'Select…',
    renderValue,
    searchPlaceholder,
    emptyMessage,
    loadingMessage,
    errorMessage = 'Could not load options',
    loading = false,
    filter,
    onCreate,
    createLabel,
    footer,
    disabled,
    name,
    id,
    className,
    'aria-label': ariaLabel,
    'aria-describedby': ariaDescribedBy,
    'aria-invalid': ariaInvalid,
    'aria-required': ariaRequired,
  } = props;
  const multiple = props.multiple === true;

  const [innerOpen, setInnerOpen] = React.useState(props.defaultOpen ?? false);
  const open = props.open ?? innerOpen;
  const [innerValues, setInnerValues] = React.useState<readonly string[]>(
    () => toValues(props.defaultValue) ?? []
  );
  const values = toValues(props.value) ?? innerValues;
  const [query, setQuery] = React.useState('');
  const [load, setLoad] = React.useState<LoadState>({ status: 'idle' });
  const [known, setKnown] = React.useState<ReadonlyMap<string, ComboboxOption>>(
    () => new Map()
  );

  React.useEffect(() => {
    if (!open || loadOptions === undefined) {
      return;
    }
    const controller = new AbortController();
    const timer = setTimeout(() => {
      setLoad({ status: 'loading' });
      loadOptions(query, controller.signal).then(
        (loaded) => {
          if (!controller.signal.aborted) {
            setLoad({ status: 'ready', options: loaded });
          }
        },
        () => {
          if (!controller.signal.aborted) {
            setLoad({ status: 'error' });
          }
        }
      );
    }, loadDelay);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [open, query, loadOptions, loadDelay]);

  const listed =
    loadOptions === undefined
      ? options
      : load.status === 'ready'
        ? load.options
        : [];

  const lookup = (value: string): ComboboxOption | undefined =>
    listed.find((option) => option.value === value) ??
    options.find((option) => option.value === value) ??
    known.get(value);

  const chosen = values.flatMap((value) => {
    const option = lookup(value);
    return option === undefined ? [] : [option];
  });

  const setOpen = (next: boolean): void => {
    if (!next) {
      setQuery('');
      setLoad({ status: 'idle' });
    }
    setInnerOpen(next);
    props.onOpenChange?.(next);
  };

  const commit = (next: string[]): void => {
    setInnerValues(next);
    if (props.multiple === true) {
      props.onValueChange?.(next);
    } else {
      props.onValueChange?.(next[0] ?? null);
    }
  };

  const remember = (value: string): void => {
    const option = lookup(value);
    if (option !== undefined && !known.has(value)) {
      setKnown(new Map(known).set(value, option));
    }
  };

  const select = (value: string): void => {
    remember(value);
    if (multiple) {
      commit(
        values.includes(value)
          ? values.filter((held) => held !== value)
          : [...values, value]
      );
      return;
    }
    const clearable = props.clearable === true;
    commit(clearable && values.includes(value) ? [] : [value]);
    setOpen(false);
  };

  const create =
    onCreate === undefined
      ? undefined
      : (text: string): void => {
          onCreate(text);
          if (!multiple) {
            setOpen(false);
          }
        };

  const display =
    chosen.length === 0
      ? null
      : renderValue === undefined
        ? chosen.map((option) => option.label).join(', ')
        : renderValue(chosen);

  return (
    <PopoverPrimitive.Root open={open} onOpenChange={setOpen}>
      <PopoverPrimitive.Trigger
        type="button"
        id={id}
        className={cn('wp-combobox-trigger', className)}
        disabled={disabled}
        aria-label={ariaLabel}
        aria-describedby={ariaDescribedBy}
        aria-invalid={ariaInvalid}
        aria-required={ariaRequired}
        data-placeholder={display === null ? '' : undefined}
      >
        <span className="wp-combobox-value">{display ?? placeholder}</span>
        <span aria-hidden="true" className="wp-combobox-chevron">
          ▾
        </span>
      </PopoverPrimitive.Trigger>
      {name !== undefined &&
        values.map((value) => (
          <input key={value} type="hidden" name={name} value={value} />
        ))}
      <PopoverPrimitive.Portal>
        <PopoverPrimitive.Content
          className="wp-combobox-content"
          align="start"
          sideOffset={4}
          aria-label={label}
        >
          <ComboboxList
            label={label}
            options={listed}
            selected={values}
            multiple={multiple}
            onSelect={select}
            onCreate={create}
            createLabel={createLabel}
            placeholder={searchPlaceholder}
            emptyMessage={emptyMessage}
            loadingMessage={loadingMessage}
            loading={
              loading ||
              (loadOptions !== undefined &&
                load.status !== 'ready' &&
                load.status !== 'error')
            }
            error={load.status === 'error' ? errorMessage : undefined}
            filter={filter ?? (loadOptions === undefined ? undefined : false)}
            onQueryChange={setQuery}
            footer={footer}
          />
        </PopoverPrimitive.Content>
      </PopoverPrimitive.Portal>
    </PopoverPrimitive.Root>
  );
}
