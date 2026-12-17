import { cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { createRef } from 'react';
import { afterEach, describe, expect, it } from 'vitest';

import { Field, Input, inputVariants, Textarea } from './index';

afterEach(cleanup);

describe('Textarea', () => {
  it('shares the Input classes and adds the multiline variant', () => {
    render(
      <>
        <Input aria-label="Title" />
        <Textarea aria-label="Notes" className="extra" />
      </>
    );
    expect(screen.getByRole('textbox', { name: 'Title' }).className).toBe(
      'wp-input'
    );
    expect(screen.getByRole('textbox', { name: 'Notes' }).className).toBe(
      'wp-input wp-input--multiline extra'
    );
    expect(inputVariants({ multiline: true })).toBe(
      'wp-input wp-input--multiline'
    );
  });

  it('is labelled, described and marked invalid by a Field', () => {
    render(
      <Field label="Notes" hint="Markdown works" error="Too long">
        {(control) => <Textarea {...control} />}
      </Field>
    );
    const textarea = screen.getByRole('textbox', { name: 'Notes' });
    expect(textarea.tagName).toBe('TEXTAREA');
    expect(textarea.getAttribute('aria-invalid')).toBe('true');
    expect(textarea.getAttribute('aria-describedby')).toBeTruthy();
  });

  it('takes typing and forwards its ref', async () => {
    const user = userEvent.setup();
    const ref = createRef<HTMLTextAreaElement>();
    render(<Textarea aria-label="Notes" ref={ref} rows={4} />);
    await user.type(screen.getByRole('textbox', { name: 'Notes' }), 'a\nb');
    expect(ref.current?.value).toBe('a\nb');
    expect(ref.current?.rows).toBe(4);
  });
});
