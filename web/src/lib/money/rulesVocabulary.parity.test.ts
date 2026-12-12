import { describe, expect, it } from 'vitest';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import {
  ACTION_TYPES,
  AMOUNT_OPS,
  BOOK_SLOTS,
  DIRECTIONS,
  FIELDS,
  OPS_BY_FIELD,
  STRING_OPS,
} from './rules';

/**
 * The editor's rule vocabulary against the engine's, read from
 * `core/rules.py`, the source `GET /config/transaction-rules/vocabulary`
 * serves. A field or op added on one side and not the other fails here
 * rather than as an editor that cannot offer it, or offers one the server
 * refuses.
 */

const RULES_PY = readFileSync(
  resolve(process.cwd(), '..', 'src/istota/money/core/rules.py'),
  'utf8',
);

/** The string literals of a tuple assignment such as `NAME = ("a", "b")`. */
function tuple(name: string): string[] {
  const m = new RegExp(`^${name} = \\(([\\s\\S]*?)\\)$`, 'm').exec(RULES_PY);
  if (!m) throw new Error(`${name} not found in rules.py`);
  return [...m[1].matchAll(/"([^"]+)"/g)].map((x) => x[1]);
}

function opsByField(): Record<string, string[]> {
  const m = /^OPS_BY_FIELD[^=]*= \{([\s\S]*?)^\}/m.exec(RULES_PY);
  if (!m) throw new Error('OPS_BY_FIELD not found in rules.py');
  const named: Record<string, string[]> = {
    STRING_OPS: tuple('STRING_OPS'),
    AMOUNT_OPS: tuple('AMOUNT_OPS'),
    DIRECTION_OPS: tuple('DIRECTION_OPS'),
  };
  const out: Record<string, string[]> = {};
  for (const line of m[1].split('\n')) {
    const entry = /"(\w+)":\s*(.+?),?\s*$/.exec(line.trim());
    if (!entry) continue;
    const rhs = entry[2].replace(/,$/, '');
    out[entry[1]] = named[rhs] ?? [...rhs.matchAll(/"([^"]+)"/g)].map((x) => x[1]);
  }
  return out;
}

describe('rule vocabulary parity with core/rules.py', () => {
  it('has the same fields in the same order', () => {
    expect(FIELDS).toEqual(tuple('FIELDS_V2'));
  });

  it('has the same operators', () => {
    expect(STRING_OPS).toEqual(tuple('STRING_OPS'));
    expect(AMOUNT_OPS).toEqual(tuple('AMOUNT_OPS'));
    expect(OPS_BY_FIELD).toEqual(opsByField());
  });

  it('has the same actions, directions and book slots', () => {
    expect(ACTION_TYPES).toEqual(tuple('ACTION_TYPES'));
    expect(DIRECTIONS).toEqual(tuple('DIRECTIONS'));
    expect(BOOK_SLOTS).toEqual(tuple('BOOK_SLOTS'));
  });
});
