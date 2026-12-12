/**
 * One exchange in the conversation: the person's message, then the root
 * agent's reply with its delegations, outcome and cost, plus the bar that
 * tracks a turn while it runs.
 */

import { useEffect, useState, type ReactElement } from 'react';
import { FiAlertTriangle, FiSquare } from 'react-icons/fi';
import { Link } from 'react-router-dom';

import { paths } from '../../app/paths';
import { Button, cn, Spinner } from '../../vendor/webbpulse-ui/src';
import { turnElementId } from './anchors';
import { BlockList } from './Blocks';
import { formatCost, formatDuration, formatTokens, usageParts } from './format';
import type { TurnView } from './transcript';

const TICK_MS = 1000;

/** Props for {@link TurnItem}. */
export interface TurnItemProps {
  /** The turn. */
  turn: TurnView;
  /** The name the assistant speaks under. */
  assistantName: string;
  /** Whether the turn is the one a link pointed at. */
  highlighted?: boolean;
}

/**
 * Renders one turn.
 *
 * @param props - The turn, the assistant's name and whether it is highlighted.
 * @returns The turn.
 */
export function TurnItem({
  turn,
  assistantName,
  highlighted = false,
}: TurnItemProps): ReactElement {
  const busy = turn.status === 'running' || turn.status === 'sending';
  const footer = usageParts(turn.usage, turn.cost_usd, turn.elapsed_ms);
  const failureTitle = turn.problem?.title ?? 'The turn failed.';
  const failureDetail = turn.problem?.detail ?? null;

  return (
    <article
      id={turnElementId(turn.turn_id)}
      data-status={turn.status}
      data-highlighted={highlighted}
      aria-busy={busy}
      className={cn(
        'scroll-mt-4 rounded-lg py-4 transition-colors',
        highlighted && '-mx-3 bg-accent-soft/40 px-3',
      )}
    >
      {turn.user === null ? null : (
        <div className="mb-4 flex justify-end">
          <p className="m-0 max-w-[85%] rounded-lg bg-raised px-3.5 py-2 text-base whitespace-pre-wrap text-text">
            {turn.user.text}
          </p>
        </div>
      )}
      <div className="flex gap-3">
        <span
          aria-hidden="true"
          className="flex size-6 shrink-0 items-center justify-center rounded-md bg-accent text-xs font-semibold text-on-accent"
        >
          {assistantName.charAt(0)}
        </span>
        <div className="min-w-0 flex-1">
          <span className="text-sm font-medium text-text">{assistantName}</span>
          <div className="mt-1">
            <BlockList blocks={turn.blocks} />
            {busy && turn.blocks.length === 0 ? (
              <Spinner size="sm" label="Thinking" showLabel className="text-text-muted" />
            ) : null}
            {turn.status === 'failed' ? (
              <div
                role="alert"
                className="mt-2 flex items-start gap-2 rounded-md border border-danger/40 bg-danger/5 px-3 py-2"
              >
                <FiAlertTriangle aria-hidden className="mt-0.5 size-4 shrink-0 text-danger" />
                <div>
                  <p className="m-0 text-sm font-medium text-text">{failureTitle}</p>
                  {failureDetail === null ? null : (
                    <p className="m-0 mt-0.5 text-sm text-text-muted">{failureDetail}</p>
                  )}
                </div>
              </div>
            ) : null}
            {turn.status === 'stopped' ? (
              <p className="m-0 mt-2 text-xs text-text-faint">Stopped</p>
            ) : null}
            {footer.length === 0 || busy ? null : (
              <div className="mt-2 flex items-center gap-3 text-2xs text-text-faint">
                <p aria-label="Turn usage" className="m-0 font-mono">
                  {footer.join(' · ')}
                </p>
                <Link
                  to={paths.activity({ turn: turn.turn_id })}
                  className="text-text-faint no-underline hover:text-text"
                >
                  Activity
                </Link>
              </div>
            )}
          </div>
        </div>
      </div>
    </article>
  );
}

/** Props for {@link TurnBar}. */
export interface TurnBarProps {
  /** The running turn. */
  turn: TurnView;
  /** Asks the turn to stop. */
  onStop: () => void;
}

/**
 * The bar that sits above the composer while a turn runs: how long it has
 * taken, its tokens and cost so far, and a way to stop it.
 *
 * @param props - The turn and the stop callback.
 * @returns The bar.
 */
export function TurnBar({ turn, onStop }: TurnBarProps): ReactElement {
  const [now, setNow] = useState(() => Date.now());

  useEffect(() => {
    const timer = setInterval(() => {
      setNow(Date.now());
    }, TICK_MS);
    return () => {
      clearInterval(timer);
    };
  }, []);

  const elapsed = turn.started_at === null ? null : Math.max(0, now - turn.started_at);
  const tokens = (turn.usage?.input_tokens ?? 0) + (turn.usage?.output_tokens ?? 0);
  const parts = [
    elapsed === null ? null : formatDuration(elapsed),
    tokens === 0 ? null : `${formatTokens(tokens)} tokens`,
    turn.cost_usd === null ? null : formatCost(turn.cost_usd),
  ].filter((part): part is string => part !== null);

  return (
    <div
      aria-label="Running turn"
      role="group"
      className="flex items-center gap-3 rounded-md border border-line bg-surface px-3 py-1.5 text-xs shadow-sm"
    >
      <Spinner size="xs" decorative />
      <span className="font-medium text-text">
        {turn.stop_requested ? 'Stopping…' : 'Working'}
      </span>
      {parts.length === 0 ? null : (
        <span className="font-mono text-text-muted">{parts.join(' · ')}</span>
      )}
      <Button
        variant="secondary"
        size="sm"
        className="ml-auto"
        onClick={onStop}
        disabled={turn.stop_requested}
        aria-keyshortcuts="Escape"
      >
        <FiSquare aria-hidden className="size-3" />
        Stop
      </Button>
    </div>
  );
}
