/**
 * Saved-place search for the location sidebar, which filters client-side
 * over the list the layout already holds.
 *
 * A port of the Python rule (`istota.lib.text_match.parse_query` and
 * `fold_text`, `istota.location.logic.place_search_tier`), which the API and
 * the skill CLI use. `location-search.cases.json` is read by both test suites,
 * so a change made to one side only fails a test.
 */

export interface PlaceTerm {
  text: string;
  phrase: boolean;
}

/** The fields searched, and the distance a place carries when anchored. */
export interface SearchablePlace {
  name: string;
  category?: string | null;
  notes?: string | null;
  distance_m?: number;
}

const MAX_TERMS = 8;
const MAX_QUERY_CODE_POINTS = 200;

// `parse_query` drops a term made only of these (its FTS5 operators), so a
// stray `-` is no term on either side.
const QUERY_PUNCTUATION = new Set('*^:()-+"');

// Letters NFKD leaves whole, applied after lower-casing. Python's
// `_FOLD_TABLE` in `text_match.py` is the same table.
const FOLD_TABLE: Record<string, string> = {
  ł: 'l',
  đ: 'd',
  ø: 'o',
  ß: 'ss',
  æ: 'ae',
  œ: 'oe',
  ı: 'i',
  // Python's casefold maps final sigma; toLowerCase keeps it.
  ς: 'σ',
};

function isOnlyPunctuation(value: string): boolean {
  for (const char of value) {
    if (!QUERY_PUNCTUATION.has(char) && char.trim() !== '') return false;
  }
  return true;
}

/**
 * Whitespace-separated terms, `"quoted phrases"` kept whole, at most 8 from
 * the first 200 code points. An empty, blank or punctuation-only query parses
 * to no terms, which is no search.
 */
export function parsePlaceQuery(q: string): PlaceTerm[] {
  const query = Array.from(q).slice(0, MAX_QUERY_CODE_POINTS).join('').normalize('NFC');
  const terms: PlaceTerm[] = [];
  for (const match of query.matchAll(/"([^"]*)"|(\S+)/gu)) {
    if (terms.length >= MAX_TERMS) break;
    const phrase = match[1] !== undefined;
    const value = (phrase ? match[1] : match[2]).trim();
    if (value && !isOnlyPunctuation(value)) {
      terms.push({ text: value, phrase });
    }
  }
  return terms;
}

/** Case- and accent-blind form of `s`: `Łódź` → `lodz`, `Straße` → `strasse`. */
export function foldText(s: string): string {
  const lowered = s.normalize('NFKD').replace(/\p{M}/gu, '').toLowerCase();
  return lowered.replace(/[łđøßæœıς]/g, (char) => FOLD_TABLE[char]);
}

/**
 * 0 when the folded name equals the folded query, 1 when every term is in the
 * name, 2 when every term is in at least one of name, category and notes;
 * null when some term is in none of them.
 */
function placeSearchTier(
  place: SearchablePlace,
  needles: string[],
  foldedQuery: string,
): number | null {
  const name = foldText(place.name);
  const fields = [name, foldText(place.category ?? ''), foldText(place.notes ?? '')];
  for (const needle of needles) {
    if (!fields.some((field) => field.includes(needle))) return null;
  }
  if (name === foldedQuery) return 0;
  if (needles.every((needle) => name.includes(needle))) return 1;
  return 2;
}

// Python compares str by code point and this by UTF-16 unit. The two differ
// only between an astral character and one above U+E000, which no place name
// here is expected to set side by side.
function compareStrings(a: string, b: string): number {
  if (a < b) return -1;
  if (a > b) return 1;
  return 0;
}

interface Ranked<T> {
  place: T;
  tier: number;
  foldedName: string;
}

/**
 * The places matching `q`, best first: by tier, then by `distance_m` when the
 * places carry one (the list was fetched with an anchor) or else by folded
 * name, then by name. A query with no terms returns `places` unchanged.
 */
export function searchPlaces<T extends SearchablePlace>(places: T[], q: string): T[] {
  const terms = parsePlaceQuery(q);
  if (terms.length === 0) return places;
  // A term of marks alone folds to '', which every field contains.
  const needles = terms.map((term) => foldText(term.text)).filter((needle) => needle !== '');
  if (needles.length === 0) return [];
  const foldedQuery = foldText(terms.map((term) => term.text).join(' '));

  const ranked: Ranked<T>[] = [];
  for (const place of places) {
    const tier = placeSearchTier(place, needles, foldedQuery);
    if (tier === null) continue;
    ranked.push({ place, tier, foldedName: foldText(place.name) });
  }

  ranked.sort((a, b) => {
    if (a.tier !== b.tier) return a.tier - b.tier;
    const da = a.place.distance_m;
    const db = b.place.distance_m;
    if (da !== undefined && db !== undefined) {
      if (da !== db) return da - db;
    } else {
      const byFolded = compareStrings(a.foldedName, b.foldedName);
      if (byFolded !== 0) return byFolded;
    }
    return compareStrings(a.place.name, b.place.name);
  });
  return ranked.map((item) => item.place);
}
