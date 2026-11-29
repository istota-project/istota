/**
 * The sidebar's place search, held to the Python matcher by the case table
 * both suites read (`tests/test_location.py::TestPlaceSearch` reads the same
 * file), so a rule change made on one side only fails here or there.
 */
import { describe, expect, it } from 'vitest';

import cases from './location-search.cases.json';
import { foldText, parsePlaceQuery, searchPlaces } from './location-search';

interface CasePlace {
  name: string;
  category?: string;
  notes?: string;
}

interface SearchCase {
  why: string;
  query: string;
  places: CasePlace[];
  expected: string[];
}

describe('the shared case table', () => {
  for (const c of cases as SearchCase[]) {
    it(`${JSON.stringify(c.query)}: ${c.why}`, () => {
      const places = c.places.map((p, i) => ({
        id: i + 1,
        name: p.name,
        category: p.category ?? '',
        notes: p.notes ?? null,
      }));
      expect(searchPlaces(places, c.query).map((p) => p.name)).toEqual(c.expected);
    });
  }
});

describe('foldText', () => {
  it.each([
    ['Łódź', 'lodz'],
    ['Bułkę', 'bulke'],
    ['Straße', 'strasse'],
    ['Smørrebrød', 'smorrebrod'],
    ['Dükkanı', 'dukkani'],
    ['ÆRØ Œuvre', 'aero oeuvre'],
    ['Đakovo', 'dakovo'],
  ])('%s folds to %s', (raw, folded) => {
    expect(foldText(raw)).toBe(folded);
  });

  it('folds composed and decomposed ó alike', () => {
    const composed = 'Ogród'.normalize('NFC');
    const decomposed = 'Ogród'.normalize('NFD');
    expect(composed).not.toBe(decomposed);
    expect(foldText(composed)).toBe('ogrod');
    expect(foldText(decomposed)).toBe('ogrod');
  });
});

describe('parsePlaceQuery', () => {
  it('keeps a quoted phrase whole, spaces included', () => {
    expect(parsePlaceQuery('"green tea" house')).toEqual([
      { text: 'green tea', phrase: true },
      { text: 'house', phrase: false },
    ]);
  });

  it('keeps at most 8 terms', () => {
    const terms = parsePlaceQuery('a b c d e f g h i j');
    expect(terms.map((t) => t.text)).toEqual(['a', 'b', 'c', 'd', 'e', 'f', 'g', 'h']);
  });

  it('reads only the first 200 characters', () => {
    const terms = parsePlaceQuery(`${'x'.repeat(199)} tail`);
    expect(terms.map((t) => t.text)).toEqual(['x'.repeat(199)]);
  });

  it('counts the 200 characters in code points, not UTF-16 units', () => {
    const astral = '😀'.repeat(199);
    expect(parsePlaceQuery(`${astral}z`).map((t) => t.text)).toEqual([`${astral}z`]);
  });

  it('drops a term made only of query punctuation', () => {
    expect(parsePlaceQuery('- * () +^: ramen').map((t) => t.text)).toEqual(['ramen']);
  });

  it('keeps punctuation outside that set, as the Python parser does', () => {
    expect(parsePlaceQuery('& ramen').map((t) => t.text)).toEqual(['&', 'ramen']);
  });

  it('parses blank, punctuation-only and empty-quote input to nothing', () => {
    expect(parsePlaceQuery('')).toEqual([]);
    expect(parsePlaceQuery('   ')).toEqual([]);
    expect(parsePlaceQuery('- * ()')).toEqual([]);
    expect(parsePlaceQuery('""')).toEqual([]);
  });
});

describe('searchPlaces with distances', () => {
  const places = [
    { id: 1, name: 'Ramen Far', category: '', notes: null, distance_m: 9000 },
    { id: 2, name: 'Ramen Near', category: '', notes: null, distance_m: 300 },
    { id: 3, name: 'Noodle Bar', category: 'ramen', notes: null, distance_m: 10 },
  ];

  it('ranks by tier first, then by distance within a tier', () => {
    expect(searchPlaces(places, 'ramen').map((p) => p.name)).toEqual([
      'Ramen Near',
      'Ramen Far',
      'Noodle Bar',
    ]);
  });

  it('returns the list untouched for a query with no terms', () => {
    expect(searchPlaces(places, ' - ')).toEqual(places);
  });
});
