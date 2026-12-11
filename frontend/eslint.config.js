/**
 * ESLint configuration for the Omnissiah UI: the vendored WebbPulse React preset.
 */

import js from '@eslint/js';
import { reactConfig } from './tooling/webbpulse-eslint-config/react.js';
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
    files: ['**/*.{ts,tsx}'],
    rules: {
      'no-restricted-imports': [
        'error',
        {
          patterns: [
            {
              group: ['@webbpulse/*', '@webbpulse/*/*'],
              message:
                'The local UI is self-installable: import the vendored copy in src/vendor or tooling instead.',
            },
          ],
        },
      ],
    },
  },
  {
    files: ['src/vendor/*/src/*.tsx'],
    rules: {
      'react-refresh/only-export-components': 'off',
    },
  },
  {
    files: ['**/*.js'],
    ...js.configs.recommended,
    languageOptions: {
      ecmaVersion: 2023,
      globals: globals.node,
    },
  },
];
