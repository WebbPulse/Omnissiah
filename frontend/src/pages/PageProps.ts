/**
 * The props the shell passes every section page.
 */

import type { UiMode } from '../config';

/** Props every section page receives from the shell. */
export interface PageProps {
  /** The mode the UI was built for. */
  mode: UiMode;
}
