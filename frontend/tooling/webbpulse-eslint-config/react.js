import reactHooks from 'eslint-plugin-react-hooks';
import reactRefresh from 'eslint-plugin-react-refresh';

import { baseConfig } from './base.js';

/**
 * The React plugins this package depends on and registers by default.
 *
 * @type {Record<string, import('eslint').ESLint.Plugin>}
 */
const BUNDLED_PLUGINS = {
  'react-hooks': reactHooks,
  'react-refresh': reactRefresh,
};

/**
 * The base config plus the react-hooks and react-refresh rules.
 *
 * @param {object} [options]
 * @param {string[]} [options.project] tsconfig paths for the typed rules.
 * @param {string} [options.tsconfigRootDir] directory those paths resolve from.
 * @param {string[]} [options.files] override the files the rules apply to.
 * @param {boolean} [options.prettier] report Prettier formatting differences
 *   as the `prettier/prettier` lint error.
 * @param {boolean} [options.webExtension] add the WebExtension globals, such
 *   as `chrome`, for a browser extension.
 * @param {Record<string, unknown>} [options.plugins] plugins to register in
 *   place of the bundled ones under the same name. Kept for consumers that
 *   still pass their own React plugins; it is no longer needed.
 * @param {Record<string, unknown>} [options.rules] extra rules to apply.
 * @returns {import('typescript-eslint').ConfigArray}
 */
export function reactConfig(options = {}) {
  const { plugins = {}, rules = {}, ...baseOptions } = options;
  const { files = ['**/*.ts', '**/*.tsx'] } = baseOptions;

  return [
    ...baseConfig(baseOptions),
    {
      files,
      plugins: { ...BUNDLED_PLUGINS, ...plugins },
      rules: {
        'react-hooks/rules-of-hooks': 'error',
        'react-hooks/exhaustive-deps': 'warn',
        'react-refresh/only-export-components': [
          'warn',
          { allowConstantExport: true },
        ],
        ...rules,
      },
    },
  ];
}

export default reactConfig;
