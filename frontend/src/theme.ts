/**
 * The application's theme store: dark by default, toggled between dark and light.
 */

import { createThemeStore } from './vendor/webbpulse-app-shell/src/theme';

/** The shared theme store every theme control reads and sets. */
export const themeStore = createThemeStore({
  storageKey: 'omnissiah-theme',
  defaultPreference: 'dark',
  modes: ['dark', 'light'],
});
