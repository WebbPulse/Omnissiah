/**
 * Vite and Vitest configuration for the Omnissiah UI. The build writes into the
 * Python package, so the wheel ships the bundle and an install needs no Node.
 */

import { fileURLToPath } from 'node:url';

import tailwindcss from '@tailwindcss/vite';
import react from '@vitejs/plugin-react';
import { defineConfig } from 'vitest/config';

const bundleDirectory = fileURLToPath(new URL('../src/omnissiah/local/ui_static', import.meta.url));

const NODE_TESTS = ['src/dependencies.test.ts', 'src/vendor/**/*.test.ts'];

export default defineConfig({
  plugins: [react(), tailwindcss()],
  build: {
    outDir: bundleDirectory,
    emptyOutDir: true,
  },
  test: {
    globals: true,
    projects: [
      {
        extends: true,
        test: {
          name: 'dom',
          environment: 'jsdom',
          include: ['src/**/*.test.{ts,tsx}'],
          exclude: NODE_TESTS,
        },
      },
      {
        extends: true,
        test: {
          name: 'node',
          environment: 'node',
          include: NODE_TESTS,
        },
      },
    ],
    coverage: {
      provider: 'v8',
      include: ['src/**/*.{ts,tsx}'],
    },
  },
});
