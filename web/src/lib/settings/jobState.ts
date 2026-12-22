/**
 * What a scheduled job's state and access look like, for the admin pane, the user's
 * own Scheduled jobs page and the network access card: one mapping, so the three
 * cannot disagree on a word or a colour.
 */
export type JobState = 'running' | 'disabled' | 'suspended' | 'unreadable';

export const STATE_LABEL = {
  running: 'Running',
  disabled: 'Disabled',
  suspended: 'Suspended',
  unreadable: 'Not running',
} as const;

export const STATE_VARIANT = {
  running: 'success',
  disabled: 'neutral',
  suspended: 'warn',
  unreadable: 'warn',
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

/** The stored credential a `credential:<name>` request names, or null for anything else. */
export function credentialOf(entry: string): string | null {
  return entry.startsWith('credential:') ? entry.slice('credential:'.length) : null;
}

/** What a request asks for: a reach (or mail) in words, a stored credential or a skill by
 *  name, or a host. */
export type EntryKind = 'access' | 'credential' | 'skill' | 'host';

export function entryKind(entry: string): EntryKind {
  if (entry in ACCESS_NAME) return 'access';
  if (credentialOf(entry) !== null) return 'credential';
  if (skillOf(entry) !== null) return 'skill';
  return 'host';
}

/** The words `RequestEntry` draws, English unless the approval page passes its own. */
export interface EntryLabels {
  open: string;
  public: string;
  mail: string;
  skill: string;
  host: string;
  /** Absent on the approval page, which never offers one. */
  credential?: string;
}

export const ENTRY_LABELS: EntryLabels = {
  open: ACCESS_NAME.open,
  public: ACCESS_NAME.public,
  mail: ACCESS_NAME.mail,
  skill: 'Skill',
  host: 'Host',
  credential: 'Credential',
};

/** A requested reach is the highest-stakes entry, so it carries the strongest tone. */
export const ACCESS_REQUEST_VARIANT: Record<string, 'danger' | 'warn'> = {
  open: 'danger',
  public: 'warn',
  mail: 'warn',
};

const KIND_ORDER: Record<EntryKind, number> = {
  access: 0,
  credential: 1,
  skill: 2,
  host: 3,
};

/** Requests in the order every list shows them: a reach, then credentials, skills and hosts,
 *  each kind keeping the order it came in. */
export function orderEntries<T>(items: readonly T[], entryOf: (item: T) => string): T[] {
  return items
    .map((item, index) => ({ item, index, rank: KIND_ORDER[entryKind(entryOf(item))] }))
    .sort((a, b) => a.rank - b.rank || a.index - b.index)
    .map((ranked) => ranked.item);
}

/** A request in a sentence: a reach in words, `the browse skill`, a host as written. */
export function entryWords(entry: string): string {
  const skill = skillOf(entry);
  if (skill !== null) return `the ${skill} skill`;
  const credential = credentialOf(entry);
  if (credential !== null) return `the ${credential} credential`;
  return entryLabel(entry);
}
