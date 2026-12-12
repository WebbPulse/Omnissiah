import type * as React from 'react';
import * as TabsPrimitive from '@radix-ui/react-tabs';

import { cn } from './cn';

/** One tab in a list-only Tabs: its value and its label, with no panel. */
export interface TabListItem<Value extends string> {
  /** Identifies the tab; unique within the Tabs. */
  value: Value;
  /** The tab's label. */
  label: React.ReactNode;
  /** A count shown beside the label, such as the number of open issues. */
  count?: number;
  /** Shown but not selectable. */
  disabled?: boolean;
}

/** One tab: its value, its label and the panel it shows. */
export interface TabItem<Value extends string> extends TabListItem<Value> {
  /** The panel shown while the tab is selected. */
  content: React.ReactNode;
}

/** What every Tabs takes: the selected tab and the tab list's name. */
interface TabsBaseProps<Value extends string> {
  /** The selected tab. Pass it with `onValueChange` to control the tabs. */
  value?: Value;
  /** The tab an uncontrolled Tabs starts on. Defaults to the first. */
  defaultValue?: Value;
  /** Called with the newly selected tab's value. */
  onValueChange?: (value: Value) => void;
  /** The tab list's accessible name. */
  label: string;
  /** Extra classes for the wrapper, appended after its own. */
  className?: string;
}

/** Props for Tabs with panels: each tab shows its own content. */
export interface TabsPanelsProps<
  Value extends string,
> extends TabsBaseProps<Value> {
  /** The tabs, in order. */
  tabs: readonly TabItem<Value>[];
  /** Leave out, or false, to render each tab's panel. */
  listOnly?: false;
}

/**
 * Props for a list-only Tabs: the tab list alone, for filtering content the
 * page renders itself. The tabs control no panels, so they carry no `aria-controls`.
 */
export interface TabsListOnlyProps<
  Value extends string,
> extends TabsBaseProps<Value> {
  /** The tabs, in order, without panels. */
  tabs: readonly TabListItem<Value>[];
  /** Render the tab list alone. */
  listOnly: true;
}

/** Props for Tabs: the tabs, the selected one and the tab list's name. */
export type TabsProps<Value extends string> =
  TabsPanelsProps<Value> | TabsListOnlyProps<Value>;

/**
 * Tabs on Radix Tabs: a named tablist whose tabs move with the arrow keys, Home
 * and End, selecting as focus moves, each wired to its tabpanel. Works
 * controlled, through `value` and `onValueChange`, or uncontrolled, through
 * `defaultValue`. With `listOnly` it renders the tab list alone, for a filter
 * whose results the page renders itself.
 *
 * @param props - The tabs, the selected value, the tab list's label and whether it is list-only.
 * @returns The tab list and, unless list-only, the selected tab's panel.
 */
export function Tabs<Value extends string>(
  props: TabsProps<Value>
): React.JSX.Element {
  const { tabs, value, defaultValue, onValueChange, label, className } = props;
  const listOnly = props.listOnly === true;
  const initial = defaultValue ?? tabs[0]?.value;
  return (
    <TabsPrimitive.Root
      className={cn('wp-tabs', className)}
      {...(value === undefined ? {} : { value })}
      {...(initial === undefined ? {} : { defaultValue: initial })}
      onValueChange={(next) => {
        const tab = tabs.find((candidate) => candidate.value === next);
        if (tab !== undefined) {
          onValueChange?.(tab.value);
        }
      }}
    >
      <TabsPrimitive.List className="wp-tabs-list" aria-label={label}>
        {tabs.map((tab) => (
          <TabsPrimitive.Trigger
            key={tab.value}
            value={tab.value}
            className="wp-tabs-trigger"
            disabled={tab.disabled === true}
            {...(listOnly ? { 'aria-controls': undefined } : {})}
          >
            {tab.label}
            {tab.count !== undefined && (
              <span className="wp-tabs-count">{tab.count}</span>
            )}
          </TabsPrimitive.Trigger>
        ))}
      </TabsPrimitive.List>
      {props.listOnly !== true &&
        props.tabs.map((tab) => (
          <TabsPrimitive.Content
            key={tab.value}
            value={tab.value}
            className="wp-tabs-panel"
          >
            {tab.content}
          </TabsPrimitive.Content>
        ))}
    </TabsPrimitive.Root>
  );
}
