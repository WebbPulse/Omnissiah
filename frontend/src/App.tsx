/**
 * The application shell: the header, the primary navigation for the build's
 * mode, and the current section's page inside an error boundary.
 */

import { ErrorBoundary } from './vendor/webbpulse-app-shell/src';
import { Suspense, type ReactElement } from 'react';

import type { OmnissiahConfig } from './config';
import { ErrorFallback } from './ErrorFallback';
import { navigationFor, sectionAt } from './navigation';
import { SECTION_PAGES } from './pages';
import { ThemeToggle } from './ThemeToggle';

/** Props for {@link App}. */
export interface AppProps {
  /** The validated runtime configuration. */
  config: OmnissiahConfig;
  /** The path of the current location, which picks the section shown. */
  pathname: string;
}

/**
 * Renders the application shell.
 *
 * @param props - The shell's props.
 * @returns The shell.
 */
export function App({ config, pathname }: AppProps): ReactElement {
  const items = navigationFor(config.mode);
  const current = sectionAt(items, pathname);
  const Page = SECTION_PAGES[current.id];
  return (
    <div className={current.fill === true ? 'shell shell--fill' : 'shell'}>
      <header className="shell-header">
        <span className="shell-brand">
          <img src="/favicon.svg" alt="" width={24} height={24} />
          {config.appName}
        </span>
        <nav aria-label="Primary">
          <ul className="shell-nav">
            {items.map((item) => (
              <li key={item.id}>
                <a href={item.path} aria-current={item.id === current.id ? 'page' : undefined}>
                  {item.label}
                </a>
              </li>
            ))}
          </ul>
        </nav>
        <ThemeToggle />
      </header>
      <main className="shell-main">
        <ErrorBoundary fallback={(props) => <ErrorFallback {...props} />}>
          <Suspense fallback={<p role="status">Loading…</p>}>
            <Page mode={config.mode} />
          </Suspense>
        </ErrorBoundary>
      </main>
    </div>
  );
}
