import { cleanup, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { Table, type TableColumn } from './index';

afterEach(cleanup);

/** A row of the table under test. */
interface Scope {
  id: string;
  name: string;
  agents: number;
  owner: string;
}

const ROWS: readonly Scope[] = [
  { id: 'b', name: 'billing', agents: 3, owner: 'ops' },
  { id: 'a', name: 'auth', agents: 10, owner: 'sec' },
  { id: 'c', name: 'crm', agents: 1, owner: 'ops' },
];

const COLUMNS: readonly TableColumn<Scope>[] = [
  {
    key: 'name',
    header: 'Name',
    cell: (row) => row.name,
    sortable: true,
    sortValue: (row) => row.name,
  },
  {
    key: 'agents',
    header: 'Agents',
    cell: (row) => row.agents,
    sortable: true,
    sortValue: (row) => row.agents,
    align: 'end',
  },
  { key: 'owner', header: 'Owner', cell: (row) => row.owner },
];

/**
 * Reads the text of one column, top to bottom.
 *
 * @param index - The column's position.
 * @returns Each body row's text in that column.
 */
function columnText(index: number): string[] {
  const [, ...bodyRows] = screen.getAllByRole('row');
  return bodyRows.map(
    (row) => within(row).getAllByRole('cell')[index]?.textContent ?? ''
  );
}

describe('Table', () => {
  it('renders a named table with column headers and typed rows in the given order', () => {
    render(
      <Table
        label="Scopes"
        columns={COLUMNS}
        rows={ROWS}
        rowKey={(row) => row.id}
      />
    );
    expect(screen.getByRole('table', { name: 'Scopes' })).toBeDefined();
    expect(
      screen.getAllByRole('columnheader').map((cell) => cell.textContent)
    ).toEqual(['Name↕', 'Agents↕', 'Owner']);
    expect(columnText(0)).toEqual(['billing', 'auth', 'crm']);
    expect(columnText(1)).toEqual(['3', '10', '1']);
  });

  it('marks sortable headers with aria-sort and leaves static ones alone', () => {
    render(
      <Table
        label="Scopes"
        columns={COLUMNS}
        rows={ROWS}
        rowKey={(row) => row.id}
      />
    );
    const [name, agents, owner] = screen.getAllByRole('columnheader');
    expect(name?.getAttribute('aria-sort')).toBe('none');
    expect(agents?.getAttribute('aria-sort')).toBe('none');
    expect(owner?.hasAttribute('aria-sort')).toBe(false);
    expect(within(owner ?? document.body).queryByRole('button')).toBeNull();
    expect(agents?.className).toContain('wp-table-cell--end');
  });

  it('sorts ascending then descending on mouse clicks, strings by locale and numbers numerically', async () => {
    const user = userEvent.setup();
    render(
      <Table
        label="Scopes"
        columns={COLUMNS}
        rows={ROWS}
        rowKey={(row) => row.id}
      />
    );
    await user.click(screen.getByRole('button', { name: /Agents/ }));
    expect(columnText(1)).toEqual(['1', '3', '10']);
    expect(
      screen.getAllByRole('columnheader')[1]?.getAttribute('aria-sort')
    ).toBe('ascending');
    await user.click(screen.getByRole('button', { name: /Agents/ }));
    expect(columnText(1)).toEqual(['10', '3', '1']);
    expect(
      screen.getAllByRole('columnheader')[1]?.getAttribute('aria-sort')
    ).toBe('descending');
    await user.click(screen.getByRole('button', { name: /Name/ }));
    expect(columnText(0)).toEqual(['auth', 'billing', 'crm']);
    expect(
      screen.getAllByRole('columnheader')[1]?.getAttribute('aria-sort')
    ).toBe('none');
  });

  it('sorts from the keyboard with Enter and Space on a focused header', async () => {
    const user = userEvent.setup();
    render(
      <Table
        label="Scopes"
        columns={COLUMNS}
        rows={ROWS}
        rowKey={(row) => row.id}
      />
    );
    await user.tab();
    expect(document.activeElement).toBe(
      screen.getByRole('button', { name: /Name/ })
    );
    await user.keyboard('{Enter}');
    expect(columnText(0)).toEqual(['auth', 'billing', 'crm']);
    await user.keyboard(' ');
    expect(columnText(0)).toEqual(['crm', 'billing', 'auth']);
  });

  it('starts from defaultSort when uncontrolled and reports each change', async () => {
    const user = userEvent.setup();
    const onSortChange = vi.fn();
    render(
      <Table
        label="Scopes"
        columns={COLUMNS}
        rows={ROWS}
        rowKey={(row) => row.id}
        defaultSort={{ key: 'agents', direction: 'descending' }}
        onSortChange={onSortChange}
      />
    );
    expect(columnText(1)).toEqual(['10', '3', '1']);
    await user.click(screen.getByRole('button', { name: /Agents/ }));
    expect(onSortChange).toHaveBeenCalledWith({
      key: 'agents',
      direction: 'ascending',
    });
    expect(columnText(1)).toEqual(['1', '3', '10']);
  });

  it('follows a controlled sort and only reports a header activation', async () => {
    const user = userEvent.setup();
    const onSortChange = vi.fn();
    render(
      <Table
        label="Scopes"
        columns={COLUMNS}
        rows={ROWS}
        rowKey={(row) => row.id}
        sort={{ key: 'name', direction: 'descending' }}
        onSortChange={onSortChange}
      />
    );
    expect(columnText(0)).toEqual(['crm', 'billing', 'auth']);
    await user.click(screen.getByRole('button', { name: /Name/ }));
    expect(onSortChange).toHaveBeenCalledWith({
      key: 'name',
      direction: 'ascending',
    });
    expect(columnText(0)).toEqual(['crm', 'billing', 'auth']);
  });

  it('leaves rows unsorted for a null sort or a sort on an unknown or static column', () => {
    const { rerender } = render(
      <Table
        label="Scopes"
        columns={COLUMNS}
        rows={ROWS}
        rowKey={(row) => row.id}
        sort={null}
      />
    );
    expect(columnText(0)).toEqual(['billing', 'auth', 'crm']);
    rerender(
      <Table
        label="Scopes"
        columns={COLUMNS}
        rows={ROWS}
        rowKey={(row) => row.id}
        sort={{ key: 'owner', direction: 'ascending' }}
      />
    );
    expect(columnText(0)).toEqual(['billing', 'auth', 'crm']);
  });

  it('orders numbers before strings in a mixed column', async () => {
    const user = userEvent.setup();
    render(
      <Table
        label="Mixed"
        columns={[
          {
            key: 'value',
            header: 'Value',
            cell: (row: { id: string; value: string | number }) => row.value,
            sortable: true,
            sortValue: (row) => row.value,
          },
        ]}
        rows={[
          { id: '1', value: 'beta' },
          { id: '2', value: 2 },
          { id: '3', value: 'alpha' },
          { id: '4', value: 1 },
        ]}
        rowKey={(row) => row.id}
      />
    );
    await user.click(screen.getByRole('button', { name: /Value/ }));
    expect(columnText(0)).toEqual(['1', '2', 'alpha', 'beta']);
  });

  it('shows the empty state across every column when there are no rows', () => {
    const { rerender } = render(
      <Table
        label="Scopes"
        columns={COLUMNS}
        rows={[]}
        rowKey={(row) => row.id}
      />
    );
    const cell = screen.getByRole('cell');
    expect(cell.textContent).toBe('Nothing to show.');
    expect(cell.getAttribute('colspan')).toBe('3');
    rerender(
      <Table
        label="Scopes"
        columns={COLUMNS}
        rows={[]}
        rowKey={(row) => row.id}
        emptyState="No scopes yet."
        className="extra"
      />
    );
    expect(screen.getByRole('cell').textContent).toBe('No scopes yet.');
    expect(screen.getByRole('table').parentElement?.className).toBe(
      'wp-table-wrapper extra'
    );
  });

  it('applies column width, classes, vertical alignment and per-cell classes', () => {
    const columns: readonly TableColumn<Scope>[] = [
      {
        key: 'name',
        header: 'Name',
        cell: (row) => row.name,
        width: '12rem',
        className: 'name-col',
        verticalAlign: 'top',
        cellClassName: (row) => (row.owner === 'sec' ? 'is-sec' : undefined),
      },
      {
        key: 'agents',
        header: 'Agents',
        cell: (row) => row.agents,
        align: 'end',
        verticalAlign: 'bottom',
      },
      {
        key: 'owner',
        header: 'Owner',
        cell: (row) => row.owner,
        verticalAlign: 'middle',
      },
    ];
    render(
      <Table
        label="Scopes"
        columns={columns}
        rows={ROWS}
        rowKey={(row) => row.id}
      />
    );
    const [nameHead, agentsHead] = screen.getAllByRole('columnheader');
    expect(nameHead?.className).toBe('wp-table-head name-col');
    expect(nameHead?.style.width).toBe('12rem');
    expect(agentsHead?.hasAttribute('style')).toBe(false);
    const [, billing, auth] = screen.getAllByRole('row');
    const billingCells = within(billing ?? document.body).getAllByRole('cell');
    expect(billingCells.map((cell) => cell.className)).toEqual([
      'wp-table-cell wp-table-cell--top name-col',
      'wp-table-cell wp-table-cell--end wp-table-cell--bottom',
      'wp-table-cell',
    ]);
    expect(
      within(auth ?? document.body).getAllByRole('cell')[0]?.className
    ).toBe('wp-table-cell wp-table-cell--top name-col is-sec');
  });
});
