/**
 * What a scheduled job's state and access look like, for the admin pane, the user's
 * own Scheduled jobs page and the network access card: one mapping, so the three
 * cannot disagree on a word or a colour.
 */
export type JobState = 'running' | 'disabled' | 'suspended';

export const STATE_LABEL = {
  running: 'Running',
  disabled: 'Disabled',
  suspended: 'Suspended',
} as const;

export const STATE_VARIANT = {
  running: 'success',
  disabled: 'neutral',
  suspended: 'warn',
} as const;

const ACCESS = {
  open: { label: 'Full access', variant: 'warn' },
  public: { label: 'Public', variant: 'info' },
  limited: { label: 'Limited', variant: 'neutral' },
} as const;

const OPERATOR_DEFAULT = "Your operator's default, with no approval for this job";

/** The badge names what the job runs with; where that is the operator's default
 *  rather than an approval, only the tooltip says so, and the card's caption. */
export function accessBadge(subject: {
  state: keyof typeof ACCESS;
  by_default: 'open' | 'public' | null;
}): { label: string; variant: (typeof ACCESS)[keyof typeof ACCESS]['variant']; title?: string } {
  if (subject.by_default) return { ...ACCESS[subject.by_default], title: OPERATOR_DEFAULT };
  return ACCESS[subject.state];
}

/** Each reaches past anything a host list bounds: the browser and the devbox send
 *  wherever a page or a command says. */
export const UNBOUNDED_SKILLS: ReadonlySet<string> = new Set(['browse', 'devbox']);

/** The two requests that raise a job's reach rather than name a host or a skill. */
export const ACCESS_REQUESTS: ReadonlySet<string> = new Set(['open', 'public']);

/** How a request that is not a host or a skill reads in a sentence. */
export const ACCESS_NAME: Record<string, string> = {
  public: 'Public access',
  open: 'Full access',
  mail: 'Sending mail under your setting',
};

/** A request as it reads to the owner: an access in words, anything else as written. */
export function entryLabel(entry: string): string {
  return ACCESS_NAME[entry] ?? entry;
}

/** The skill a `skill:<name>` request names, or null for anything else. */
export function skillOf(entry: string): string | null {
  return entry.startsWith('skill:') ? entry.slice('skill:'.length) : null;
}
