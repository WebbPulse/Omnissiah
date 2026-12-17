/**
 * Status display: a dot, an agent status badge, an audit outcome badge, an
 * autonomy meter and the icon for each kind of agent.
 */

import type { ReactElement } from 'react';
import type { IconType } from 'react-icons';
import { FiCompass, FiFolder, FiHash, FiTarget, FiUsers } from 'react-icons/fi';

import type { AuditOutcome } from '../api/audit';
import type { SmeKind } from '../api/chat';
import { AUTONOMY_LEVELS, type AutonomyLevel, type SmeStatus } from '../api/contract';
import { Badge, cn, type BadgeVariant } from '../vendor/webbpulse-ui/src';

/** The tone a status dot takes. */
export type StatusTone = 'success' | 'warning' | 'danger' | 'info' | 'muted' | 'accent';

const TONE_CLASS: Readonly<Record<StatusTone, string>> = {
  success: 'bg-success',
  warning: 'bg-warning',
  danger: 'bg-danger',
  info: 'bg-info',
  muted: 'bg-text-faint',
  accent: 'bg-accent',
};

/** Props for {@link StatusDot}. */
export interface StatusDotProps {
  /** Its colour. */
  tone: StatusTone;
  /** Whether it pulses, for something in progress. */
  pulse?: boolean;
  /** An accessible label; without one the dot is decorative. */
  label?: string;
  /** Extra classes. */
  className?: string;
}

/**
 * Renders a small coloured dot.
 *
 * @param props - The tone, pulse, label and classes.
 * @returns The dot.
 */
export function StatusDot({ tone, pulse = false, label, className }: StatusDotProps): ReactElement {
  return (
    <span
      role={label === undefined ? undefined : 'img'}
      aria-label={label}
      aria-hidden={label === undefined ? true : undefined}
      className={cn(
        'inline-block size-2 shrink-0 rounded-full',
        TONE_CLASS[tone],
        pulse && 'animate-om-pulse',
        className,
      )}
    />
  );
}

const STATUS_BADGES: Readonly<Record<SmeStatus, { label: string; variant: BadgeVariant }>> = {
  running: { label: 'Running', variant: 'success' },
  dormant: { label: 'Dormant', variant: 'neutral' },
  paused: { label: 'Paused', variant: 'warning' },
  retired: { label: 'Retired', variant: 'outline' },
};

/** Props for {@link AgentStatusBadge}. */
export interface AgentStatusBadgeProps {
  /** The agent's status. */
  status: SmeStatus;
  /** How many of its subagents are running now; an idle agent with any reads as busy. */
  runningSubagents?: number;
}

/**
 * Names an agent's status for display, counting the subagents an idle agent is running.
 *
 * @param status - The agent's status.
 * @param runningSubagents - How many of its subagents are running now.
 * @returns The label and the badge variant.
 */
function agentStatusDisplay(
  status: SmeStatus,
  runningSubagents = 0,
): { label: string; variant: BadgeVariant } {
  if (status === 'dormant' && runningSubagents > 0) {
    const noun = runningSubagents === 1 ? 'subagent' : 'subagents';
    return { label: `Idle, ${runningSubagents} ${noun} running`, variant: 'success' };
  }
  return STATUS_BADGES[status];
}

/**
 * Renders an agent's status as a badge.
 *
 * @param props - The status and how many of its subagents are running.
 * @returns The badge.
 */
export function AgentStatusBadge({
  status,
  runningSubagents = 0,
}: AgentStatusBadgeProps): ReactElement {
  const { label, variant } = agentStatusDisplay(status, runningSubagents);
  return (
    <Badge variant={variant} className="whitespace-nowrap">
      {label}
    </Badge>
  );
}

const OUTCOME_BADGES: Readonly<Record<AuditOutcome, { label: string; variant: BadgeVariant }>> = {
  done: { label: 'Done', variant: 'success' },
  denied: { label: 'Denied', variant: 'warning' },
  failed: { label: 'Failed', variant: 'destructive' },
  shadowed: { label: 'Shadowed', variant: 'info' },
};

/** Props for {@link OutcomeBadge}. */
export interface OutcomeBadgeProps {
  /** The audited action's outcome. */
  outcome: AuditOutcome;
}

/**
 * Renders an audited action's outcome as a badge.
 *
 * @param props - The outcome.
 * @returns The badge.
 */
export function OutcomeBadge({ outcome }: OutcomeBadgeProps): ReactElement {
  const { label, variant } = OUTCOME_BADGES[outcome];
  return <Badge variant={variant}>{label}</Badge>;
}

const AUTONOMY_FILL: Readonly<Record<AutonomyLevel, string>> = {
  shadow: 'bg-autonomy-shadow',
  observe: 'bg-autonomy-observe',
  propose: 'bg-autonomy-propose',
  act: 'bg-autonomy-act',
};

/** Props for {@link AutonomyMeter}. */
export interface AutonomyMeterProps {
  /** The autonomy level. */
  level: AutonomyLevel;
  /** Whether to print the level's name beside the meter. */
  showLabel?: boolean;
}

/**
 * Renders an autonomy level as four segments filled up to the level.
 *
 * @param props - The level and whether to show its name.
 * @returns The meter.
 */
export function AutonomyMeter({ level, showLabel = true }: AutonomyMeterProps): ReactElement {
  const rank = AUTONOMY_LEVELS.indexOf(level);
  return (
    <span className="inline-flex shrink-0 items-center gap-2" title={`Autonomy: ${level}`}>
      <span
        role="meter"
        aria-label="Autonomy"
        aria-valuemin={1}
        aria-valuemax={AUTONOMY_LEVELS.length}
        aria-valuenow={rank + 1}
        aria-valuetext={level}
        className="inline-flex gap-0.5"
      >
        {AUTONOMY_LEVELS.map((step, index) => (
          <span
            key={step}
            className={cn(
              'h-2.5 w-1.5 rounded-xs',
              index <= rank ? AUTONOMY_FILL[level] : 'bg-line-strong',
            )}
          />
        ))}
      </span>
      {showLabel && (
        <span className="text-xs whitespace-nowrap text-text-muted capitalize">{level}</span>
      )}
    </span>
  );
}

const KIND_ICONS: Readonly<Record<SmeKind, IconType>> = {
  root: FiCompass,
  team: FiUsers,
  initiative: FiTarget,
  project: FiFolder,
  area: FiHash,
};

/** Props for {@link KindIcon}. */
export interface KindIconProps {
  /** The agent's kind. */
  kind: SmeKind;
  /** Extra classes. */
  className?: string;
}

/**
 * Renders the icon for a kind of agent.
 *
 * @param props - The kind and classes.
 * @returns The icon, hidden from assistive technology.
 */
export function KindIcon({ kind, className }: KindIconProps): ReactElement {
  const Icon = KIND_ICONS[kind];
  return <Icon aria-hidden className={cn('size-3.5 shrink-0 text-text-muted', className)} />;
}
