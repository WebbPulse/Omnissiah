import {
  act,
  cleanup,
  render,
  renderHook,
  screen,
  waitFor,
} from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { CopyButton, useCopy } from './index';

/**
 * Replaces the page clipboard with one whose `writeText` is the given mock.
 *
 * @param writeText - The mock clipboard write.
 */
function stubClipboard(writeText: (text: string) => Promise<void>): void {
  Object.defineProperty(navigator, 'clipboard', {
    configurable: true,
    value: { writeText },
  });
}

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  Object.defineProperty(navigator, 'clipboard', {
    configurable: true,
    value: undefined,
  });
});

describe('useCopy', () => {
  it('copies the text and confirms, then returns to idle', async () => {
    vi.useFakeTimers();
    const writeText = vi.fn(() => Promise.resolve());
    stubClipboard(writeText);
    const { result } = renderHook(() => useCopy({ resetAfter: 1000 }));
    let took = false;
    await act(async () => {
      took = await result.current.copy('secret');
    });
    expect(took).toBe(true);
    expect(writeText).toHaveBeenCalledWith('secret');
    expect(result.current.status).toBe('copied');
    expect(result.current.copied).toBe(true);
    act(() => {
      vi.advanceTimersByTime(1000);
    });
    expect(result.current.status).toBe('idle');
  });

  it('reports a refused clipboard to onError', async () => {
    const refusal = new Error('denied');
    stubClipboard(() => Promise.reject(refusal));
    const onError = vi.fn();
    const { result } = renderHook(() => useCopy({ onError }));
    let took = true;
    await act(async () => {
      took = await result.current.copy('secret');
    });
    expect(took).toBe(false);
    expect(result.current.status).toBe('failed');
    expect(result.current.copied).toBe(false);
    expect(onError).toHaveBeenCalledWith(refusal);
  });

  it('fails when the page has no clipboard', async () => {
    const onError = vi.fn();
    const { result } = renderHook(() => useCopy({ onError }));
    await act(async () => {
      await result.current.copy('secret');
    });
    expect(result.current.status).toBe('failed');
    expect(onError).toHaveBeenCalledOnce();
  });
});

describe('CopyButton', () => {
  it('copies its value and reads Copied', async () => {
    const user = userEvent.setup();
    const writeText = vi.fn(() => Promise.resolve());
    stubClipboard(writeText);
    const onCopied = vi.fn();
    render(<CopyButton value="abc123" subject="API key" onCopied={onCopied} />);
    const button = screen.getByRole('button', { name: 'Copy API key' });
    await user.click(button);
    await waitFor(() => {
      expect(button.textContent).toBe('Copied');
    });
    expect(writeText).toHaveBeenCalledWith('abc123');
    expect(button.getAttribute('aria-label')).toBe('Copied API key');
    expect(button.getAttribute('aria-live')).toBe('polite');
    expect(onCopied).toHaveBeenCalledWith(true);
  });

  it('says the copy failed when the clipboard refuses', async () => {
    const user = userEvent.setup();
    stubClipboard(() => Promise.reject(new Error('denied')));
    const onCopied = vi.fn();
    const onCopyError = vi.fn();
    render(
      <CopyButton
        value="abc123"
        failedLabel="Could not copy"
        onCopied={onCopied}
        onCopyError={onCopyError}
      />
    );
    const button = screen.getByRole('button', { name: 'Copy' });
    await user.click(button);
    await waitFor(() => {
      expect(button.textContent).toBe('Could not copy');
    });
    expect(button.getAttribute('data-copy-status')).toBe('failed');
    expect(onCopied).toHaveBeenCalledWith(false);
    expect(onCopyError).toHaveBeenCalledOnce();
  });
});
