import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { useState } from 'react';
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest';

import {
  Combobox,
  ComboboxList,
  Field,
  matchComboboxOption,
  type ComboboxOption,
} from './index';

afterEach(cleanup);

beforeAll(() => {
  Element.prototype.hasPointerCapture = () => false;
  Element.prototype.releasePointerCapture = () => undefined;
  Element.prototype.scrollIntoView = () => undefined;
});

const FRUIT: readonly ComboboxOption[] = [
  { value: 'apple', label: 'Apple', keywords: ['pomme'] },
  { value: 'banana', label: 'Banana', disabled: true },
  { value: 'cherry', label: 'Cherry', detail: 'stone fruit' },
  { value: 'damson', label: 'Damson' },
];

/**
 * Reads the option the combobox marks active.
 *
 * @returns The active option's text, or null when none is active.
 */
function activeOption(): string | null {
  const input = screen.getByRole('combobox');
  const id = input.getAttribute('aria-activedescendant');
  return id === null
    ? null
    : (document.getElementById(id)?.textContent ?? null);
}

/**
 * Lists the visible option names.
 *
 * @returns The options' text, in order.
 */
function optionNames(): string[] {
  return screen
    .queryAllByRole('option')
    .map((option) => option.textContent ?? '');
}

describe('matchComboboxOption', () => {
  it('matches label, detail, group and keywords without regard to case', () => {
    const option: ComboboxOption = {
      value: 'a',
      label: 'Alice',
      detail: 'Engineering',
      group: 'People',
      keywords: ['alice@example.com'],
    };
    expect(matchComboboxOption(option, '')).toBe(true);
    expect(matchComboboxOption(option, 'ALI')).toBe(true);
    expect(matchComboboxOption(option, 'engin')).toBe(true);
    expect(matchComboboxOption(option, 'people')).toBe(true);
    expect(matchComboboxOption(option, 'example.com')).toBe(true);
    expect(matchComboboxOption(option, 'bob')).toBe(false);
  });
});

describe('ComboboxList', () => {
  it('wires the search field to the listbox in the ARIA combobox pattern', () => {
    render(
      <ComboboxList
        label="Fruit"
        options={FRUIT}
        selected={[]}
        onSelect={vi.fn()}
      />
    );
    const input = screen.getByRole('combobox', { name: 'Fruit' });
    const listbox = screen.getByRole('listbox', { name: 'Fruit' });
    expect(input.getAttribute('aria-controls')).toBe(listbox.id);
    expect(input.getAttribute('aria-autocomplete')).toBe('list');
    expect(input.getAttribute('aria-expanded')).toBe('true');
    expect(document.activeElement).toBe(input);
    expect(activeOption()).toBe('Apple');
  });

  it('filters as the user types, matching keywords and detail', async () => {
    const user = userEvent.setup();
    render(
      <ComboboxList
        label="Fruit"
        options={FRUIT}
        selected={[]}
        onSelect={vi.fn()}
      />
    );
    await user.keyboard('pomme');
    expect(optionNames()).toEqual(['Apple']);
    await user.clear(screen.getByRole('combobox'));
    await user.keyboard('stone');
    expect(optionNames()).toEqual(['Cherrystone fruit']);
    await user.keyboard('zzz');
    expect(optionNames()).toEqual([]);
    expect(screen.getByRole('status').textContent).toBe('No results');
  });

  it('moves with the arrows, wrapping and skipping disabled options, and picks with Enter', async () => {
    const user = userEvent.setup();
    const onSelect = vi.fn();
    render(
      <ComboboxList
        label="Fruit"
        options={FRUIT}
        selected={[]}
        onSelect={onSelect}
      />
    );
    await user.keyboard('{ArrowDown}');
    expect(activeOption()).toBe('Cherrystone fruit');
    await user.keyboard('{ArrowDown}{ArrowDown}');
    expect(activeOption()).toBe('Apple');
    await user.keyboard('{ArrowUp}');
    expect(activeOption()).toBe('Damson');
    await user.keyboard('{Home}');
    expect(activeOption()).toBe('Apple');
    await user.keyboard('{End}{Enter}');
    expect(onSelect).toHaveBeenCalledWith('damson');
  });

  it('starts on the first selected option and marks selection with aria-selected', () => {
    render(
      <ComboboxList
        label="Fruit"
        options={FRUIT}
        selected={['cherry']}
        onSelect={vi.fn()}
      />
    );
    expect(activeOption()).toBe('Cherrystone fruit✓');
    expect(
      screen
        .getByRole('option', { name: /Cherry/ })
        .getAttribute('aria-selected')
    ).toBe('true');
    expect(
      screen
        .getByRole('option', { name: 'Apple' })
        .getAttribute('aria-selected')
    ).toBe('false');
  });

  it('ignores clicks on disabled options and picks enabled ones on click', async () => {
    const user = userEvent.setup();
    const onSelect = vi.fn();
    render(
      <ComboboxList
        label="Fruit"
        options={FRUIT}
        selected={[]}
        onSelect={onSelect}
      />
    );
    await user.click(screen.getByRole('option', { name: 'Banana' }));
    expect(onSelect).not.toHaveBeenCalled();
    await user.click(screen.getByRole('option', { name: 'Damson' }));
    expect(onSelect).toHaveBeenCalledWith('damson');
  });

  it('marks the listbox multiselectable and draws a checkbox or radio per option in multiple mode', () => {
    render(
      <ComboboxList
        label="Labels"
        multiple
        options={[
          { value: 'any', label: 'Any', exclusive: true },
          { value: 'bug', label: 'Bug' },
        ]}
        selected={['bug']}
        onSelect={vi.fn()}
      />
    );
    const listbox = screen.getByRole('listbox');
    expect(listbox.getAttribute('aria-multiselectable')).toBe('true');
    expect(
      listbox.querySelector('.wp-combobox-radio')?.getAttribute('data-state')
    ).toBe('unchecked');
    expect(
      listbox.querySelector('.wp-combobox-check')?.getAttribute('data-state')
    ).toBe('checked');
  });

  it('keeps groups together under labelled headings in navigation order', async () => {
    const user = userEvent.setup();
    render(
      <ComboboxList
        label="People"
        options={[
          { value: 'a', label: 'Ann', group: 'Team' },
          { value: 'b', label: 'Bob', group: 'Others' },
          { value: 'c', label: 'Cat', group: 'Team' },
        ]}
        selected={[]}
        onSelect={vi.fn()}
      />
    );
    expect(optionNames()).toEqual(['Ann', 'Cat', 'Bob']);
    expect(screen.getByRole('group', { name: 'Team' })).toBeDefined();
    await user.keyboard('{ArrowDown}');
    expect(activeOption()).toBe('Cat');
  });

  it('offers a create row for unmatched text and hands it the trimmed text', async () => {
    const user = userEvent.setup();
    const onCreate = vi.fn();
    render(
      <ComboboxList
        label="Fruit"
        options={FRUIT}
        selected={[]}
        onSelect={vi.fn()}
        onCreate={onCreate}
      />
    );
    await user.keyboard('apple');
    expect(optionNames()).toEqual(['Apple']);
    await user.clear(screen.getByRole('combobox'));
    await user.keyboard(' Fig ');
    expect(optionNames()).toEqual(['+Create "Fig"']);
    await user.keyboard('{Enter}');
    expect(onCreate).toHaveBeenCalledWith('Fig');
    expect(screen.getByRole('combobox')).toHaveProperty('value', '');
  });

  it('picks by shortcut while the search is empty, and sends Alt picks to onSelectOnly', async () => {
    const user = userEvent.setup();
    const onSelect = vi.fn();
    const onSelectOnly = vi.fn();
    render(
      <ComboboxList
        label="Priority"
        options={[
          { value: 'high', label: 'High', shortcut: '1' },
          { value: 'low', label: 'Low', shortcut: '2' },
        ]}
        selected={[]}
        onSelect={onSelect}
        onSelectOnly={onSelectOnly}
      />
    );
    await user.keyboard('2');
    expect(onSelect).toHaveBeenCalledWith('low');
    await user.keyboard('{Alt>}{Enter}{/Alt}');
    expect(onSelectOnly).toHaveBeenCalledWith('high');
  });

  it('leads with an option read from the search text and keeps server-filtered options with filter false', async () => {
    const user = userEvent.setup();
    const onQueryChange = vi.fn();
    render(
      <ComboboxList
        label="Due"
        options={[{ value: 'today', label: 'Today' }]}
        selected={[]}
        onSelect={vi.fn()}
        filter={false}
        onQueryChange={onQueryChange}
        leadOption={(query) =>
          /^\d+$/.test(query.trim())
            ? { value: `in-${query.trim()}`, label: `In ${query.trim()} days` }
            : null
        }
      />
    );
    await user.keyboard('3');
    expect(optionNames()).toEqual(['In 3 days', 'Today']);
    expect(onQueryChange).toHaveBeenLastCalledWith('3');
  });

  it('shows the loading and error messages in place of the options', () => {
    const { rerender } = render(
      <ComboboxList
        label="Fruit"
        options={FRUIT}
        selected={[]}
        onSelect={vi.fn()}
        loading
      />
    );
    expect(optionNames()).toEqual([]);
    expect(screen.getByRole('status').textContent).toBe('Loading…');
    expect(screen.getByRole('combobox').getAttribute('aria-busy')).toBe('true');
    rerender(
      <ComboboxList
        label="Fruit"
        options={FRUIT}
        selected={[]}
        onSelect={vi.fn()}
        error="Failed"
      />
    );
    expect(screen.getByRole('alert').textContent).toBe('Failed');
  });
});

describe('Combobox', () => {
  it('opens from the trigger, focuses the search, picks with the keyboard and closes', async () => {
    const user = userEvent.setup();
    const onValueChange = vi.fn();
    render(
      <Combobox
        label="Fruit"
        aria-label="Fruit"
        options={FRUIT}
        placeholder="Pick a fruit"
        onValueChange={onValueChange}
      />
    );
    const trigger = screen.getByRole('button', { name: 'Fruit' });
    expect(trigger.textContent).toContain('Pick a fruit');
    expect(trigger.getAttribute('aria-expanded')).toBe('false');
    await user.click(trigger);
    expect(trigger.getAttribute('aria-expanded')).toBe('true');
    expect(document.activeElement).toBe(screen.getByRole('combobox'));
    await user.keyboard('dam{Enter}');
    expect(onValueChange).toHaveBeenCalledWith('damson');
    expect(screen.queryByRole('listbox')).toBeNull();
    expect(trigger.textContent).toContain('Damson');
    await waitFor(() => {
      expect(document.activeElement).toBe(trigger);
    });
  });

  it('closes on Escape without changing the value and returns focus to the trigger', async () => {
    const user = userEvent.setup();
    const onValueChange = vi.fn();
    render(
      <Combobox
        label="Fruit"
        aria-label="Fruit"
        options={FRUIT}
        defaultValue="apple"
        onValueChange={onValueChange}
      />
    );
    const trigger = screen.getByRole('button', { name: 'Fruit' });
    await user.click(trigger);
    await user.keyboard('{ArrowDown}{Escape}');
    expect(screen.queryByRole('listbox')).toBeNull();
    expect(onValueChange).not.toHaveBeenCalled();
    expect(trigger.textContent).toContain('Apple');
    await waitFor(() => {
      expect(document.activeElement).toBe(trigger);
    });
  });

  it('follows a controlled value and clears it when clearable', async () => {
    const user = userEvent.setup();
    /**
     * Holds the value in state the way an application form does.
     *
     * @returns The combobox and a readout of its value.
     */
    function Controlled(): React.JSX.Element {
      const [value, setValue] = useState<string | null>('cherry');
      return (
        <>
          <Combobox
            label="Fruit"
            aria-label="Fruit"
            options={FRUIT}
            value={value}
            onValueChange={setValue}
            clearable
          />
          <output>{value ?? 'none'}</output>
        </>
      );
    }
    render(<Controlled />);
    await user.click(screen.getByRole('button', { name: 'Fruit' }));
    await user.keyboard('{Enter}');
    expect(screen.getByText('none')).toBeDefined();
  });

  it('toggles several values in multiple mode and keeps the popover open', async () => {
    const user = userEvent.setup();
    const onValueChange = vi.fn();
    const { container } = render(
      <form>
        <Combobox
          multiple
          label="Fruit"
          aria-label="Fruit"
          name="fruit"
          options={FRUIT}
          defaultValue={['apple']}
          onValueChange={onValueChange}
        />
      </form>
    );
    const trigger = screen.getByRole('button', { name: 'Fruit' });
    await user.click(trigger);
    await user.click(screen.getByRole('option', { name: 'Damson' }));
    expect(onValueChange).toHaveBeenLastCalledWith(['apple', 'damson']);
    await user.click(screen.getByRole('option', { name: 'Apple' }));
    expect(onValueChange).toHaveBeenLastCalledWith(['damson']);
    expect(screen.getByRole('listbox')).toBeDefined();
    expect(trigger.textContent).toContain('Damson');
    const form = container.querySelector('form');
    expect(form === null ? [] : new FormData(form).getAll('fruit')).toEqual([
      'damson',
    ]);
  });

  it('loads options for the search text, aborting stale requests, and keeps the chosen label', async () => {
    const user = userEvent.setup();
    const signals: AbortSignal[] = [];
    const loadOptions = vi.fn(
      (query: string, signal: AbortSignal): Promise<ComboboxOption[]> => {
        signals.push(signal);
        return Promise.resolve(
          FRUIT.filter((option) => matchComboboxOption(option, query))
        );
      }
    );
    const onValueChange = vi.fn();
    render(
      <Combobox
        label="Fruit"
        aria-label="Fruit"
        loadOptions={loadOptions}
        loadDelay={0}
        onValueChange={onValueChange}
      />
    );
    await user.click(screen.getByRole('button', { name: 'Fruit' }));
    await waitFor(() => {
      expect(optionNames()).toHaveLength(4);
    });
    expect(loadOptions).toHaveBeenCalledWith('', expect.any(AbortSignal));
    await user.keyboard('cher');
    await waitFor(() => {
      expect(optionNames()).toEqual(['Cherrystone fruit']);
    });
    expect(loadOptions).toHaveBeenLastCalledWith(
      'cher',
      expect.any(AbortSignal)
    );
    expect(signals.slice(0, -1).every((signal) => signal.aborted)).toBe(true);
    await user.keyboard('{Enter}');
    expect(onValueChange).toHaveBeenCalledWith('cherry');
    expect(screen.getByRole('button', { name: 'Fruit' }).textContent).toContain(
      'Cherry'
    );
  });

  it('shows the error message when the loader rejects', async () => {
    const user = userEvent.setup();
    render(
      <Combobox
        label="Fruit"
        aria-label="Fruit"
        loadOptions={() => Promise.reject(new Error('down'))}
        loadDelay={0}
      />
    );
    await user.click(screen.getByRole('button', { name: 'Fruit' }));
    await waitFor(() => {
      expect(screen.getByRole('alert').textContent).toBe(
        'Could not load options'
      );
    });
  });

  it('closes after creating in single mode', async () => {
    const user = userEvent.setup();
    const onCreate = vi.fn();
    render(
      <Combobox
        label="Maker"
        aria-label="Maker"
        options={[]}
        onCreate={onCreate}
        createLabel={(text) => `Add ${text}`}
      />
    );
    await user.click(screen.getByRole('button', { name: 'Maker' }));
    await user.keyboard('Acme');
    expect(optionNames()).toEqual(['+Add Acme']);
    await user.keyboard('{Enter}');
    expect(onCreate).toHaveBeenCalledWith('Acme');
    expect(screen.queryByRole('listbox')).toBeNull();
  });

  it('takes its id and description from a Field, and stays shut while disabled', async () => {
    const user = userEvent.setup();
    render(
      <Field label="Fruit" hint="Pick one.">
        {(control) => (
          <Combobox {...control} label="Fruit" options={FRUIT} disabled />
        )}
      </Field>
    );
    const trigger = screen.getByRole('button', { name: 'Fruit' });
    expect(trigger.getAttribute('aria-describedby')).not.toBeNull();
    await user.click(trigger);
    expect(screen.queryByRole('listbox')).toBeNull();
  });

  it('honours a controlled open state', () => {
    const onOpenChange = vi.fn();
    const { rerender } = render(
      <Combobox
        label="Fruit"
        aria-label="Fruit"
        options={FRUIT}
        open
        onOpenChange={onOpenChange}
      />
    );
    expect(screen.getByRole('listbox')).toBeDefined();
    act(() => {
      rerender(
        <Combobox
          label="Fruit"
          aria-label="Fruit"
          options={FRUIT}
          open={false}
          onOpenChange={onOpenChange}
        />
      );
    });
    expect(screen.queryByRole('listbox')).toBeNull();
  });
});
