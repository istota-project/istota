import { describe, it, expect } from 'vitest';
import {
  adminPolicyLabel,
  belowFloor,
  OUTBOUND_POLICIES,
  policyDescription,
  policyLabel,
  resolvePolicy,
} from './outboundPolicy';

describe('the outbound approval levels', () => {
  it('orders them as mail/outbound_policy.py does', () => {
    expect(OUTBOUND_POLICIES).toEqual(['off', 'outside_threads', 'untrusted', 'all']);
    expect(belowFloor('off', 'outside_threads')).toBe(true);
    expect(belowFloor('outside_threads', 'untrusted')).toBe(true);
    expect(belowFloor('outside_threads', 'outside_threads')).toBe(false);
    expect(belowFloor('untrusted', 'outside_threads')).toBe(false);
  });

  it('labels the thread level', () => {
    expect(policyLabel('outside_threads')).toBe(
      "Ask me, except for people I trust and threads I'm part of",
    );
  });

  it('speaks of the user, not of the reader, to an admin', () => {
    for (const level of OUTBOUND_POLICIES) {
      expect(adminPolicyLabel(level)).not.toBe(level);
      expect(adminPolicyLabel(level)).not.toMatch(/\b(me|I|I'm)\b/);
    }
    expect(adminPolicyLabel('later')).toBe('later');
  });

  it('names the lapse only for the thread level, and only when it is known', () => {
    const base = policyDescription('outside_threads');
    expect(base).toBe('Threads you started or approved.');
    expect(policyDescription('outside_threads', 30)).toBe(
      "Threads you started or approved, for 30 days after Istota's last mail.",
    );
    expect(policyDescription('outside_threads', 1)).toMatch(/for 1 day after/);
    expect(policyDescription('outside_threads', 0)).toBe(base);
    expect(policyDescription('untrusted', 30)).toBe(policyDescription('untrusted'));
  });

  it.each([
    ['', 'untrusted', 'off', 'untrusted'],
    ['off', 'untrusted', 'off', 'off'],
    ['off', 'untrusted', 'outside_threads', 'outside_threads'],
    ['later', 'all', 'off', 'all'],
    ['', 'later', 'later', 'untrusted'],
  ])('resolves %j over the default %s and floor %s to %s', (stored, fallback, floor, level) => {
    expect(resolvePolicy(stored, fallback, floor)).toBe(level);
  });
});
