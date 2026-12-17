import { cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { useState } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { Checkbox } from './index';

afterEach(cleanup);

describe('Checkbox', () => {
  it('toggles on click and Space when uncontrolled', async () => {
    const user = userEvent.setup();
    const onCheckedChange = vi.fn();
    render(
      <Checkbox aria-label="Select row" onCheckedChange={onCheckedChange} />
    );
    const box = screen.getByRole('checkbox', { name: 'Select row' });
    expect(box.getAttribute('aria-checked')).toBe('false');
    await user.click(box);
    expect(box.getAttribute('aria-checked')).toBe('true');
    expect(onCheckedChange).toHaveBeenLastCalledWith(true);
    await user.keyboard(' ');
    expect(box.getAttribute('aria-checked')).toBe('false');
  });

  it('reports mixed for indeterminate and shows the dash', () => {
    render(<Checkbox aria-label="Select all" checked="indeterminate" />);
    const box = screen.getByRole('checkbox');
    expect(box.getAttribute('aria-checked')).toBe('mixed');
    expect(box.querySelector('.wp-checkbox-dash')).not.toBeNull();
  });

  it('follows a controlled checked prop, named by its label', async () => {
    const user = userEvent.setup();

    /**
     * Holds the checkbox's state.
     *
     * @returns A label and the controlled checkbox.
     */
    function Harness(): React.JSX.Element {
      const [checked, setChecked] = useState<boolean | 'indeterminate'>(true);
      return (
        <>
          <label htmlFor="terms">Accept terms</label>
          <Checkbox
            id="terms"
            className="extra"
            checked={checked}
            onCheckedChange={setChecked}
          />
        </>
      );
    }

    render(<Harness />);
    const box = screen.getByRole('checkbox', { name: 'Accept terms' });
    expect(box.className).toBe('wp-checkbox extra');
    await user.click(screen.getByText('Accept terms'));
    expect(box.getAttribute('aria-checked')).toBe('false');
  });

  it('does not toggle while disabled', async () => {
    const user = userEvent.setup();
    const onCheckedChange = vi.fn();
    render(
      <Checkbox aria-label="Row" disabled onCheckedChange={onCheckedChange} />
    );
    await user.click(screen.getByRole('checkbox'));
    expect(onCheckedChange).not.toHaveBeenCalled();
  });
});
