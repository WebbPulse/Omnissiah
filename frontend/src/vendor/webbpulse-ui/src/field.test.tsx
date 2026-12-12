import { cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { createRef } from 'react';
import { afterEach, describe, expect, it } from 'vitest';

import { Field, Input, Switch } from './index';

afterEach(cleanup);

describe('Field', () => {
  it('labels its control and leaves it undescribed and valid with no hint or error', () => {
    render(<Field label="Name">{(control) => <Input {...control} />}</Field>);
    const input = screen.getByRole('textbox', { name: 'Name' });
    expect(input.hasAttribute('aria-describedby')).toBe(false);
    expect(input.getAttribute('aria-invalid')).toBe('false');
    expect(input.hasAttribute('aria-required')).toBe(false);
  });

  it('describes the control by its hint and error and marks it invalid', () => {
    render(
      <Field label="Slug" hint="Lowercase letters only." error="Already taken.">
        {(control) => <Input {...control} />}
      </Field>
    );
    const input = screen.getByRole('textbox', { name: 'Slug' });
    expect(input.getAttribute('aria-invalid')).toBe('true');
    const described = (input.getAttribute('aria-describedby') ?? '')
      .split(' ')
      .map((id) => document.getElementById(id)?.textContent);
    expect(described).toEqual(['Lowercase letters only.', 'Already taken.']);
  });

  it('announces the error as an alert', () => {
    render(
      <Field label="Slug" error="Already taken.">
        {(control) => <Input {...control} />}
      </Field>
    );
    const alert = screen.getByRole('alert');
    expect(alert.textContent).toBe('Already taken.');
    expect(
      screen
        .getByRole('textbox', { name: 'Slug' })
        .getAttribute('aria-describedby')
    ).toBe(alert.id);
  });

  it('shows no alert without an error', () => {
    render(
      <Field label="Slug" hint="Lowercase letters only.">
        {(control) => <Input {...control} />}
      </Field>
    );
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('describes the control by the hint alone when there is no error', () => {
    render(
      <Field label="Slug" hint="Lowercase letters only." error={null}>
        {(control) => <Input {...control} />}
      </Field>
    );
    const input = screen.getByRole('textbox');
    expect(input.getAttribute('aria-invalid')).toBe('false');
    expect(
      document.getElementById(input.getAttribute('aria-describedby') ?? '')
        ?.textContent
    ).toBe('Lowercase letters only.');
  });

  it('marks a required control and keeps a given id', () => {
    render(
      <Field label="Email" required id="email" className="extra">
        {(control) => <Input type="email" {...control} />}
      </Field>
    );
    const input = screen.getByRole('textbox', { name: /Email/ });
    expect(input.id).toBe('email');
    expect(input.getAttribute('aria-required')).toBe('true');
    expect(input.parentElement?.className).toBe('wp-field extra');
  });

  it('labels a Switch so clicking the label toggles it', async () => {
    const user = userEvent.setup();
    render(
      <Field label="Enabled">{(control) => <Switch {...control} />}</Field>
    );
    await user.click(screen.getByText('Enabled'));
    expect(
      screen
        .getByRole('switch', { name: 'Enabled' })
        .getAttribute('aria-checked')
    ).toBe('true');
  });
});

describe('Input', () => {
  it('takes typed text, a consumer class and a ref', async () => {
    const user = userEvent.setup();
    const ref = createRef<HTMLInputElement>();
    render(<Input aria-label="Search" className="extra" ref={ref} />);
    const input = screen.getByRole('textbox', { name: 'Search' });
    await user.type(input, 'abc');
    expect(ref.current?.value).toBe('abc');
    expect(input.className).toBe('wp-input extra');
  });
});
