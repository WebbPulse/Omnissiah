import { cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { createRef } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { Button, buttonVariants } from './index';

afterEach(cleanup);

describe('Button', () => {
  it('renders a primary, medium button of type button by default', () => {
    render(<Button>Save</Button>);
    const button = screen.getByRole('button', { name: 'Save' });
    expect(button.tagName).toBe('BUTTON');
    expect(button.getAttribute('type')).toBe('button');
    expect(button.className).toBe('wp-button wp-button--primary wp-button--md');
  });

  it.each([
    ['primary', 'wp-button--primary'],
    ['secondary', 'wp-button--secondary'],
    ['outline', 'wp-button--outline'],
    ['ghost', 'wp-button--ghost'],
    ['destructive', 'wp-button--destructive'],
    ['destructive-outline', 'wp-button--destructive-outline'],
    ['inverse', 'wp-button--inverse'],
    ['link', 'wp-button--link'],
  ] as const)('applies the %s variant class', (variant, expected) => {
    render(<Button variant={variant}>Go</Button>);
    const { classList } = screen.getByRole('button');
    expect(classList.contains('wp-button')).toBe(true);
    expect(classList.contains(expected)).toBe(true);
  });

  it.each([
    ['sm', 'wp-button--sm'],
    ['md', 'wp-button--md'],
    ['lg', 'wp-button--lg'],
    ['icon', 'wp-button--icon'],
  ] as const)('applies the %s size class', (size, expected) => {
    render(
      <Button size={size} aria-label="Go">
        G
      </Button>
    );
    expect(screen.getByRole('button').classList.contains(expected)).toBe(true);
  });

  it('appends a consumer class after the variant classes', () => {
    render(<Button className="extra">Go</Button>);
    expect(screen.getByRole('button').className).toBe(
      'wp-button wp-button--primary wp-button--md extra'
    );
  });

  it('exposes the same classes through buttonVariants', () => {
    expect(buttonVariants({ variant: 'ghost', size: 'sm' })).toBe(
      'wp-button wp-button--ghost wp-button--sm'
    );
  });

  it('keeps an explicit submit type', () => {
    render(<Button type="submit">Send</Button>);
    expect(screen.getByRole('button').getAttribute('type')).toBe('submit');
  });

  it('activates on click, Enter and Space', async () => {
    const user = userEvent.setup();
    const onClick = vi.fn();
    render(<Button onClick={onClick}>Go</Button>);
    const button = screen.getByRole('button');
    await user.click(button);
    button.focus();
    await user.keyboard('{Enter}');
    await user.keyboard(' ');
    expect(onClick).toHaveBeenCalledTimes(3);
  });

  it('does not activate while disabled', async () => {
    const user = userEvent.setup();
    const onClick = vi.fn();
    render(
      <Button disabled onClick={onClick}>
        Go
      </Button>
    );
    const button = screen.getByRole('button');
    expect(button.hasAttribute('disabled')).toBe(true);
    await user.click(button);
    await user.keyboard('{Enter}');
    expect(onClick).not.toHaveBeenCalled();
  });

  it('disables itself, marks itself busy and shows a hidden spinner while loading', async () => {
    const user = userEvent.setup();
    const onClick = vi.fn();
    render(
      <Button loading onClick={onClick}>
        Save
      </Button>
    );
    const button = screen.getByRole('button', { name: 'Save' });
    expect(button.hasAttribute('disabled')).toBe(true);
    expect(button.getAttribute('aria-busy')).toBe('true');
    const spinner = button.querySelector('.wp-spinner');
    expect(spinner?.getAttribute('aria-hidden')).toBe('true');
    await user.click(button);
    expect(onClick).not.toHaveBeenCalled();
  });

  it('announces the spinner as a labelled status while loading with a busyLabel', () => {
    render(
      <Button loading busyLabel="Saving">
        Save
      </Button>
    );
    const status = screen.getByRole('status', { name: 'Saving' });
    const button = screen.getByRole('button', { name: 'Saving Save' });
    expect(button.contains(status)).toBe(true);
    expect(button.getAttribute('aria-busy')).toBe('true');
    expect(status.querySelector('.wp-spinner--sm')).not.toBeNull();
  });

  it('shows no status for a busyLabel when not loading', () => {
    render(<Button busyLabel="Saving">Save</Button>);
    expect(screen.queryByRole('status')).toBeNull();
    expect(screen.getByRole('button', { name: 'Save' })).toBeDefined();
  });

  it('is neither busy nor disabled when not loading', () => {
    render(<Button>Save</Button>);
    const button = screen.getByRole('button');
    expect(button.hasAttribute('aria-busy')).toBe(false);
    expect(button.hasAttribute('disabled')).toBe(false);
    expect(button.querySelector('.wp-spinner')).toBeNull();
  });

  it('renders the child element with the button classes when asChild is set', () => {
    render(
      <Button asChild variant="outline" className="extra">
        <a href="/settings">Settings</a>
      </Button>
    );
    const link = screen.getByRole('link', { name: 'Settings' });
    expect(link.tagName).toBe('A');
    expect(link.getAttribute('href')).toBe('/settings');
    expect(link.className).toBe(
      'wp-button wp-button--outline wp-button--md extra'
    );
    expect(link.hasAttribute('type')).toBe(false);
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('forwards the ref to the button element', () => {
    const ref = createRef<HTMLButtonElement>();
    render(<Button ref={ref}>Go</Button>);
    expect(ref.current).toBe(screen.getByRole('button'));
  });
});
