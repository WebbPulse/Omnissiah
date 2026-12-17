/**
 * Shell-wide banners: the engaged kill switch, an unreachable server, and the
 * screen shown once the session's link stops working.
 */

import type { ReactElement } from 'react';
import { FiAlertOctagon, FiLock } from 'react-icons/fi';

import { useAgentsQuery, useHealthQuery } from '../data/queries';
import { useSessionExpired } from '../data/session';
import { RelativeTime } from '../ui';
import { OfflineBanner, useBrowserOnline } from '../vendor/webbpulse-ui/src';

/**
 * Shows a banner while the kill switch is engaged.
 *
 * @returns The banner, or nothing while the switch is released.
 */
export function KillSwitchBanner(): ReactElement | null {
  const agents = useAgentsQuery();
  const killSwitch = agents.data?.kill_switch ?? null;
  if (killSwitch === null) {
    return null;
  }
  return (
    <div
      role="alert"
      className="flex shrink-0 items-center gap-2 border-b border-danger/40 bg-danger/10 px-4 py-2 text-sm text-text"
    >
      <FiAlertOctagon aria-hidden className="size-4 shrink-0 text-danger" />
      <span className="font-medium">Kill switch engaged.</span>
      <span className="text-text-muted">
        No agent starts a turn until it is released.
        {killSwitch.reason !== '' && ` Reason: ${killSwitch.reason}.`}
      </span>
      <span className="ml-auto text-xs text-text-faint">
        <RelativeTime value={killSwitch.engaged_at} />
      </span>
    </div>
  );
}

/**
 * Shows a banner while the browser is offline or the local server does not answer.
 *
 * @returns The banner, or nothing while connected.
 */
export function ConnectionBanner(): ReactElement | null {
  const browserOnline = useBrowserOnline();
  const health = useHealthQuery();
  const reachable = health.error === null;
  return (
    <OfflineBanner
      online={browserOnline && reachable}
      title="Server not reachable."
      message="Is omnissiah ui still running?"
    />
  );
}

/**
 * Covers the app once a request is refused for an expired session.
 *
 * @returns The overlay, or nothing while the session is valid.
 */
export function SessionExpired(): ReactElement | null {
  const expired = useSessionExpired();
  if (!expired) {
    return null;
  }
  return (
    <div
      role="alertdialog"
      aria-modal="true"
      aria-labelledby="session-expired-title"
      className="fixed inset-0 z-[60] flex items-center justify-center bg-scrim p-6"
    >
      <div className="flex max-w-sm flex-col items-center gap-3 rounded-xl border border-line bg-overlay p-6 text-center shadow-overlay">
        <FiLock aria-hidden className="size-6 text-text-muted" />
        <h2 id="session-expired-title" className="text-lg font-semibold text-text">
          This session ended
        </h2>
        <p className="text-sm text-text-muted">
          Run <code className="rounded-xs bg-raised px-1">omnissiah ui</code> again to get a new
          link.
        </p>
      </div>
    </div>
  );
}
