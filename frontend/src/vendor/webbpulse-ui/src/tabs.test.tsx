import { cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { useState } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { Tabs, type TabItem, type TabListItem } from './index';

afterEach(cleanup);

type View = 'open' | 'closed' | 'archived' | 'all';

const TABS: readonly TabItem<View>[] = [
  { value: 'open', label: 'Open', content: 'Open issues', count: 4 },
  { value: 'closed', label: 'Closed', content: 'Closed issues' },
  { value: 'archived', label: 'Archived', content: 'Archive', disabled: true },
  { value: 'all', label: 'All', content: 'Every issue' },
];

describe('Tabs', () => {
  it('renders a named tablist, selects the first tab and shows its panel', () => {
    render(<Tabs label="Issue views" tabs={TABS} />);
    expect(screen.getByRole('tablist', { name: 'Issue views' })).toBeDefined();
    const open = screen.getByRole('tab', { name: /^Open/ });
    expect(open.querySelector('.wp-tabs-count')?.textContent).toBe('4');
    expect(open.getAttribute('aria-selected')).toBe('true');
    const panel = screen.getByRole('tabpanel');
    expect(panel.textContent).toBe('Open issues');
    expect(open.getAttribute('aria-controls')).toBe(panel.id);
  });

  it('moves and selects with the arrow keys, skipping a disabled tab, and Home and End', async () => {
    const user = userEvent.setup();
    const onValueChange = vi.fn();
    render(
      <Tabs label="Issue views" tabs={TABS} onValueChange={onValueChange} />
    );
    await user.tab();
    expect(document.activeElement).toBe(
      screen.getByRole('tab', { name: /Open/ })
    );
    await user.keyboard('{ArrowRight}');
    expect(screen.getByRole('tabpanel').textContent).toBe('Closed issues');
    expect(onValueChange).toHaveBeenLastCalledWith('closed');
    await user.keyboard('{ArrowRight}');
    expect(document.activeElement).toBe(
      screen.getByRole('tab', { name: 'All' })
    );
    expect(screen.getByRole('tabpanel').textContent).toBe('Every issue');
    await user.keyboard('{Home}');
    expect(screen.getByRole('tabpanel').textContent).toBe('Open issues');
    await user.keyboard('{End}');
    expect(onValueChange).toHaveBeenLastCalledWith('all');
  });

  it('selects on click and starts from defaultValue', async () => {
    const user = userEvent.setup();
    render(
      <Tabs
        label="Issue views"
        tabs={TABS}
        defaultValue="closed"
        className="extra"
      />
    );
    expect(screen.getByRole('tabpanel').textContent).toBe('Closed issues');
    await user.click(screen.getByRole('tab', { name: 'All' }));
    expect(screen.getByRole('tabpanel').textContent).toBe('Every issue');
    expect(screen.getByRole('tablist').parentElement?.className).toBe(
      'wp-tabs extra'
    );
  });

  it('follows a controlled value', async () => {
    const user = userEvent.setup();

    /**
     * Holds the selected tab.
     *
     * @returns The controlled tabs and the value as text.
     */
    function Harness(): React.JSX.Element {
      const [value, setValue] = useState<View>('all');
      return (
        <>
          <Tabs
            label="Issue views"
            tabs={TABS}
            value={value}
            onValueChange={setValue}
          />
          <output>{value}</output>
        </>
      );
    }

    render(<Harness />);
    expect(screen.getByRole('tabpanel').textContent).toBe('Every issue');
    await user.click(screen.getByRole('tab', { name: 'Closed' }));
    expect(screen.getByRole('status').textContent).toBe('closed');
  });

  it('renders an empty tablist when there are no tabs', () => {
    render(<Tabs label="Nothing" tabs={[]} />);
    expect(screen.getByRole('tablist').children.length).toBe(0);
    expect(screen.queryByRole('tabpanel')).toBeNull();
  });
  it('renders the tab list alone when listOnly, with no panels to control', async () => {
    const user = userEvent.setup();
    const onValueChange = vi.fn();
    const filters: readonly TabListItem<View>[] = [
      { value: 'open', label: 'Open', count: 2 },
      { value: 'closed', label: 'Closed' },
    ];
    render(
      <Tabs
        listOnly
        label="Filter"
        tabs={filters}
        defaultValue="closed"
        onValueChange={onValueChange}
      />
    );
    expect(screen.queryByRole('tabpanel')).toBeNull();
    const open = screen.getByRole('tab', { name: /^Open/ });
    const closed = screen.getByRole('tab', { name: 'Closed' });
    expect(closed.getAttribute('aria-selected')).toBe('true');
    expect(open.hasAttribute('aria-controls')).toBe(false);
    await user.click(open);
    expect(onValueChange).toHaveBeenCalledWith('open');
    expect(open.getAttribute('aria-selected')).toBe('true');
  });
});
