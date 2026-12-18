/**
 * The outbound approval levels, weakest first, as `mail/outbound_policy.py`
 * orders them, with the words the admin user editor and the user's own
 * Preferences card both show. One table, so the two never word a level apart.
 */
export const OUTBOUND_POLICIES = ['off', 'outside_threads', 'untrusted', 'all'] as const;

export type OutboundPolicy = (typeof OUTBOUND_POLICIES)[number];

export const POLICY_RANK: Record<OutboundPolicy, number> = {
  off: 0,
  outside_threads: 1,
  untrusted: 2,
  all: 3,
};

export const OUTBOUND_POLICY_TEXT: Record<OutboundPolicy, { label: string; description: string }> =
  {
    off: {
      label: "Don't approve outgoing mail",
      description:
        'Istota sends mail to anyone without asking you first, including replies that agree to a time, a price or a commitment.',
    },
    outside_threads: {
      label: "Approve mail to untrusted recipients, except on threads I'm part of",
      description:
        'Mail to people on your trusted list goes out at once, and so does mail on a thread you are part of: one you started, a held mail you approved, or one where you said yes to someone new. Anything else waits for you. On a thread, Istota can agree to a time, a price or a commitment without asking you first.',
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

/**
 * A level's description. For `outside_threads` it says how long a thread stays
 * open, from `[email] thread_grant_idle_days` (`0` never lapses); with no
 * number known the sentence is left out rather than guessed.
 */
export function policyDescription(value: OutboundPolicy, idleDays?: number | null): string {
  const text = OUTBOUND_POLICY_TEXT[value].description;
  if (value !== 'outside_threads' || idleDays == null || idleDays < 0) return text;
  if (idleDays === 0) return `${text} A thread never goes back to approval on its own.`;
  const days = idleDays === 1 ? '1 day' : `${idleDays} days`;
  return `${text} A thread goes back to approval after ${days} with no mail from Istota to that person.`;
}

/** Whether `value` would loosen `floor`; `''` and unknown values never do. */
export function belowFloor(value: string, floor: string): boolean {
  if (!isOutboundPolicy(value) || !isOutboundPolicy(floor)) return false;
  return POLICY_RANK[value] < POLICY_RANK[floor];
}
