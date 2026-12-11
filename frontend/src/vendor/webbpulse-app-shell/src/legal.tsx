/**
 * A headless frame for terms, privacy and refund pages. Each product supplies
 * its own text, effective date, contact address, layout and class names; the
 * frame owns the structure: one heading, the effective date, anchored
 * sections and a contact link.
 *
 * @packageDocumentation
 */

import { createContext, useContext, type ReactNode } from 'react';

/**
 * A record that a person accepted one version of a legal document. Products
 * store it themselves; this is only its shape.
 */
export interface LegalAcceptance {
  /** Which document was accepted, such as `terms` or `privacy`. */
  documentId: string;
  /** The version of the document that was accepted, such as its effective date. */
  version: string;
  /** When it was accepted, as an ISO 8601 timestamp. */
  acceptedAt: string;
}

/** Class names for each part of {@link LegalPage}, all optional. */
export interface LegalPageClassNames {
  /** The `<article>` around the whole page. */
  article?: string;
  /** The `<header>` holding the kicker, title, summary and date. */
  header?: string;
  /** The `<h1>`. */
  title?: string;
  /** The paragraph holding the summary. */
  summary?: string;
  /** The paragraph holding the effective date. */
  effectiveDate?: string;
  /** The `<div>` around the sections. */
  body?: string;
}

/** Props for {@link LegalPage}. */
export interface LegalPageProps {
  /**
   * The page heading, such as `Privacy Policy`, drawn inside the `<h1>`. A
   * string renders as plain text; any other node, such as a heading with a
   * styled accent word, renders as given. The frame never needs the title as
   * plain text: document titles stay with the product's head management.
   */
  title: ReactNode;
  /** The date the current wording took effect, shown as written. */
  effectiveDate: string;
  /**
   * The effective date as `YYYY-MM-DD`, put on the `<time>` element's
   * `dateTime` so machines can read it. Omitted when not given.
   */
  effectiveDateTime?: string;
  /** The words before the date. Defaults to `Effective`. */
  effectiveDateLabel?: string;
  /** The address {@link ContactLink} links to anywhere inside the page. */
  contactEmail: string;
  /** A short line under the title that says what the page covers. */
  summary?: ReactNode;
  /** Something drawn above the title, such as an eyebrow label. */
  kicker?: ReactNode;
  /** Class names for each part of the page. */
  classNames?: LegalPageClassNames;
  /**
   * Wraps the finished article in the product's own public layout. The
   * article is returned unwrapped when omitted.
   */
  shell?: (article: ReactNode) => ReactNode;
  /** The sections, usually {@link LegalSection} elements. */
  children: ReactNode;
}

/** Props for {@link LegalSection}. */
export interface LegalSectionProps {
  /** The section heading, also the source of its anchor id. */
  heading: string;
  /** The anchor id. Defaults to {@link legalSectionId} of the heading. */
  id?: string;
  /** Something drawn before the heading, such as a clause number. */
  marker?: ReactNode;
  /** Class names for the `<section>`. */
  className?: string;
  /** Class names for the `<h2>`. */
  headingClassName?: string;
  /** Class names for the `<div>` around the body. */
  bodyClassName?: string;
  /** The section's paragraphs and lists. */
  children: ReactNode;
}

/** Props for {@link LegalList}. */
export interface LegalListProps {
  /** Class names for the `<ul>`. */
  className?: string;
  /** The `<li>` items. */
  children: ReactNode;
}

/** Props for {@link ContactLink}. */
export interface ContactLinkProps {
  /**
   * The address to link to. Defaults to the enclosing page's
   * `contactEmail`.
   */
  email?: string;
  /** Class names for the `<a>`. */
  className?: string;
  /** The link text. Defaults to the address itself. */
  children?: ReactNode;
}

/** Carries the page's contact address down to every {@link ContactLink}. */
const ContactEmailContext = createContext<string | undefined>(undefined);

/**
 * Turns a section heading into a stable anchor id: lower case, with every run
 * of characters other than letters and digits collapsed to one hyphen.
 *
 * @param heading - The section heading.
 * @returns The anchor id, such as `1-who-runs-it` for `1. Who runs it`.
 */
export function legalSectionId(heading: string): string {
  return heading
    .normalize('NFKD')
    .replace(/[̀-ͯ]/g, '')
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '');
}

/**
 * Renders a legal page: a header with the title and effective date, then the
 * sections, inside the product's own shell. It touches no browser globals, so
 * it renders the same on the server as in the browser.
 *
 * @param props - The page's text, date, contact address and styling.
 * @returns The page.
 */
export function LegalPage(props: LegalPageProps): ReactNode {
  const classNames = props.classNames ?? {};
  const article = (
    <article className={classNames.article}>
      <header className={classNames.header}>
        {props.kicker}
        <h1 className={classNames.title}>{props.title}</h1>
        {props.summary === undefined ? null : (
          <p className={classNames.summary}>{props.summary}</p>
        )}
        <p className={classNames.effectiveDate}>
          {props.effectiveDateLabel ?? 'Effective'}{' '}
          <time dateTime={props.effectiveDateTime}>{props.effectiveDate}</time>
        </p>
      </header>
      <div className={classNames.body}>{props.children}</div>
    </article>
  );
  return (
    <ContactEmailContext.Provider value={props.contactEmail}>
      {props.shell === undefined ? article : props.shell(article)}
    </ContactEmailContext.Provider>
  );
}

/**
 * Renders one titled, anchored section of a legal page, so a link to
 * `#<id>` lands on it.
 *
 * @param props - The heading, optional marker, styling and body.
 * @returns The section.
 */
export function LegalSection(props: LegalSectionProps): ReactNode {
  const id = props.id ?? legalSectionId(props.heading);
  const headingId = `${id}-heading`;
  return (
    <section id={id} aria-labelledby={headingId} className={props.className}>
      {props.marker}
      <h2 id={headingId} className={props.headingClassName}>
        {props.heading}
      </h2>
      <div className={props.bodyClassName}>{props.children}</div>
    </section>
  );
}

/**
 * Renders a bulleted list inside a legal section.
 *
 * @param props - The items and styling.
 * @returns The list.
 */
export function LegalList(props: LegalListProps): ReactNode {
  return <ul className={props.className}>{props.children}</ul>;
}

/**
 * Renders the contact address as a `mailto:` link.
 *
 * @param props - An optional address, styling and link text.
 * @returns The link.
 * @throws Error when no `email` is given and no {@link LegalPage} encloses it.
 */
export function ContactLink(props: ContactLinkProps): ReactNode {
  const pageEmail = useContext(ContactEmailContext);
  const email = props.email ?? pageEmail;
  if (email === undefined) {
    throw new Error(
      'ContactLink needs an email prop or an enclosing LegalPage with contactEmail.'
    );
  }
  return (
    <a href={`mailto:${email}`} className={props.className}>
      {props.children ?? email}
    </a>
  );
}
