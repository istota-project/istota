import { describe, expect, it } from 'vitest';
import { outsideLink, pageMessage } from './messages';

describe('what a page may say to the viewer', () => {
  it('takes the four messages and nothing beside their own fields', () => {
    expect(pageMessage({ type: 'set', key: 'a', value: '1', extra: 1 })).toEqual({
      type: 'set',
      key: 'a',
      value: '1',
    });
    expect(pageMessage({ type: 'remove', key: '' })).toEqual({ type: 'remove', key: '' });
    expect(pageMessage({ type: 'clear' })).toEqual({ type: 'clear' });
    expect(pageMessage({ type: 'open', url: 'https://example.com/a' })).toEqual({
      type: 'open',
      url: 'https://example.com/a',
    });
  });

  it.each([
    null,
    undefined,
    'clear',
    ['clear'],
    {},
    { type: 'navigate', url: 'https://example.com' },
    { type: 'set', key: 'a' },
    { type: 'set', key: 'a', value: 1 },
    { type: 'set', key: 1, value: 'a' },
    { type: 'set', value: 'a' },
    { type: 'remove' },
    { type: 'remove', key: null },
    { type: 'open' },
    { type: 'open', url: { href: 'https://example.com' } },
    { type: { toString: String } },
  ])('ignores %j', (data) => {
    expect(pageMessage(data)).toBeNull();
  });
});

describe('a link out of a page', () => {
  it('keeps the whole address and names where it goes', () => {
    expect(outsideLink('https://example.com/a?b=c#d')).toEqual({
      href: 'https://example.com/a?b=c#d',
      place: 'example.com',
    });
    expect(outsideLink('http://example.com:8080')).toEqual({
      href: 'http://example.com:8080/',
      place: 'example.com:8080',
    });
    expect(outsideLink('mailto:ann@example.com?subject=Hi')).toEqual({
      href: 'mailto:ann@example.com?subject=Hi',
      place: 'ann@example.com',
    });
  });

  it('names the host an address really goes to', () => {
    expect(outsideLink('https://bank.example@evil.example/')?.place).toBe('evil.example');
  });

  it.each([
    'javascript:alert(1)',
    ' javascript:alert(1)',
    'java\nscript:alert(1)',
    'data:text/html,x',
    'blob:https://example.com/x',
    'file:///etc/passwd',
    'istota://open',
    'tel:123',
    '/istota/api/me',
    '//example.com',
    '',
    'https://',
  ])('refuses %j', (url) => {
    expect(outsideLink(url)).toBeNull();
  });
});
