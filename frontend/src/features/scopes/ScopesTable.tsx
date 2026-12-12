/**
 * The scopes table: one row per manifest scope with its opt-in, autonomy and
 * pause controls, and a read-only row for the ad-hoc SME.
 */

import { useState, type ChangeEvent, type ReactElement } from 'react';

import { AUTONOMY_LEVELS, type AutonomyLevel } from '../../api/contract';
import { Button } from '../../vendor/webbpulse-ui/src';
import type { AdhocSummary, ScopeDirective, ScopeRow } from '../../api/scopes';
import { AUTONOMY_DESCRIPTIONS, CONFIRMED_LEVEL } from './autonomy';
import { StandingDirectiveCell } from './StandingDirectiveCell';

/** The select value that stands for "no override, use the manifest's level". */
const MANIFEST_CHOICE = 'manifest';

/** Props for {@link ScopesTable}. */
export interface ScopesTableProps {
  /** Every manifest scope, in manifest order. */
  scopes: readonly ScopeRow[];
  /** The ad-hoc SME. */
  adhoc: AdhocSummary;
  /** The last refused write per scope. */
  rowErrors: ReadonlyMap<string, string>;
  /** The scopes with a write in flight. */
  pending: ReadonlySet<string>;
  /** Called to opt a scope in or out. */
  onEnabledChange: (scopeId: string, enabled: boolean) => void;
  /** Called to set an autonomy override, or with null to clear it. */
  onAutonomyChange: (scopeId: string, autonomy: AutonomyLevel | null) => void;
  /** Called to pause or resume a scope's SME. */
  onPausedChange: (scopeId: string, paused: boolean) => void;
  /** Reads a scope's standing directive. */
  loadDirective: (scopeId: string) => Promise<ScopeDirective>;
}

/**
 * Narrows a select value to an autonomy level.
 *
 * @param value - The select's value.
 * @returns The level, or undefined for the manifest choice.
 */
function levelOf(value: string): AutonomyLevel | undefined {
  return AUTONOMY_LEVELS.find((level) => level === value);
}

/**
 * Explains why a scope cannot be paused or resumed, if it cannot.
 *
 * @param scope - The scope.
 * @returns The reason, or null when the control is usable.
 */
function pauseBlocker(scope: ScopeRow): string | null {
  if (scope.agent_id === null) {
    return 'No SME yet; omnissiah up creates it.';
  }
  if (scope.sme_status === 'retired') {
    return 'Its SME is retired.';
  }
  return null;
}

/** Props for {@link AutonomyControl}. */
interface AutonomyControlProps {
  /** The scope. */
  scope: ScopeRow;
  /** Whether a write is in flight for the scope. */
  busy: boolean;
  /** Called with the chosen level, or null to clear the override. */
  onChange: (autonomy: AutonomyLevel | null) => void;
}

/**
 * Renders the autonomy select with the effective level's description, and
 * asks for confirmation before setting the level that lets the SME merge.
 *
 * @param props - The control's props.
 * @returns The control.
 */
function AutonomyControl({ scope, busy, onChange }: AutonomyControlProps): ReactElement {
  const [confirming, setConfirming] = useState(false);
  const value = scope.source === 'override' ? scope.autonomy : MANIFEST_CHOICE;

  /**
   * Applies a new select value, holding the confirmed level for confirmation.
   *
   * @param event - The select's change event.
   */
  function choose(event: ChangeEvent<HTMLSelectElement>): void {
    const level = levelOf(event.target.value) ?? null;
    if (level === CONFIRMED_LEVEL && scope.autonomy !== CONFIRMED_LEVEL) {
      setConfirming(true);
      return;
    }
    onChange(level);
  }

  return (
    <div className="scopes-autonomy">
      <select
        aria-label={`Autonomy for ${scope.scope_id}`}
        value={value}
        disabled={busy || confirming}
        onChange={choose}
      >
        <option value={MANIFEST_CHOICE}>Manifest ({scope.manifest_autonomy})</option>
        {AUTONOMY_LEVELS.map((level) => (
          <option key={level} value={level}>
            {level}
          </option>
        ))}
      </select>
      <span className="scopes-source">
        {scope.source === 'override' ? 'runtime override' : 'from manifest'}
      </span>
      <p className="scopes-muted">{AUTONOMY_DESCRIPTIONS[scope.autonomy]}</p>
      {confirming ? (
        <div role="alertdialog" aria-label={`Confirm act for ${scope.scope_id}`}>
          <p>Act lets this scope&apos;s SME merge its own pull requests. Set it?</p>
          <Button
            variant="destructive"
            size="sm"
            onClick={() => {
              setConfirming(false);
              onChange(CONFIRMED_LEVEL);
            }}
          >
            Allow merging
          </Button>{' '}
          <Button
            variant="outline"
            size="sm"
            onClick={() => {
              setConfirming(false);
            }}
          >
            Cancel
          </Button>
        </div>
      ) : null}
    </div>
  );
}

/**
 * Renders the scopes table.
 *
 * @param props - The table's props.
 * @returns The table.
 */
export function ScopesTable({
  scopes,
  adhoc,
  rowErrors,
  pending,
  onEnabledChange,
  onAutonomyChange,
  onPausedChange,
  loadDirective,
}: ScopesTableProps): ReactElement {
  return (
    <table className="scopes-table">
      <thead>
        <tr>
          <th scope="col">Scope</th>
          <th scope="col">Tracker</th>
          <th scope="col">Repositories</th>
          <th scope="col">Opted in</th>
          <th scope="col">Autonomy</th>
          <th scope="col">Paused</th>
          <th scope="col">Standing directive</th>
        </tr>
      </thead>
      <tbody>
        {scopes.map((scope) => {
          const busy = pending.has(scope.scope_id);
          const error = rowErrors.get(scope.scope_id);
          const blocker = pauseBlocker(scope);
          return (
            <tr key={scope.scope_id} aria-busy={busy}>
              <th scope="row">
                <code>{scope.scope_id}</code>
                {scope.description === '' ? null : (
                  <p className="scopes-muted">{scope.description}</p>
                )}
                {error === undefined ? null : (
                  <p role="alert" className="scopes-error">
                    {error}
                  </p>
                )}
              </th>
              <td>{scope.tracker}</td>
              <td>
                <ul className="scopes-repos">
                  {scope.repos.map((repo) => (
                    <li key={repo}>{repo}</li>
                  ))}
                </ul>
              </td>
              <td>
                <input
                  type="checkbox"
                  role="switch"
                  aria-label={`Opt ${scope.scope_id} in`}
                  checked={scope.enabled}
                  disabled={busy}
                  onChange={(event) => {
                    onEnabledChange(scope.scope_id, event.target.checked);
                  }}
                />
              </td>
              <td>
                <AutonomyControl
                  scope={scope}
                  busy={busy}
                  onChange={(level) => {
                    onAutonomyChange(scope.scope_id, level);
                  }}
                />
              </td>
              <td>
                <Button
                  variant="outline"
                  size="sm"
                  aria-pressed={scope.paused}
                  disabled={busy || blocker !== null}
                  title={blocker ?? undefined}
                  onClick={() => {
                    onPausedChange(scope.scope_id, !scope.paused);
                  }}
                >
                  {scope.paused ? `Resume ${scope.scope_id}` : `Pause ${scope.scope_id}`}
                </Button>
                {blocker === null ? null : <p className="scopes-muted">{blocker}</p>}
              </td>
              <StandingDirectiveCell scope={scope} loadDirective={loadDirective} />
            </tr>
          );
        })}
        <tr className="scopes-adhoc">
          <th scope="row">
            Ad-hoc SME
            <p className="scopes-muted">Answers summonses outside every enabled scope.</p>
          </th>
          <td>Outside every enabled scope</td>
          <td>—</td>
          <td>—</td>
          <td>
            {adhoc.autonomy}
            <p className="scopes-muted">{AUTONOMY_DESCRIPTIONS[adhoc.autonomy]}</p>
          </td>
          <td>Read-only</td>
          <td />
        </tr>
      </tbody>
    </table>
  );
}
