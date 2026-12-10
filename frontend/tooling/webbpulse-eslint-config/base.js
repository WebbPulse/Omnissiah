import js from '@eslint/js';
import globals from 'globals';
import tseslint from 'typescript-eslint';
import prettier from 'eslint-config-prettier';
import jsdoc from 'eslint-plugin-jsdoc';
import prettierPlugin from 'eslint-plugin-prettier';
import eslintComments from '@eslint-community/eslint-plugin-eslint-comments';

/**
 * Globs for test files, where the docstring rules are relaxed.
 *
 * @type {string[]}
 */
export const TEST_FILES = [
  '**/*.test.ts',
  '**/*.test.tsx',
  '**/*.spec.ts',
  '**/*.spec.tsx',
  '**/test/**/*.ts',
  '**/test/**/*.tsx',
  '**/tests/**/*.ts',
  '**/tests/**/*.tsx',
  '**/__tests__/**/*.ts',
  '**/__tests__/**/*.tsx',
];

/**
 * TSDoc tags that the JSDoc tag check would otherwise reject.
 *
 * @type {string[]}
 */
const TSDOC_TAGS = [
  'remarks',
  'privateRemarks',
  'typeParam',
  'defaultValue',
  'packageDocumentation',
  'sealed',
  'virtual',
  'alpha',
  'beta',
  'eventProperty',
  'decorator',
  'label',
];

/**
 * Exported arrow functions and function expressions, which need TSDoc the same
 * way function declarations do.
 *
 * @type {string[]}
 */
const EXPORTED_FUNCTION_VALUES = [
  'ExportNamedDeclaration > VariableDeclaration > VariableDeclarator > ArrowFunctionExpression',
  'ExportNamedDeclaration > VariableDeclaration > VariableDeclarator > FunctionExpression',
  'ExportDefaultDeclaration > ArrowFunctionExpression',
  'ExportDefaultDeclaration > FunctionExpression',
];

/**
 * The docstring rules: TSDoc on every function, class and method, with params,
 * returns and throws documented.
 *
 * @type {import('eslint').Linter.RulesRecord}
 */
const JSDOC_RULES = {
  'jsdoc/require-jsdoc': [
    'error',
    {
      require: {
        FunctionDeclaration: true,
        MethodDefinition: true,
        ClassDeclaration: true,
        ArrowFunctionExpression: false,
        FunctionExpression: false,
      },
      contexts: EXPORTED_FUNCTION_VALUES,
      checkConstructors: false,
    },
  ],
  'jsdoc/require-param': ['error', { checkDestructuredRoots: false }],
  'jsdoc/require-returns': 'error',
  'jsdoc/require-throws': 'error',
  'jsdoc/check-tag-names': ['error', { typed: true, definedTags: TSDOC_TAGS }],
};

/**
 * Rules relaxed for test files: the docstring rules are off, and type
 * assertions are allowed so test doubles can stand in for the real types.
 *
 * @type {import('eslint').Linter.RulesRecord}
 */
const TEST_FILE_RULES = {
  ...Object.fromEntries(Object.keys(JSDOC_RULES).map((rule) => [rule, 'off'])),
  '@typescript-eslint/consistent-type-assertions': [
    'error',
    { assertionStyle: 'as', objectLiteralTypeAssertions: 'allow' },
  ],
};

/**
 * Flat ESLint config for any TypeScript project, with the typed rules on.
 *
 * @param {object} [options]
 * @param {string[]} [options.project] tsconfig paths for the typed rules.
 * @param {string} [options.tsconfigRootDir] directory those paths resolve from.
 * @param {string[]} [options.files] override the files this block applies to.
 * @param {boolean} [options.prettier] report Prettier formatting differences
 *   as the `prettier/prettier` lint error.
 * @param {boolean} [options.webExtension] add the WebExtension globals, such
 *   as `chrome`, for a browser extension.
 * @returns {import('typescript-eslint').ConfigArray}
 */
export function baseConfig(options = {}) {
  const {
    project = ['./tsconfig.json'],
    tsconfigRootDir = process.cwd(),
    files = ['**/*.ts', '**/*.tsx'],
    prettier: prettierRule = false,
    webExtension = false,
  } = options;

  return tseslint.config(
    {
      ignores: ['dist/', 'node_modules/', 'coverage/', '**/*.d.ts'],
    },
    {
      linterOptions: {
        reportUnusedDisableDirectives: 'error',
      },
    },
    {
      files,
      extends: [
        js.configs.recommended,
        ...tseslint.configs.recommendedTypeChecked,
      ],
      plugins: {
        jsdoc,
        '@eslint-community/eslint-comments': eslintComments,
      },
      settings: {
        jsdoc: { mode: 'typescript' },
      },
      languageOptions: {
        globals: {
          ...globals.browser,
          ...globals.es2021,
          ...(webExtension ? globals.webextensions : {}),
        },
        parserOptions: {
          project,
          tsconfigRootDir,
        },
      },
      rules: {
        '@typescript-eslint/no-explicit-any': 'error',
        '@typescript-eslint/no-unsafe-assignment': 'error',
        '@typescript-eslint/no-unsafe-call': 'error',
        '@typescript-eslint/no-unsafe-return': 'error',
        '@typescript-eslint/no-unsafe-member-access': 'error',
        '@typescript-eslint/no-unsafe-argument': 'error',
        '@typescript-eslint/no-unused-vars': [
          'error',
          {
            argsIgnorePattern: '^_',
            varsIgnorePattern: '^_',
            caughtErrorsIgnorePattern: '^_',
          },
        ],
        '@typescript-eslint/no-floating-promises': 'error',
        '@typescript-eslint/consistent-type-imports': [
          'error',
          { prefer: 'type-imports', fixStyle: 'inline-type-imports' },
        ],
        '@typescript-eslint/consistent-type-assertions': [
          'error',
          { assertionStyle: 'never' },
        ],
        '@typescript-eslint/no-non-null-assertion': 'off',
        '@typescript-eslint/ban-ts-comment': [
          'error',
          {
            'ts-expect-error': 'allow-with-description',
            'ts-ignore': true,
            'ts-nocheck': true,
            'ts-check': false,
            minimumDescriptionLength: 10,
          },
        ],
        '@eslint-community/eslint-comments/no-unlimited-disable': 'error',
        '@eslint-community/eslint-comments/no-use': [
          'error',
          { allow: ['eslint-disable-next-line', 'eslint-disable-line'] },
        ],
        ...JSDOC_RULES,
      },
    },
    {
      files: TEST_FILES,
      rules: TEST_FILE_RULES,
    },
    {
      files: ['*.config.ts', '*.config.js', '*.config.mjs'],
      extends: [tseslint.configs.disableTypeChecked],
      languageOptions: {
        globals: { ...globals.node },
      },
    },
    prettier,
    ...(prettierRule
      ? [
          {
            files,
            plugins: { prettier: prettierPlugin },
            rules: { 'prettier/prettier': 'error' },
          },
        ]
      : [])
  );
}

export default baseConfig;
