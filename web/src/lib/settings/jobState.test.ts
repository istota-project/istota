import { describe, expect, it } from 'vitest';
import { entryKind, entryWords, orderEntries } from './jobState';

describe('requested entries', () => {
  it('tells a reach, a skill and a host apart', () => {
    expect(entryKind('open')).toBe('access');
    expect(entryKind('public')).toBe('access');
    expect(entryKind('mail')).toBe('access');
    expect(entryKind('skill:browse')).toBe('skill');
    expect(entryKind('github.com')).toBe('host');
    expect(entryKind('192.168.1.10:8080')).toBe('host');
  });

  it('orders a reach first, then skills, then hosts, each kind as it came', () => {
    const entries = ['pypi.org', 'skill:devbox', 'github.com', 'open', 'skill:browse'];
    expect(orderEntries(entries, (entry) => entry)).toEqual([
      'open',
      'skill:devbox',
      'skill:browse',
      'pypi.org',
      'github.com',
    ]);
    expect(entries[0]).toBe('pypi.org');
  });

  it('words each kind for a sentence', () => {
    expect(entryWords('open')).toBe('Full access');
    expect(entryWords('skill:browse')).toBe('the browse skill');
    expect(entryWords('github.com')).toBe('github.com');
  });
});
