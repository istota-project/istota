import type { FeedMailAccount, FeedSource, FeedSourcesResponse, GmailAccess } from '$lib/api';

/** What the Mail card of the Feeds settings says about each kind of source. */

export type SourceKind = FeedSource['kind'];

/** Where the user can put something right. `path` is below the app's base. */
export interface Fix {
  label: string;
  path: string;
}

export interface Problem {
  text: string;
  fix?: Fix;
}

interface KindWords {
  /** Over the sources of this kind. */
  heading: string;
  /** In the + Add menu. */
  add: string;
  /** In the dialogs: "Edit label", "Remove address". */
  noun: string;
  /** What this kind is for, in one line, where there is no source yet. */
  about: string;
  /** What becomes of the mail itself when the source is removed here. */
  onRemove: string;
  /** What becomes of a sender's later mail when its feed is removed. */
  onRemoveFeed: string;
}

export const KINDS: SourceKind[] = ['gmail', 'alias', 'imap'];

export const KIND: Record<SourceKind, KindWords> = {
  gmail: {
    heading: 'Gmail labels',
    add: 'Gmail label',
    noun: 'label',
    about: 'Mail you put under a label of its own. A Gmail filter can do that.',
    onRemove: 'The mail stays in Gmail.',
    onRemoveFeed: 'It still arrives in Gmail.',
  },
  alias: {
    heading: 'Addresses',
    add: 'Email address',
    noun: 'address',
    about: 'A new address from Istota, to subscribe with in place of your own.',
    onRemove: 'Its addresses are turned off for good, and mail to them is thrown away.',
    onRemoveFeed: 'It is thrown away.',
  },
  imap: {
    heading: 'Mail account folders',
    add: 'Mail account folder',
    noun: 'folder',
    about: 'Mail that a rule in your mail account puts in a folder of its own.',
    onRemove: 'The mail stays in the mail account.',
    onRemoveFeed: 'It still arrives in the mail account.',
  },
};

const ACCOUNTS: Fix = { label: 'Mail accounts', path: '/settings/email' };

const GMAIL: Record<Exclude<GmailAccess, 'ok'>, Problem> = {
  not_connected: {
    text: 'Google is not connected.',
    fix: { label: 'Connect Google', path: '/settings/connections' },
  },
  access_not_granted: {
    text: 'Google is connected, but not with access to Gmail.',
    fix: { label: 'Allow Gmail', path: '/settings/connections' },
  },
  reconnect_needed: {
    text: 'Google no longer accepts the connection.',
    fix: { label: 'Reconnect Google', path: '/settings/connections' },
  },
};

// A source keeps the reason of its last poll after the access itself is right again.
const ACCESS_REASONS: Record<SourceKind, string[]> = {
  gmail: Object.keys(GMAIL),
  alias: [],
  imap: ['mail_accounts_disabled', 'account_not_found', 'password_missing'],
};

/** What keeps all sources of a kind from being read, or null. */
export function kindProblem(kind: SourceKind, page: FeedSourcesResponse): Problem | null {
  if (kind === 'gmail') return page.access === 'ok' ? null : GMAIL[page.access];
  if (kind === 'alias')
    return page.aliases === 'ok'
      ? null
      : {
          text: 'Addresses for mail are turned off on this server. An administrator can turn them on in Admin, Configuration, Email.',
        };
  return page.folders === 'ok'
    ? null
    : {
        text: 'Connected mail accounts are turned off on this server. An administrator can turn them on in Admin, Configuration.',
      };
}

/** What is missing before one of this kind can be added, or null. */
export function addProblem(kind: SourceKind, page: FeedSourcesResponse): Problem | null {
  const whole = kindProblem(kind, page);
  if (whole || kind !== 'imap') return whole;
  const accounts = page.mail_accounts;
  if (accounts.some((account) => account.available)) return null;
  if (accounts.length) return { text: accounts[0].reason, fix: ACCOUNTS };
  return {
    text: 'No mail account is connected.',
    fix: { ...ACCOUNTS, label: 'Connect an account' },
  };
}

/** What keeps this one folder from being read, by what is on record of its account. */
function folderProblem(source: FeedSource, accounts: FeedMailAccount[]): Problem | null {
  if (!source.account)
    return {
      text: 'The mail account of this folder was removed, so nothing new is read. Add the folder again under another account, or remove it here.',
    };
  const account = accounts.find((a) => a.id === source.account?.id);
  if (!account)
    return {
      text: 'This mail account is turned off, so nothing new is read.',
      fix: ACCOUNTS,
    };
  return account.available ? null : { text: account.reason, fix: ACCOUNTS };
}

/** Whether a read would do nothing until the user has put something right. */
export function isBlocked(source: FeedSource, page: FeedSourcesResponse): boolean {
  if (kindProblem(source.kind, page)) return true;
  return source.kind === 'imap' && !!folderProblem(source, page.mail_accounts);
}

/** The source's own problem. One of its whole kind is said once, above them all. */
export function sourceProblem(source: FeedSource, page: FeedSourcesResponse): Problem | null {
  if (source.kind === 'imap' && page.folders === 'ok') {
    const problem = folderProblem(source, page.mail_accounts);
    if (problem) return problem;
  }
  const reason = source.last_error_reason ?? '';
  if (!source.last_error || ACCESS_REASONS[source.kind].includes(reason)) return null;
  if (reason === 'label_not_found')
    return {
      text: `${source.last_error} If you deleted it, remove it here too, or make it again in Gmail.`,
    };
  if (reason === 'folder_not_found')
    return {
      text: `${source.last_error} If it was renamed, add it again under its new name and remove this one.`,
    };
  return { text: source.last_error };
}

function count(n: number, one: string, many: string): string {
  return `${n} ${n === 1 ? one : many}`;
}

export function heldText(n: number): string {
  return count(n, 'held mail', 'held mails');
}

export function intervalText(minutes: number): string {
  const [n, unit] =
    minutes % 1440 === 0
      ? [minutes / 1440, 'day']
      : minutes % 60 === 0
        ? [minutes / 60, 'hour']
        : [minutes, 'minute'];
  return n === 1 ? `Every ${unit}` : `Every ${n} ${unit}s`;
}

export function groupingText(source: FeedSource): string {
  return source.group_by === 'label' ? `One for the ${KIND[source.kind].noun}` : 'One per sender';
}

/** What of the source's mail became no post, or ''. */
export function leftOutText(source: FeedSource): string {
  const { transactional, auth, unreadable } = source.skipped;
  const parts: string[] = [];
  // An address holds these for the user instead, and `held` counts them.
  if (source.kind !== 'alias') {
    if (transactional) parts.push(count(transactional, 'receipt', 'receipts'));
    if (auth) parts.push(count(auth, 'sign-in mail', 'sign-in mails'));
  }
  if (unreadable) parts.push(`${unreadable} unreadable`);
  return parts.join(', ');
}
