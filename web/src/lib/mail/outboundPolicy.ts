/**
 * The outbound approval levels, weakest first, as `mail/outbound_policy.py`
 * orders them, with the words the admin user editor and the user's own
 * Settings > Email show. An admin sets it for somebody else, so `adminLabel` has
 * no "me". A label says when Istota asks: "approve all mail" read as letting it
 * all through.
 */
export const OUTBOUND_POLICIES = ['off', 'outside_threads', 'untrusted', 'all'] as const;

export type OutboundPolicy = (typeof OUTBOUND_POLICIES)[number];

export const POLICY_RANK: Record<OutboundPolicy, number> = {
  off: 0,
  outside_threads: 1,
  untrusted: 2,
  all: 3,
};

export const OUTBOUND_POLICY_TEXT: Record<
  OutboundPolicy,
  { label: string; adminLabel: string; description: string }
> = {
  off: {
    label: 'Never ask me',
    adminLabel: 'Never ask',
    description: 'All mail goes out at once, to anyone.',
  },
  outside_threads: {
    label: "Ask me, except for people I trust and threads I'm part of",
    adminLabel: 'Ask first, except for trusted people and threads the user is part of',
    description: 'Threads you started or approved',
  },
  untrusted: {
    label: 'Ask me, except for people I trust',
    adminLabel: 'Ask first, except for trusted people',
    description: 'Only mail to your trusted list goes out at once.',
  },
  all: {
    label: 'Ask me before every mail',
    adminLabel: 'Ask first for every mail',
    description: 'Trusted people included.',
  },
};

export function isOutboundPolicy(value: string): value is OutboundPolicy {
  return (OUTBOUND_POLICIES as readonly string[]).includes(value);
}

/** A level's label, or the stored text itself for a value the table does not know. */
export function policyLabel(value: string): string {
  return isOutboundPolicy(value) ? OUTBOUND_POLICY_TEXT[value].label : value;
}

/** The same for the admin user editor. */
export function adminPolicyLabel(value: string): string {
  return isOutboundPolicy(value) ? OUTBOUND_POLICY_TEXT[value].adminLabel : value;
}

/**
 * A level's description. For `outside_threads` it says when a thread lapses,
 * from `[email] thread_grant_idle_days`; `0` never lapses, and with no number
 * known nothing is said.
 */
export function policyDescription(value: OutboundPolicy, idleDays?: number | null): string {
  const text = OUTBOUND_POLICY_TEXT[value].description;
  if (value !== 'outside_threads') return text;
  if (idleDays == null || idleDays <= 0) return `${text}.`;
  const days = idleDays === 1 ? '1 day' : `${idleDays} days`;
  return `${text}, for ${days} after Istota's last mail.`;
}

/** The level that applies to a stored value: unset or unknown takes the default, raised to the floor. */
export function resolvePolicy(stored: string, fallback: string, floor: string): OutboundPolicy {
  const least = isOutboundPolicy(floor) ? floor : 'untrusted';
  const value = isOutboundPolicy(stored) ? stored : isOutboundPolicy(fallback) ? fallback : least;
  return belowFloor(value, least) ? least : value;
}

/** Whether `value` would loosen `floor`; `''` and unknown values never do. */
export function belowFloor(value: string, floor: string): boolean {
  if (!isOutboundPolicy(value) || !isOutboundPolicy(floor)) return false;
  return POLICY_RANK[value] < POLICY_RANK[floor];
}
