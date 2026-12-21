/**
 * An entity's invoice number pattern, mirroring `money/core/number_series.py`
 * so a message lands on the field before a save. The Python copy is the
 * authoritative one: the store makes the same checks, plus the two that need
 * the database (another entity's pattern, a number already issued), and is the
 * one that counts. `numberPatternCases.json` holds the patterns and verdicts
 * both test suites read, so the two copies fail together when they drift.
 */

const MAX_NUMBER_CHARS = 256;
const SEQ_DIGITS_FOR_LENGTH = 9;
const MAX_SEQ_WIDTH = 20;
const LEGACY_PREFIX = 'INV-';
const LITERAL_CHAR = /^[A-Za-z0-9/_.-]$/;
const SEQ_TOKEN = /^seq(?::([0-9]{1,2}))?$/;
const PY_ESCAPES: Record<string, string> = { '\\': '\\\\', '\n': '\\n', '\r': '\\r', '\t': '\\t' };

type Part =
  | { kind: 'literal'; text: string }
  | { kind: 'seq'; width: number }
  | { kind: 'yyyy' }
  | { kind: 'mm' };

class PatternError extends Error {}

/** One character as Python's `repr()` writes it, which the store's message uses. */
function pyRepr(char: string): string {
  const code = char.codePointAt(0) ?? 0;
  let body = PY_ESCAPES[char] ?? char;
  if (!(char in PY_ESCAPES) && (code < 0x20 || code === 0x7f)) {
    body = `\\x${code.toString(16).padStart(2, '0')}`;
  }
  return char === "'" ? `"'"` : `'${body}'`;
}

function tokenPart(token: string): Part {
  if (token === 'yyyy' || token === 'mm') return { kind: token };
  const match = SEQ_TOKEN.exec(token);
  if (!match) {
    throw new PatternError(`{${token}} is not a token; use {seq}, {seq:N}, {yyyy} or {mm}`);
  }
  const width = match[1] ? Number(match[1]) : 0;
  if (match[1] !== undefined && (width < 1 || width > MAX_SEQ_WIDTH)) {
    throw new PatternError(`{seq:N} pads to 1 to ${MAX_SEQ_WIDTH} digits`);
  }
  return { kind: 'seq', width };
}

function parsePattern(pattern: string): Part[] {
  const parts: Part[] = [];
  let literal = '';
  let i = 0;
  while (i < pattern.length) {
    // By code point, as Python walks a string, so a refused emoji is named whole.
    const char = String.fromCodePoint(pattern.codePointAt(i) ?? 0);
    if (char === '{') {
      const end = pattern.indexOf('}', i + 1);
      if (end < 0) throw new PatternError('a { has no closing }');
      if (literal) {
        parts.push({ kind: 'literal', text: literal });
        literal = '';
      }
      parts.push(tokenPart(pattern.slice(i + 1, end)));
      i = end + 1;
      continue;
    }
    if (char === '}') throw new PatternError('a } has no opening {');
    if (!LITERAL_CHAR.test(char)) {
      throw new PatternError(
        `${pyRepr(char)} is not allowed; use letters, digits and / _ . - between the tokens`,
      );
    }
    literal += char;
    i += char.length;
  }
  if (literal) parts.push({ kind: 'literal', text: literal });

  const kinds = parts.map((part) => part.kind);
  if (kinds.filter((kind) => kind === 'seq').length !== 1) {
    throw new PatternError('{seq} must appear exactly once');
  }
  if (kinds.includes('mm') && !kinds.includes('yyyy')) {
    throw new PatternError('{mm} needs {yyyy} too, or the numbers repeat every year');
  }
  const first = parts[0];
  if (first.kind === 'literal' && first.text.startsWith(LEGACY_PREFIX)) {
    throw new PatternError(
      `${LEGACY_PREFIX} begins the shared INV-000001 sequence's numbers; use another prefix`,
    );
  }
  let longest = 0;
  for (const part of parts) {
    if (part.kind === 'literal') longest += part.text.length;
    else if (part.kind === 'seq') longest += Math.max(part.width, SEQ_DIGITS_FOR_LENGTH);
    else longest += part.kind === 'yyyy' ? 4 : 2;
  }
  if (longest > MAX_NUMBER_CHARS) {
    throw new PatternError(`its numbers could be longer than ${MAX_NUMBER_CHARS} characters`);
  }
  return parts;
}

/** Why `pattern` cannot be used, or `''`. Blank is the shared INV- sequence. */
export function numberPatternError(pattern: string): string {
  const trimmed = pattern.trim();
  if (!trimmed) return '';
  try {
    parsePattern(trimmed);
  } catch (e) {
    if (e instanceof PatternError) return e.message;
    throw e;
  }
  return '';
}

function escapeRegExp(text: string): string {
  return text.replace(/[.*+?^${}()|[\]\\/-]/g, '\\$&');
}

/** Whether some date and sequence number could make `pattern` render `number`. */
export function numberPatternCouldRender(pattern: string, number: string): boolean {
  const source = parsePattern(pattern)
    .map((part) => {
      if (part.kind === 'literal') return escapeRegExp(part.text);
      if (part.kind === 'seq') return part.width ? `[0-9]{${part.width},}` : '[0-9]+';
      return part.kind === 'yyyy' ? '[0-9]{4}' : '[0-9]{2}';
    })
    .join('');
  return new RegExp(`^${source}$`).test(number);
}
