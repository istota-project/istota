/**
 * The words a signed-out page is drawn in: the server's translated templates
 * (`strings`, keyed by registry id), else the page's own English.
 *
 * A page calls `t('page.draft_review.pending_heading', 'An email waiting for
 * your approval')` with the English literal beside the id, so a page that
 * cannot reach the server still has words; `tests/test_i18n_page_strings.py`
 * holds each literal equal to the registry's. Values are filled in after the
 * lookup by one pass over the template, the server's `safe_format` rule, so a
 * value holding braces (a subject such as `{link}`) is inserted as it is and
 * never read again. The result is text, for a text node.
 */

export type Strings = Record<string, string>;

export type T = (id: string, english: string, values?: Record<string, string | number>) => string;

const PLACEHOLDER = /\{([a-z][a-z0-9_]*)\}/g;

export function translator(strings: Strings | undefined): T {
  return (id, english, values) => {
    const template = strings?.[id] ?? english;
    if (!values) return template;
    return template.replace(PLACEHOLDER, (whole, name: string) =>
      Object.hasOwn(values, name) ? String(values[name]) : whole,
    );
  };
}

/** The English page: every id reads as the literal beside it. */
export const english: T = translator(undefined);
