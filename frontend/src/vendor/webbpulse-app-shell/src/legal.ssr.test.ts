import { createElement } from 'react';
import { renderToString } from 'react-dom/server';
import { describe, expect, it } from 'vitest';

import { ContactLink, LegalPage, LegalSection } from './legal';

describe('LegalPage without a window', () => {
  it('prerenders the heading, date, anchored section and contact link', () => {
    expect(typeof window).toBe('undefined');
    const html = renderToString(
      createElement(LegalPage, {
        title: 'Terms of Service',
        effectiveDate: 'April 15, 2026',
        contactEmail: 'legal@example.com',
        children: createElement(LegalSection, {
          heading: '1. The Service',
          children: createElement(ContactLink),
        }),
      })
    );
    expect(html).toContain('<h1>Terms of Service</h1>');
    expect(html).toContain('<time>April 15, 2026</time>');
    expect(html).toContain('id="1-the-service"');
    expect(html).toContain('href="mailto:legal@example.com"');
  });
});
