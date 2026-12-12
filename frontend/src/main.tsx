/**
 * Browser entry point: validates the configuration, applies the stored
 * display preferences, installs stale-chunk recovery and mounts the router
 * under the API provider.
 */

import '@fontsource-variable/inter';
import '@fontsource-variable/jetbrains-mono';
import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { RouterProvider } from 'react-router-dom';

import { applyStoredPreferences } from './app/preferences';
import { createAppRouter } from './app/router';
import { createApis, defaultAppConfig } from './data/apis';
import { ApiProvider } from './data/ApiProvider';
import { installChunkRecovery } from './vendor/webbpulse-app-shell/src';
import './styles/index.css';

const container = document.getElementById('root');
if (container === null) {
  throw new Error('The #root element is missing from index.html.');
}

installChunkRecovery();
applyStoredPreferences();
const config = defaultAppConfig();
const apis = createApis(config.apiBaseUrl);
const router = createAppRouter(config.mode);

createRoot(container).render(
  <StrictMode>
    <ApiProvider apis={apis} config={config}>
      <RouterProvider router={router} />
    </ApiProvider>
  </StrictMode>,
);
