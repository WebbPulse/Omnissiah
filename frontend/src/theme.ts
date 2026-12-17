/**
 * The application's theme store: dark by default, with light and the system
 * setting as the other choices.
 */

import { createThemeStore } from './vendor/webbpulse-app-shell/src/theme';

/** The shared theme store every theme control reads and sets. */
export const themeStore = createThemeStore({
  storageKey: 'omnissiah-theme',
  defaultPreference: 'dark',
  modes: ['dark', 'light', 'system'],
});
