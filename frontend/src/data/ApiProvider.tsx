/**
 * Supplies the API clients and the configuration to everything below it.
 */

import type { ReactElement, ReactNode } from 'react';

import type { OmnissiahConfig } from '../config';
import { ApisContext, AppConfigContext, type Apis } from './apis';

/** Props for {@link ApiProvider}. */
export interface ApiProviderProps {
  /** The API clients. Tests pass fakes here. */
  apis: Apis;
  /** The validated configuration. */
  config: OmnissiahConfig;
  /** The app. */
  children: ReactNode;
}

/**
 * Provides the API clients and configuration.
 *
 * @param props - The clients, the configuration and the app.
 * @returns The provider.
 */
export function ApiProvider({ apis, config, children }: ApiProviderProps): ReactElement {
  return (
    <AppConfigContext value={config}>
      <ApisContext value={apis}>{children}</ApisContext>
    </AppConfigContext>
  );
}
