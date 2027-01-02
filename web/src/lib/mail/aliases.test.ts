import { describe, expect, it } from 'vitest';
import { isCatchallOff, mailTextParts } from './aliases';

describe('mailTextParts', () => {
  it('leaves text without links alone, markup and all', () => {
    const text = '<b>Hi</b> *there*\n[x](y) mail me@example.com or see example.com';
    expect(mailTextParts(text)).toEqual([{ text }]);
    expect(mailTextParts('')).toEqual([]);
  });

  it('writes out the host a link opens', () => {
    expect(mailTextParts('Go to https://shop.example.com/a?b=1 now')).toEqual([
      { text: 'Go to ' },
      { text: 'shop.example.com/a?b=1', href: 'https://shop.example.com/a?b=1' },
      { text: ' now' },
    ]);
  });

  it('does not let a label or an address name another host', () => {
    // The server writes a page's link as `label (address)`.
    const parts = mailTextParts('https://bank.example.com (https://evil.example.org/x)');
    expect(parts.filter((part) => part.href)).toEqual([
      { text: 'bank.example.com', href: 'https://bank.example.com/' },
      { text: 'evil.example.org/x', href: 'https://evil.example.org/x' },
    ]);
    const [link] = mailTextParts('https://bank.example.com@evil.example.org/');
    expect(link.text.startsWith('evil.example.org')).toBe(true);
    const [other] = mailTextParts('https://b\u0430nk.example.com/');
    expect(other.text).toMatch(/^xn--/);
  });

  it('keeps the label of a held link as text, and its exact address', () => {
    const url = 'https://lists.example.com/confirm?t=a.b_c*&u=x%28y%29.';
    expect(mailTextParts(`Hello. [Confirm *now*](${url})\nBye`)).toEqual([
      { text: 'Hello. ' },
      { text: 'Confirm *now* (' },
      { text: 'lists.example.com/confirm?t=a.b_c*&u=x%28y%29.', href: url },
      { text: ')' },
      { text: '\nBye' },
    ]);
  });

  it('does not let a held link claim another host by its label', () => {
    const parts = mailTextParts(
      '[https://bank.example.com](https://bank.example.com@evil.example.org/x)',
    );
    expect(parts.filter((part) => part.href).map((part) => part.text)).toEqual([
      'evil.example.org/x',
    ]);
  });

  it('searches a long run of brackets in one pass', () => {
    const text = '['.repeat(50_000) + '[a]('.repeat(20_000);
    expect(mailTextParts(text)).toEqual([{ text }]);
  });

  it.each([
    '[Confirm](javascript:alert(1))',
    'javascript:alert(1)',
    'data:text/html,x',
    'mailto:a@example.com',
    'ftp://files.example.com/x',
    '//evil.example.org/x',
    '/settings/email',
  ])('makes no link of %s', (text) => {
    expect(mailTextParts(text).some((part) => part.href)).toBe(false);
  });

  it('cuts a long address and never its host', () => {
    const url = `https://click.example.com/${'x'.repeat(300)}`;
    const [link] = mailTextParts(url);
    expect(link.href).toBe(url);
    expect(link.text).toMatch(/^click\.example\.com\/x+…$/);
    expect(link.text.length).toBe(61);
    const host = `${'a'.repeat(60)}.example.com`;
    expect(mailTextParts(`https://${host}/x`)[0].text).toBe(`${host}…`);
  });
});

it('knows the refusal that means there are no aliases here', () => {
  expect(isCatchallOff(Object.assign(new Error('x'), { body: { error: 'catchall_off' } }))).toBe(
    true,
  );
  for (const other of [new Error('x'), null, { body: null }, { body: { error: 'limit' } }])
    expect(isCatchallOff(other)).toBe(false);
});
