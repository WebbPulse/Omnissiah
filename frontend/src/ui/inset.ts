/**
 * The inset context: the horizontal padding of the surface a layout piece
 * sits on, so headers, rows, tables and loading states line up with it.
 */

import { createContext, useContext } from 'react';

/**
 * The horizontal padding of the surface a piece sits on: `page` for a
 * full-bleed page with 24px gutters, `panel` inside a panel with 16px
 * gutters, and `none` inside a padded page that already insets its content.
 */
export type Inset = 'page' | 'panel' | 'none';

/** Carries the surrounding surface's inset; `page` when nothing sets one. */
export const InsetContext = createContext<Inset>('page');

/**
 * Reads the inset of the surrounding surface.
 *
 * @returns The inset; `page` outside any padded page or panel.
 */
export function useInset(): Inset {
  return useContext(InsetContext);
}
