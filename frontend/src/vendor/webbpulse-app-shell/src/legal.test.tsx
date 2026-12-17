import { cleanup, render, screen } from '@testing-library/react';
import type { ReactNode } from 'react';
import { renderToString } from 'react-dom/server';
import { afterEach, describe, expect, it } from 'vitest';

import {
  ContactLink,
  LegalFooter,
  LegalList,
  LegalPage,
  LegalSection,
  legalSectionId,
} from './legal';

afterEach(() => {
  cleanup();
});

/**
 * Builds a privacy page with one section, a list and a contact link.
 *
 * @param shell - An optional layout to wrap the article in.
 * @returns The page element.
 */
function privacyPage(shell?: (article: ReactNode) => ReactNode) {
  return (
    <LegalPage
      title="Privacy Policy"
      effectiveDate="October 14, 2026"
      effectiveDateTime="2026-10-14"
      contactEmail="legal@example.com"
      summary="What we collect."
      classNames={{ title: 'title-class', body: 'body-class' }}
      {...(shell === undefined ? {} : { shell })}
    >
      <LegalSection heading="1. What we collect" headingClassName="h2-class">
        <LegalList className="list-class">
          <li>Email</li>
        </LegalList>
        <p>
          Write to <ContactLink />.
        </p>
      </LegalSection>
    </LegalPage>
  );
}

describe('LegalPage', () => {
  it('renders the title as the only level one heading with its class', () => {
    render(privacyPage());
    const heading = screen.getByRole('heading', { level: 1 });
    expect(heading.textContent).toBe('Privacy Policy');
    expect(heading.className).toBe('title-class');
    expect(screen.getByText('What we collect.')).toBeTruthy();
  });

  it('renders a node title inside the level one heading with its markup', () => {
    render(
      <LegalPage
        title={
          <>
            Privacy <span className="accent">Policy</span>
          </>
        }
        effectiveDate="October 14, 2026"
        contactEmail="legal@example.com"
        classNames={{ title: 'title-class' }}
      >
        <p>Body</p>
      </LegalPage>
    );
    const heading = screen.getByRole('heading', { level: 1 });
    expect(heading.textContent).toBe('Privacy Policy');
    expect(heading.className).toBe('title-class');
    expect(heading.innerHTML).toBe(
      'Privacy <span class="accent">Policy</span>'
    );
  });

  it('renders a string title as plain text in the heading', () => {
    render(privacyPage());
    const heading = screen.getByRole('heading', { level: 1 });
    expect(heading.innerHTML).toBe('Privacy Policy');
    expect(heading.children).toHaveLength(0);
  });

  it('shows the effective date with a default label and machine date', () => {
    render(privacyPage());
    const time = screen.getByText('October 14, 2026');
    expect(time.tagName).toBe('TIME');
    expect(time.getAttribute('datetime')).toBe('2026-10-14');
    expect(time.parentElement?.textContent).toBe('Effective October 14, 2026');
  });

  it('takes a custom date label', () => {
    render(
      <LegalPage
        title="Terms"
        effectiveDate="April 15, 2026"
        effectiveDateLabel="Last updated:"
        contactEmail="legal@example.com"
      >
        <p>Body</p>
      </LegalPage>
    );
    expect(screen.getByText('April 15, 2026').parentElement?.textContent).toBe(
      'Last updated: April 15, 2026'
    );
  });

  it('wraps the article in the product shell', () => {
    render(
      privacyPage((article) => <main data-testid="shell">{article}</main>)
    );
    const shell = screen.getByTestId('shell');
    expect(shell.querySelector('article h1')?.textContent).toBe(
      'Privacy Policy'
    );
  });

  it('renders to a server string with the anchors and link', () => {
    const html = renderToString(privacyPage());
    expect(html).toContain('<h1 class="title-class">Privacy Policy</h1>');
    expect(html).toContain('id="1-what-we-collect"');
    expect(html).toContain('href="mailto:legal@example.com"');
  });
});

describe('LegalSection', () => {
  it('anchors the section on its heading and labels it by the heading', () => {
    render(privacyPage());
    const section = screen.getByRole('region', { name: '1. What we collect' });
    expect(section.id).toBe('1-what-we-collect');
    const heading = screen.getByRole('heading', { level: 2 });
    expect(heading.className).toBe('h2-class');
    expect(screen.getByRole('list').className).toBe('list-class');
  });

  it('uses an explicit id and draws the marker before the heading', () => {
    render(
      <LegalSection
        heading="Cookies"
        id="cookies"
        marker={<span>03</span>}
        bodyClassName="body"
      >
        <p>None.</p>
      </LegalSection>
    );
    const section = screen.getByRole('region', { name: 'Cookies' });
    expect(section.id).toBe('cookies');
    expect(section.firstElementChild?.textContent).toBe('03');
    expect(section.querySelector('.body')?.textContent).toBe('None.');
  });
});

describe('legalSectionId', () => {
  it('collapses punctuation and accents into hyphens', () => {
    expect(legalSectionId('1. Who runs Standupless?')).toBe(
      '1-who-runs-standupless'
    );
    expect(legalSectionId('  Données & Cookies  ')).toBe('donnees-cookies');
  });
});

describe('ContactLink', () => {
  it('links to the page contact address by default', () => {
    render(privacyPage());
    const link = screen.getByRole('link', { name: 'legal@example.com' });
    expect(link.getAttribute('href')).toBe('mailto:legal@example.com');
  });

  it('takes an explicit address, class and text outside a page', () => {
    render(
      <ContactLink email="help@example.com" className="accent">
        Email us
      </ContactLink>
    );
    const link = screen.getByRole('link', { name: 'Email us' });
    expect(link.getAttribute('href')).toBe('mailto:help@example.com');
    expect(link.className).toBe('accent');
  });

  it('throws when it has no address to link to', () => {
    expect(() => renderToString(<ContactLink />)).toThrow(/ContactLink needs/);
  });
});

describe('LegalFooter', () => {
  const links = [
    { href: '/terms', label: 'Terms of Service' },
    { href: '/privacy', label: 'Privacy Policy' },
  ];

  it('links every legal page in order inside a labelled nav', () => {
    render(
      <LegalFooter links={links} classNames={{ link: 'link-class' }}>
        <span>WebbPulse Terraform</span>
      </LegalFooter>
    );
    const nav = screen.getByRole('navigation', { name: 'Legal' });
    const anchors = nav.querySelectorAll('a');
    expect(Array.from(anchors, (a) => a.getAttribute('href'))).toEqual([
      '/terms',
      '/privacy',
    ]);
    expect(
      screen.getByRole('link', { name: 'Terms of Service' }).className
    ).toBe('link-class');
    expect(screen.getByRole('contentinfo').textContent).toContain(
      'WebbPulse Terraform'
    );
  });

  it('draws each link through renderLink and takes a nav label', () => {
    render(
      <LegalFooter
        links={links}
        navLabel="Policies"
        classNames={{ link: 'routed' }}
        renderLink={(link, className) => (
          <a href={`#${link.href}`} className={className} data-routed="yes">
            {link.label}
          </a>
        )}
      />
    );
    const terms = screen.getByRole('link', { name: 'Terms of Service' });
    expect(terms.getAttribute('href')).toBe('#/terms');
    expect(terms.getAttribute('data-routed')).toBe('yes');
    expect(terms.className).toBe('routed');
    expect(screen.getByRole('navigation', { name: 'Policies' })).toBeTruthy();
  });

  it('renders on a server without a router', () => {
    const html = renderToString(<LegalFooter links={links} />);
    expect(html).toContain('href="/privacy"');
    expect(html).toContain('aria-label="Legal"');
  });
});

describe('legalSectionId edges', () => {
  it('trims hyphens left by punctuation at either end', () => {
    expect(legalSectionId('--- Terms ---')).toBe('terms');
    expect(legalSectionId('?!')).toBe('');
  });

  it('returns quickly on a long run of hyphens inside the heading', () => {
    const heading = `a${'-'.repeat(200_000)}b${'-'.repeat(200_000)}`;
    expect(legalSectionId(heading)).toBe('a-b');
  });
});
