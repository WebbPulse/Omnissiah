import { cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { useState } from 'react';
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest';

import { Field, Select, type SelectOption } from './index';

afterEach(cleanup);

beforeAll(() => {
  Element.prototype.hasPointerCapture = () => false;
  Element.prototype.releasePointerCapture = () => undefined;
  Element.prototype.scrollIntoView = () => undefined;
});

const OPTIONS: readonly SelectOption[] = [
  { value: 'low', label: 'Low' },
  { value: 'medium', label: 'Medium' },
  { value: 'high', label: 'High', disabled: true },
  { value: 'urgent', label: 'Urgent' },
];

describe('Select', () => {
  it('shows the placeholder in a combobox trigger until a value is chosen', () => {
    render(
      <Select aria-label="Priority" options={OPTIONS} placeholder="Pick one" />
    );
    const trigger = screen.getByRole('combobox', { name: 'Priority' });
    expect(trigger.textContent).toContain('Pick one');
    expect(trigger.getAttribute('aria-expanded')).toBe('false');
  });

  it('opens with the keyboard, skips disabled options and chooses with Enter', async () => {
    const user = userEvent.setup();
    const onValueChange = vi.fn();
    render(
      <Select
        aria-label="Priority"
        options={OPTIONS}
        defaultValue="medium"
        onValueChange={onValueChange}
      />
    );
    const trigger = screen.getByRole('combobox');
    await user.tab();
    expect(document.activeElement).toBe(trigger);
    await user.keyboard('{Enter}');
    const listbox = screen.getByRole('listbox');
    expect(listbox).toBeDefined();
    expect(
      screen.getByRole('option', { name: 'High' }).getAttribute('aria-disabled')
    ).toBe('true');
    await user.keyboard('{ArrowDown}');
    await user.keyboard('{Enter}');
    expect(onValueChange).toHaveBeenCalledWith('urgent');
    expect(screen.queryByRole('listbox')).toBeNull();
    expect(trigger.textContent).toContain('Urgent');
  });

  it('closes on Escape without changing the value', async () => {
    const user = userEvent.setup();
    const onValueChange = vi.fn();
    render(
      <Select
        aria-label="Priority"
        options={OPTIONS}
        defaultValue="low"
        onValueChange={onValueChange}
      />
    );
    screen.getByRole('combobox').focus();
    await user.keyboard('{ArrowDown}');
    expect(screen.getByRole('listbox')).toBeDefined();
    await user.keyboard('{ArrowDown}{Escape}');
    expect(screen.queryByRole('listbox')).toBeNull();
    expect(onValueChange).not.toHaveBeenCalled();
    expect(screen.getByRole('combobox').textContent).toContain('Low');
  });

  it('follows a controlled value', async () => {
    const user = userEvent.setup();

    /**
     * Holds the select's value and shows it.
     *
     * @returns The controlled select and its value as text.
     */
    function Harness(): React.JSX.Element {
      const [value, setValue] = useState('low');
      return (
        <>
          <Select
            aria-label="Priority"
            options={OPTIONS}
            value={value}
            onValueChange={setValue}
          />
          <output>{value}</output>
        </>
      );
    }

    render(<Harness />);
    screen.getByRole('combobox').focus();
    await user.keyboard('{Enter}');
    await user.click(screen.getByRole('option', { name: 'Urgent' }));
    expect(screen.getByRole('status').textContent).toBe('urgent');
  });

  it('takes its label, description and invalid state from a Field', () => {
    render(
      <Field label="Priority" error="Choose a priority." required>
        {(control) => (
          <Select {...control} options={OPTIONS} className="extra" disabled />
        )}
      </Field>
    );
    const trigger = screen.getByRole('combobox', { name: /Priority/ });
    expect(trigger.getAttribute('aria-invalid')).toBe('true');
    expect(trigger.getAttribute('aria-required')).toBe('true');
    expect(
      document.getElementById(trigger.getAttribute('aria-describedby') ?? '')
        ?.textContent
    ).toBe('Choose a priority.');
    expect(trigger.className).toBe('wp-select-trigger extra');
    expect(trigger.hasAttribute('disabled')).toBe(true);
  });
  it('starts open with defaultOpen', () => {
    render(<Select aria-label="Priority" options={OPTIONS} defaultOpen />);
    expect(screen.getByRole('listbox')).toBeDefined();
    expect(
      screen
        .getByRole('combobox', { name: 'Priority', hidden: true })
        .getAttribute('aria-expanded')
    ).toBe('true');
  });

  it('follows a controlled open state and reports open changes', async () => {
    const user = userEvent.setup();
    const onOpenChange = vi.fn();
    const { rerender } = render(
      <Select
        aria-label="Priority"
        options={OPTIONS}
        open={false}
        onOpenChange={onOpenChange}
      />
    );
    await user.click(screen.getByRole('combobox', { name: 'Priority' }));
    expect(onOpenChange).toHaveBeenCalledWith(true);
    expect(screen.queryByRole('listbox')).toBeNull();
    rerender(
      <Select
        aria-label="Priority"
        options={OPTIONS}
        open
        onOpenChange={onOpenChange}
      />
    );
    expect(screen.getByRole('listbox')).toBeDefined();
  });
});
