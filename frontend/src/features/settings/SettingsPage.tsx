/**
 * The settings page: appearance, row density, the keyboard shortcut
 * reference and the state of the connection to the local server.
 */

import type { ReactElement } from 'react';

import {
  DENSITIES,
  densityStore,
  themeStore,
  usePreference,
  type Density,
} from '../../app/preferences';
import { useAppConfig } from '../../data/apis';
import { useHealthQuery } from '../../data/queries';
import { ShortcutList } from '../../shell/shortcuts/ShortcutHelp';
import { PageHeader, Panel, StatusDot } from '../../ui';
import { useTheme, type ThemePreference } from '../../vendor/webbpulse-app-shell/src/theme';
import { cn } from '../../vendor/webbpulse-ui/src';

const THEME_LABELS: Readonly<Record<ThemePreference, string>> = {
  dark: 'Dark',
  light: 'Light',
  system: 'Match the system',
};

const THEMES: readonly ThemePreference[] = ['dark', 'light', 'system'];

const DENSITY_LABELS: Readonly<Record<Density, string>> = {
  comfortable: 'Comfortable',
  compact: 'Compact',
};

/** Props for {@link Choice}. */
interface ChoiceProps<T extends string> {
  /** The group's accessible name. */
  label: string;
  /** The options, in order. */
  options: readonly T[];
  /** The text of each option. */
  labels: Readonly<Record<T, string>>;
  /** The chosen option. */
  value: T;
  /** Called with the option picked. */
  onChange: (value: T) => void;
}

/**
 * Renders a row of toggle buttons, one of which is pressed.
 *
 * @param props - The options and the chosen one.
 * @returns The group.
 */
function Choice<T extends string>({
  label,
  options,
  labels,
  value,
  onChange,
}: ChoiceProps<T>): ReactElement {
  return (
    <div
      role="group"
      aria-label={label}
      className="inline-flex rounded-md border border-line p-0.5"
    >
      {options.map((option) => (
        <button
          key={option}
          type="button"
          aria-pressed={option === value}
          onClick={() => {
            onChange(option);
          }}
          className={cn(
            'rounded-sm px-3 py-1 text-sm text-text-muted hover:text-text',
            option === value && 'bg-raised text-text',
          )}
        >
          {labels[option]}
        </button>
      ))}
    </div>
  );
}

/**
 * Renders the settings page.
 *
 * @returns The page.
 */
export default function SettingsPage(): ReactElement {
  const theme = useTheme(themeStore);
  const [density, setDensity] = usePreference(densityStore);
  const health = useHealthQuery();
  const config = useAppConfig();
  const connected = health.error === null && health.data !== null;
  return (
    <div className="mx-auto flex max-w-(--measure) flex-col gap-6 p-6">
      <PageHeader title="Settings" description="How this browser shows Omnissiah." />
      <Panel title="Appearance">
        <div className="flex flex-col gap-4">
          <div className="flex items-center justify-between gap-4">
            <span className="text-sm text-text">Theme</span>
            <Choice
              label="Theme"
              options={THEMES}
              labels={THEME_LABELS}
              value={theme.preference}
              onChange={theme.setPreference}
            />
          </div>
          <div className="flex items-center justify-between gap-4">
            <span className="text-sm text-text">Density</span>
            <Choice
              label="Density"
              options={DENSITIES}
              labels={DENSITY_LABELS}
              value={density}
              onChange={setDensity}
            />
          </div>
        </div>
      </Panel>
      <Panel title="Connection">
        <dl className="grid grid-cols-[max-content_1fr] gap-x-6 gap-y-2 text-sm">
          <dt className="text-text-muted">Server</dt>
          <dd className="flex items-center gap-2">
            <StatusDot tone={connected ? 'success' : 'danger'} />
            {connected ? 'Connected' : 'Not reachable'}
          </dd>
          <dt className="text-text-muted">Mode</dt>
          <dd>{config.mode === 'local' ? 'Local install' : 'Hosted'}</dd>
          <dt className="text-text-muted">API</dt>
          <dd className="font-mono">{config.apiBaseUrl}</dd>
        </dl>
      </Panel>
      <Panel title="Keyboard shortcuts">
        <ShortcutList />
      </Panel>
    </div>
  );
}
