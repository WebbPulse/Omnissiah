/**
 * The chat screen's line icons, drawn inline so they follow the text color.
 */

import type { ReactElement } from 'react';

const PATHS = {
  plus: 'M12 5v14M5 12h14',
  pencil: 'M4 20h4L18.5 9.5a2.1 2.1 0 0 0-4-4L4 16v4zM13.5 6.5l4 4',
  send: 'M5 12h14M13 6l6 6-6 6',
  stop: 'M7 7h10v10H7z',
  copy: 'M9 9h10v10H9zM5 15V5h10',
  check: 'M5 12.5l4.5 4.5L19 7.5',
  chevron: 'M9 6l6 6-6 6',
  shield: 'M12 3l7 3v5c0 4.5-3 8.3-7 10-4-1.7-7-5.5-7-10V6l7-3zM9.5 9.5l5 5M14.5 9.5l-5 5',
  alert: 'M12 4l9 16H3L12 4zM12 10v4M12 17v.5',
  tool: 'M4 6l5 6-5 6M12 18h8',
  tree: 'M6 4v16M6 8h6M6 14h6M12 6h6v4h-6zM12 12h6v4h-6z',
  sun: 'M12 3v2M12 19v2M3 12h2M19 12h2M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8z',
  moon: 'M20 14.5A8 8 0 0 1 9.5 4 8 8 0 1 0 20 14.5z',
  arrowDown: 'M12 5v14M6 13l6 6 6-6',
} as const;

/** The icons available. */
export type IconName = keyof typeof PATHS;

/** Props for {@link Icon}. */
export interface IconProps {
  /** Which icon to draw. */
  name: IconName;
  /** The size in pixels. Defaults to 16. */
  size?: number;
  /** Extra class names. */
  className?: string;
}

/**
 * Draws a decorative line icon, hidden from assistive technology.
 *
 * @param props - The icon's name, size and classes.
 * @returns The SVG.
 */
export function Icon({ name, size = 16, className }: IconProps): ReactElement {
  return (
    <svg
      aria-hidden="true"
      focusable="false"
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={1.75}
      strokeLinecap="round"
      strokeLinejoin="round"
      className={className}
    >
      <path d={PATHS[name]} />
    </svg>
  );
}
