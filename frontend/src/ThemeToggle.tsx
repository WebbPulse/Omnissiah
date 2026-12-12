/**
 * The header control that switches between the dark and light themes.
 */

import type { ReactElement } from 'react';

import { Icon } from './features/chat/icons';
import { themeStore } from './theme';
import { useTheme } from './vendor/webbpulse-app-shell/src/theme';

/**
 * Renders the theme toggle.
 *
 * @returns The toggle button.
 */
export function ThemeToggle(): ReactElement {
  const { resolved, toggle } = useTheme(themeStore);
  const next = resolved === 'dark' ? 'light' : 'dark';
  return (
    <button
      type="button"
      className="shell-theme"
      aria-label={`Switch to ${next} theme`}
      title={`Switch to ${next} theme`}
      onClick={toggle}
    >
      <Icon name={resolved === 'dark' ? 'sun' : 'moon'} size={16} />
    </button>
  );
}
