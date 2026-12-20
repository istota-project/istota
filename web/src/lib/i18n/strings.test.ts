import { describe, it, expect } from 'vitest';
import { around, english, translator } from './strings';

describe('translator', () => {
  it('uses the English beside the id when the server sent no strings', () => {
    expect(translator(undefined)('page.x.heading', 'An email')).toBe('An email');
    expect(english('page.x.heading', 'An email')).toBe('An email');
  });

  it('uses the English when the strings lack the id', () => {
    expect(translator({ 'page.x.other': 'Inny' })('page.x.heading', 'An email')).toBe('An email');
  });

  it('uses the translation when the strings hold the id', () => {
    expect(translator({ 'page.x.heading': 'E-mail' })('page.x.heading', 'An email')).toBe('E-mail');
  });

  it('fills each placeholder, in the translation as in the English', () => {
    const t = translator({ 'page.x.sent': 'Wysłano {email} do {recipients}.' });
    const values = { email: '“Hi”', recipients: 'a@x.invalid' };
    expect(t('page.x.sent', 'Sent {email} to {recipients}.', values)).toBe(
      'Wysłano “Hi” do a@x.invalid.',
    );
    expect(english('page.x.n', 'Draft {n} of {n}', { n: 2 })).toBe('Draft 2 of 2');
  });

  it('inserts a value holding braces as it is, never reading it again', () => {
    const t = translator({ 'page.x.sent': 'Sent {email} to {recipients}.' });
    expect(t('page.x.sent', '', { email: '{recipients}', recipients: 'b@x.invalid' })).toBe(
      'Sent {recipients} to b@x.invalid.',
    );
  });

  it('leaves a placeholder with no value as written', () => {
    expect(english('page.x.y', 'Until {expires}.', {})).toBe('Until {expires}.');
  });

  it('reads no inherited property as a value', () => {
    expect(english('page.x.y', 'A {constructor}.', {})).toBe('A {constructor}.');
  });
});

describe('around', () => {
  it('splits a template at its placeholder, so the value can be drawn as markup', () => {
    expect(around('Publishes as {name}, marked trusted.', 'name')).toEqual([
      'Publishes as ',
      ', marked trusted.',
    ]);
  });

  it('keeps a translation that moved the placeholder', () => {
    expect(around('{name}: publikuje.', 'name')).toEqual(['', ': publikuje.']);
  });

  it('returns the whole text when the placeholder is missing', () => {
    expect(around('No value here.', 'name')).toEqual(['No value here.', '']);
  });
});
