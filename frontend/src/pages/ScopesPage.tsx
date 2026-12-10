/**
 * The scopes page: every manifest scope with its opt-in, autonomy and pause
 * state, editable through the same local config service the CLI uses.
 */

import { useMemo, type ReactElement } from 'react';

import { loadOmnissiahConfig } from '../config';
import { Spinner } from '../vendor/webbpulse-ui/src';
import type { PageProps } from './PageProps';
import { createScopesApi, type ScopesApi } from './scopes/api';
import { ScopesTable } from './scopes/ScopesTable';
import { useScopes } from './scopes/useScopes';
import './scopes/scopes.css';

/** Props for {@link ScopesPage}. */
export interface ScopesPageProps extends PageProps {
  /** The client to call. Defaults to one over the configured API root. */
  api?: ScopesApi;
}

/**
 * Renders the scopes page.
 *
 * @param props - The page's props.
 * @returns The page.
 */
export default function ScopesPage({ api }: ScopesPageProps): ReactElement {
  const client = useMemo(
    () => api ?? createScopesApi({ baseUrl: loadOmnissiahConfig(import.meta.env).apiBaseUrl }),
    [api],
  );
  const state = useScopes(client);
  return (
    <section aria-labelledby="scopes-heading">
      <h2 id="scopes-heading">Scopes</h2>
      <p>
        Opt scopes in or out, override their autonomy and pause their SMEs. Changes write the same
        config <code>omnissiah scopes</code> reads. Each scope&apos;s standing directive lives in
        its tracker project or initiative; edit it there.
      </p>
      {state.loadError === null ? null : (
        <p role="alert" className="scopes-error">
          Could not load the scopes: {state.loadError}
        </p>
      )}
      {state.listing === null ? (
        state.loadError === null ? (
          <Spinner label="Loading scopes…" showLabel />
        ) : null
      ) : (
        <ScopesTable
          scopes={state.listing.scopes}
          adhoc={state.listing.adhoc}
          rowErrors={state.rowErrors}
          pending={state.pending}
          onEnabledChange={(scopeId, enabled) => {
            void state.setEnabled(scopeId, enabled);
          }}
          onAutonomyChange={(scopeId, autonomy) => {
            void state.setAutonomy(scopeId, autonomy);
          }}
          onPausedChange={(scopeId, paused) => {
            void state.setPaused(scopeId, paused);
          }}
          loadDirective={client.getDirective}
        />
      )}
    </section>
  );
}
