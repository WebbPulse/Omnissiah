/**
 * The application shell: the header, the primary navigation for the build's
 * mode, and the current page inside an error boundary.
 */

import { ErrorBoundary, lazyWithRecovery } from '@webbpulse/app-shell';
import { Suspense, type ReactElement } from 'react';

import type { OmnissiahConfig } from './config';
import { ErrorFallback } from './ErrorFallback';
import { navigationFor } from './navigation';

const HomePage = lazyWithRecovery(() => import('./pages/HomePage'));

/** Props for {@link App}. */
export interface AppProps {
  /** The validated runtime configuration. */
  config: OmnissiahConfig;
}

/**
 * Renders the application shell.
 *
 * @param props - The shell's props.
 * @returns The shell.
 */
export function App({ config }: AppProps): ReactElement {
  return (
    <div className="shell">
      <header className="shell-header">
        <span className="shell-brand">
          <img src="/favicon.svg" alt="" width={24} height={24} />
          {config.appName}
        </span>
        <nav aria-label="Primary">
          <ul className="shell-nav">
            {navigationFor(config.mode).map((item) => (
              <li key={item.id}>
                {item.available ? (
                  <a href={item.path} aria-current={item.id === 'home' ? 'page' : undefined}>
                    {item.label}
                  </a>
                ) : (
                  <span aria-disabled="true" title="Coming soon">
                    {item.label}
                  </span>
                )}
              </li>
            ))}
          </ul>
        </nav>
      </header>
      <main className="shell-main">
        <ErrorBoundary fallback={(props) => <ErrorFallback {...props} />}>
          <Suspense fallback={<p role="status">Loading…</p>}>
            <HomePage mode={config.mode} />
          </Suspense>
        </ErrorBoundary>
      </main>
    </div>
  );
}
