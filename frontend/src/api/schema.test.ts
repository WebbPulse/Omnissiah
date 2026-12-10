// @vitest-environment node
import openapiTS, { astToString, COMMENT_HEADER } from 'openapi-typescript';
import { describe, expect, it } from 'vitest';

import document from './openapi.json';
import committed from './schema.ts?raw';

describe('generated API types', () => {
  it('match the committed OpenAPI document', async () => {
    const generated = COMMENT_HEADER + astToString(await openapiTS(JSON.stringify(document)));

    expect(committed, 'schema.ts is stale: run `pnpm run generate:api`').toBe(generated);
  });
});
