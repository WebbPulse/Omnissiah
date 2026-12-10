/**
 * ESLint configuration for the Omnissiah UI: the shared WebbPulse React preset.
 */

import js from '@eslint/js';
import { reactConfig } from '@webbpulse/eslint-config/react';
import globals from 'globals';

export default [
  { ignores: ['src/api/schema.ts', 'playwright-report', 'test-results'] },
  ...reactConfig({
    project: ['./tsconfig.app.json', './tsconfig.node.json', './tsconfig.e2e.json'],
    tsconfigRootDir: import.meta.dirname,
    rules: {
      'react-refresh/only-export-components': ['error', { allowConstantExport: true }],
      'react-hooks/exhaustive-deps': 'error',
    },
  }),
  {
    files: ['**/*.js'],
    ...js.configs.recommended,
    languageOptions: {
      ecmaVersion: 2023,
      globals: globals.node,
    },
  },
];
