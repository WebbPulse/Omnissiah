import { cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { useState } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { Switch } from './index';

afterEach(cleanup);

describe('Switch', () => {
  it('exposes role switch with aria-checked and toggles on click when uncontrolled', async () => {
    const user = userEvent.setup();
    const onCheckedChange = vi.fn();
    render(<Switch aria-label="Enabled" onCheckedChange={onCheckedChange} />);
    const control = screen.getByRole('switch', { name: 'Enabled' });
    expect(control.getAttribute('aria-checked')).toBe('false');
    expect(control.className).toBe('wp-switch');
    await user.click(control);
    expect(control.getAttribute('aria-checked')).toBe('true');
    expect(onCheckedChange).toHaveBeenCalledWith(true);
  });

  it('toggles with Space and Enter from the keyboard', async () => {
    const user = userEvent.setup();
    render(<Switch aria-label="Enabled" defaultChecked />);
    const control = screen.getByRole('switch');
    expect(control.getAttribute('aria-checked')).toBe('true');
    await user.tab();
    expect(document.activeElement).toBe(control);
    await user.keyboard(' ');
    expect(control.getAttribute('aria-checked')).toBe('false');
    await user.keyboard('{Enter}');
    expect(control.getAttribute('aria-checked')).toBe('true');
  });

  it('follows a controlled checked prop', async () => {
    const user = userEvent.setup();

    /**
     * Holds the switch's state, with a label bound to it.
     *
     * @returns The label, the switch and its state as text.
     */
    function Harness(): React.JSX.Element {
      const [checked, setChecked] = useState(false);
      return (
        <>
          <label htmlFor="notify">Notify</label>
          <Switch id="notify" checked={checked} onCheckedChange={setChecked} />
          <output>{checked ? 'on' : 'off'}</output>
        </>
      );
    }

    render(<Harness />);
    await user.click(screen.getByText('Notify'));
    expect(
      screen
        .getByRole('switch', { name: 'Notify' })
        .getAttribute('aria-checked')
    ).toBe('true');
    expect(screen.getByRole('status').textContent).toBe('on');
  });

  it('stays put while controlled and the parent ignores the change', async () => {
    const user = userEvent.setup();
    const onCheckedChange = vi.fn();
    render(
      <Switch
        aria-label="Locked"
        checked={false}
        onCheckedChange={onCheckedChange}
      />
    );
    await user.click(screen.getByRole('switch'));
    expect(onCheckedChange).toHaveBeenCalledWith(true);
    expect(screen.getByRole('switch').getAttribute('aria-checked')).toBe(
      'false'
    );
  });

  it('does not toggle while disabled', async () => {
    const user = userEvent.setup();
    const onCheckedChange = vi.fn();
    render(
      <Switch
        aria-label="Enabled"
        disabled
        className="extra"
        onCheckedChange={onCheckedChange}
      />
    );
    const control = screen.getByRole('switch');
    await user.click(control);
    expect(onCheckedChange).not.toHaveBeenCalled();
    expect(control.className).toBe('wp-switch extra');
  });
});
