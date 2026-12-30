import { describe, it, expect } from 'vitest';
import {
  adminPolicyLabel,
  belowFloor,
  OUTBOUND_POLICIES,
  policyDescription,
  policyLabel,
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
    expect(base).toMatch(/On a thread, Istota can agree to a time/);
    expect(base).not.toMatch(/goes back to approval/);
    expect(policyDescription('outside_threads', 30)).toBe(
      `${base} A thread goes back to approval after 30 days with no mail from Istota to that person.`,
    );
    expect(policyDescription('outside_threads', 1)).toMatch(/after 1 day with/);
    expect(policyDescription('outside_threads', 0)).toBe(
      `${base} A thread never goes back to approval on its own.`,
    );
    expect(policyDescription('untrusted', 30)).toBe(policyDescription('untrusted'));
  });
});
