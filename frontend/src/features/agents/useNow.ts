/**
 * A clock that ticks every second while something on screen counts down.
 */

import { useEffect, useState } from 'react';

/**
 * Reads the current time, re-rendering every second while active.
 *
 * @param active - Whether to tick, such as while any lease is held.
 * @returns The current time in epoch milliseconds.
 */
export function useNow(active: boolean): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!active) {
      return undefined;
    }
    const timer = window.setInterval(() => {
      setNow(Date.now());
    }, 1_000);
    return () => {
      window.clearInterval(timer);
    };
  }, [active]);
  return now;
}
