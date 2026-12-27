import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MAX_ALL_CHARS, MAX_BYTES, MAX_KEYS, saveVisitorData, visitorData } from './visitor';

const ID = '0123456789abcdef';
const OTHER = 'fedcba9876543210';

const storedKeys = () =>
  Array.from({ length: localStorage.length }, (_, i) => localStorage.key(i)).sort();

beforeEach(() => localStorage.clear());
afterEach(() => vi.restoreAllMocks());

describe('what a visitor enters', () => {
  it('is there the next time, in the order it was written', () => {
    expect(visitorData(ID)).toEqual([]);
    expect(saveVisitorData(ID, { set: { b: '1', a: 'ł' } })).toBe('saved');
    expect(saveVisitorData(ID, { remove: ['b'], set: { c: '' } })).toBe('saved');
    expect(visitorData(ID)).toEqual([
      ['a', 'ł'],
      ['c', ''],
    ]);
    expect(saveVisitorData(ID, { clear: true, set: { d: '4' } })).toBe('saved');
    expect(visitorData(ID)).toEqual([['d', '4']]);
  });

  it('never becomes a key of the app’s, whatever the page names it', () => {
    localStorage.setItem('istota-theme', 'dark');
    const keys = ['istota-theme', `istota:relic-share:${OTHER}`, '__proto__', 'length'];
    for (const key of keys) {
      saveVisitorData(ID, { set: Object.fromEntries([[key, 'theirs']]) });
    }
    expect(storedKeys()).toEqual(['istota-theme', `istota:relic-share:${ID}`]);
    expect(localStorage.getItem('istota-theme')).toBe('dark');
    expect(new Map(visitorData(ID)).get('__proto__')).toBe('theirs');
    expect(visitorData(OTHER)).toEqual([]);
  });

  it('is one reader’s own, where two use one browser', () => {
    const names = [ID, `${ID}:alice`, `${ID}:bob`];
    for (const name of names) saveVisitorData(name, { set: { who: name } });
    for (const name of names) expect(visitorData(name)).toEqual([['who', name]]);
    saveVisitorData(`${ID}:bob`, { clear: true });
    expect(visitorData(`${ID}:bob`)).toEqual([]);
    expect(visitorData(ID)).toEqual([['who', ID]]);
    expect(visitorData(`${ID}:alice`)).toEqual([['who', `${ID}:alice`]]);
  });

  it('is cleared for one share alone', () => {
    localStorage.setItem('istota-theme', 'dark');
    saveVisitorData(ID, { set: { a: '1' } });
    saveVisitorData(OTHER, { set: { a: '2' } });
    expect(saveVisitorData(ID, { clear: true })).toBe('saved');
    expect(localStorage.getItem(`istota:relic-share:${ID}`)).toBeNull();
    expect(visitorData(OTHER)).toEqual([['a', '2']]);
    expect(localStorage.getItem('istota-theme')).toBe('dark');
  });

  it('is nothing when what is stored is not ours to read', () => {
    for (const text of ['', '{', 'null', '{"a":"1"}', '[["a"]]', '[["a",1]]', '["ab"]']) {
      localStorage.setItem(`istota:relic-share:${ID}`, text);
      expect(visitorData(ID)).toEqual([]);
    }
  });
});

describe('the room for it', () => {
  it('has a cap in bytes and in keys, and a refused change leaves what was there', () => {
    saveVisitorData(ID, { set: { a: '1' } });
    expect(saveVisitorData(ID, { set: { b: 'ł'.repeat(MAX_BYTES / 2) } })).toBe('full');
    const many = Object.fromEntries(Array.from({ length: MAX_KEYS }, (_, i) => [`k${i}`, '']));
    expect(saveVisitorData(ID, { set: many })).toBe('full');
    expect(visitorData(ID)).toEqual([['a', '1']]);
    expect(saveVisitorData(ID, { clear: true, set: many })).toBe('saved');
  });

  it('is shared by every share, so that the app keeps its own', () => {
    const large = 'x'.repeat(MAX_ALL_CHARS / 2);
    expect(saveVisitorData(OTHER, { set: { a: large } })).toBe('saved');
    expect(saveVisitorData(ID, { set: { a: large } })).toBe('full');
    expect(visitorData(OTHER)).toEqual([['a', large]]);
    expect(saveVisitorData(ID, { set: { a: '1' } })).toBe('saved');
  });

  it('can be used up by the app, or not be given at all', () => {
    const set = vi.spyOn(localStorage, 'setItem');
    set.mockImplementation(() => {
      throw new DOMException('full', 'QuotaExceededError');
    });
    expect(saveVisitorData(ID, { set: { a: '1' } })).toBe('full');
    set.mockRestore();
    vi.spyOn(window, 'localStorage', 'get').mockImplementation(() => {
      throw new DOMException('blocked', 'SecurityError');
    });
    expect(visitorData(ID)).toEqual([]);
    expect(saveVisitorData(ID, { set: { a: '1' } })).toBe('failed');
  });
});
