/**
 * The outbound approval levels, weakest first, as `mail/outbound_policy.py`
 * orders them, with the words the admin user editor and the user's own
 * Preferences card both show. One table, so the two never word a level apart.
 */
export const OUTBOUND_POLICIES = ['off', 'untrusted', 'all'] as const;

export type OutboundPolicy = (typeof OUTBOUND_POLICIES)[number];

export const POLICY_RANK: Record<OutboundPolicy, number> = { off: 0, untrusted: 1, all: 2 };

export const OUTBOUND_POLICY_TEXT: Record<OutboundPolicy, { label: string; description: string }> =
  {
    off: {
      label: "Don't approve outgoing mail",
      description:
        'Istota sends mail to anyone without asking you first, including replies that agree to a time, a price or a commitment.',
    },
    untrusted: {
      label: 'Approve mail to untrusted recipients',
      description:
        'Mail to people on your trusted list goes out at once. Anything else waits for you to approve it.',
    },
    all: {
      label: 'Approve all outgoing mail',
      description: 'Every mail to someone other than you waits for you to approve it.',
    },
  };

export function isOutboundPolicy(value: string): value is OutboundPolicy {
  return (OUTBOUND_POLICIES as readonly string[]).includes(value);
}

/** A level's label, or the stored text itself for a value the table does not know. */
export function policyLabel(value: string): string {
  return isOutboundPolicy(value) ? OUTBOUND_POLICY_TEXT[value].label : value;
}

/** Whether `value` would loosen `floor`; `''` and unknown values never do. */
export function belowFloor(value: string, floor: string): boolean {
  if (!isOutboundPolicy(value) || !isOutboundPolicy(floor)) return false;
  return POLICY_RANK[value] < POLICY_RANK[floor];
}
