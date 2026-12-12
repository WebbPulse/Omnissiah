/**
 * Browser entry point: validates the configuration, installs stale-chunk
 * recovery and mounts the shell into the root element.
 */

import { installChunkRecovery } from './vendor/webbpulse-app-shell/src';
import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';

import { App } from './App';
import { loadOmnissiahConfig } from './config';
import { themeStore } from './theme';
import './vendor/webbpulse-ui/src/styles.css';
import './styles.css';

const container = document.getElementById('root');
if (container === null) {
  throw new Error('The #root element is missing from index.html.');
}

installChunkRecovery();
themeStore.apply();
const config = loadOmnissiahConfig(import.meta.env);

createRoot(container).render(
  <StrictMode>
    <App config={config} pathname={window.location.pathname} />
  </StrictMode>,
);
