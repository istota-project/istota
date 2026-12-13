/**
 * SE account patterns picked from the tax ledger, the client half of
 * `core/tax.py`'s `se_account_pattern`, `parse_se_account_pattern` and
 * `pattern_matches`. A picked pattern must come out byte for byte as the
 * server writes it, or the server reads it back as a hand-written one.
 */

// Python's `re.escape` since 3.7: these characters and no others.
const PY_SPECIAL = new Set('()[]{}?*+-|^$\\.&~# \t\n\r\v\f');

function pyEscape(text: string): string {
  let out = '';
  for (const ch of text) out += PY_SPECIAL.has(ch) ? `\\${ch}` : ch;
  return out;
}

const PICKED = /^\(\?-i:(.+)\)(\$|\(\?::\|\$\))$/;

/** The pattern for one account, and its subaccounts with `subtree`. */
export function accountPattern(account: string, subtree: boolean): string {
  return `(?-i:${pyEscape(account)})${subtree ? '(?::|$)' : '$'}`;
}

/** The account and subtree flag of a pattern `accountPattern` wrote, else null. */
export function parseAccountPattern(pattern: string): { account: string; subtree: boolean } | null {
  const found = PICKED.exec(pattern);
  if (!found) return null;
  const account = found[1].replace(/\\(.)/g, '$1');
  if (pyEscape(account) !== found[1]) return null;
  return { account, subtree: found[2] !== '$' };
}

/**
 * Whether the estimate counts `account` under `pattern`: BQL's
 * `account ~ '^(?:pattern)'`, which ignores case. A picked pattern is
 * compared as text, since `(?-i:…)` is not JavaScript everywhere; a pattern
 * this browser cannot compile matches nothing here.
 */
export function patternMatches(pattern: string, account: string): boolean {
  const picked = parseAccountPattern(pattern);
  if (picked) {
    return (
      account === picked.account || (picked.subtree && account.startsWith(`${picked.account}:`))
    );
  }
  try {
    return new RegExp(`^(?:${pattern})`, 'i').test(account);
  } catch {
    return false;
  }
}
