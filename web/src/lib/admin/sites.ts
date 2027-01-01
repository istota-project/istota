/** The words Admin > Network access has for allowed and blocked sites. */
import type { NetworkPerson, SiteRule, SiteRuleKind } from '$lib/api';
import type { BadgeVariant, KebabItem } from '@minot/ui';

/** What the form for a rule opens with. `user_id` is empty for everyone. */
export interface SiteRuleDraft {
  host: string;
  rule: SiteRuleKind;
  user_id: string;
}

type Who = NetworkPerson | null;

export const RULE: Record<SiteRuleKind, { label: string; done: string; variant: BadgeVariant }> = {
  allow: { label: 'Allow', done: 'Allowed', variant: 'success' },
  block: { label: 'Block', done: 'Blocked', variant: 'danger' },
};

export const EVERYONE = 'Everyone';

/** An allow is for one user's chats alone, a block for all that runs for them. */
const scope = (rule: SiteRuleKind, user: Who) => {
  if (!user) return 'everyone';
  return rule === 'allow' ? `${user.display_name}'s chats` : user.display_name;
};

/** What the rule does, for the dialog that sets it. */
export function effectOf(rule: SiteRuleKind, user: Who): string {
  const name = user?.display_name;
  if (rule === 'block')
    return (
      `${name ? `${name}'s tasks` : 'Tasks'} are refused this site and its subdomains, in ` +
      'programs, WebFetch, the browser and skill commands.'
    );
  return name
    ? `Programs in ${name}'s own chats can send anything to this site. Web addresses on it are ` +
        'no longer checked there, except for coded private data.'
    : "Programs in everyone's chats and full-access jobs can send anything to this site. Web " +
        'addresses on it are no longer checked, except for coded private data.';
}

/** Who reads the note beside the admins. */
export function noteReaders(rule: SiteRuleKind, user: Who): string {
  if (rule === 'block')
    return user
      ? `${user.display_name} sees it if this denies a request of theirs.`
      : 'Users see it if this denies a request of theirs.';
  return user ? `${user.display_name} sees it.` : 'Only admins see it.';
}

/** A rule by its host and whom it is for, as a menu or a notice names it. */
export const named = ({ host, rule, user }: Pick<SiteRule, 'host' | 'rule' | 'user'>) =>
  `${host}, ${RULE[rule].done.toLowerCase()} for ${scope(rule, user)}`;

export const added = (host: string, rule: SiteRuleKind, user: Who) =>
  `${host} ${RULE[rule].done.toLowerCase()} for ${scope(rule, user)}.`;

export const removed = ({ host, rule, user }: SiteRule) =>
  `${host} is no longer ${RULE[rule].done.toLowerCase()} for ${scope(rule, user)}.`;

/** Whether a rule for `entry` takes in `host`. A block has the names below its own too. */
const reaches = (rule: SiteRuleKind, entry: string, host: string) =>
  host === entry || (rule === 'block' && host.endsWith(`.${entry}`));

/** Whether `other` goes on doing for `site` what `site` does. */
function covers(other: SiteRule, site: SiteRule): boolean {
  if (other === site || other.rule !== site.rule || other.blocked_by) return false;
  if (site.user && other.user && other.user.user_id !== site.user.user_id) return false;
  if (other.host === site.host) return other.user?.user_id !== site.user?.user_id;
  return reaches(site.rule, other.host, site.host);
}

export function list(names: string[]): string {
  if (names.length > 2) return `${names.length} users`;
  return names.join(' and ');
}

/** The site a task contacted. An address, or a port of its own, can be blocked alone. */
export interface Site {
  host: string;
  allowable: boolean;
}

const ALLOWED_LABEL = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/;
const BLOCKED_LABEL = /^[a-z0-9_-]{1,63}$/;
const IPV4 = /^\d+\.\d+\.\d+\.\d+$/;

/** The site in a destination of the traffic, or null for a recipient and a row with a note. */
export function siteOf(destination: string | undefined, paths: string[]): Site | null {
  if (!destination || /[\s@/\\?#%*]/.test(destination)) return null;
  if (paths.every((path) => path === 'mail' || path === 'share')) return null;
  // Only an IPv6 address on the usual port has colons and no brackets.
  const bare = destination.split(':').length > 2 && !destination.startsWith('[');
  let url: URL;
  try {
    url = new URL(`https://${bare ? `[${destination}]` : destination}`);
  } catch {
    return null;
  }
  const host = url.hostname.replace(/^\[|\]$|\.$/g, '');
  if (host.includes(':') || IPV4.test(host)) return { host, allowable: false };
  const labels = host.split('.');
  if (labels.length < 2 || !labels.every((label) => BLOCKED_LABEL.test(label))) return null;
  return { host, allowable: !url.port && labels.every((label) => ALLOWED_LABEL.test(label)) };
}

/** What stands over a site. No `users` is everyone. */
export interface Standing {
  rule: SiteRuleKind;
  users: NetworkPerson[];
  /** The rules behind it, where one is for a name above this one. */
  title?: string;
}

/** The rules that hold for a site now, as the server reads them. */
export function rulesOn(site: Site | null, sites: SiteRule[]): Standing[] {
  if (!site) return [];
  return (['allow', 'block'] as const).flatMap((rule) => {
    if (rule === 'allow' && !site.allowable) return [];
    const found = sites.filter(
      (other) => other.rule === rule && !other.blocked_by && reaches(rule, other.host, site.host),
    );
    if (!found.length) return [];
    const everyone = found.filter((other) => !other.user);
    const shown = everyone.length ? everyone : found;
    const users = new Map(shown.flatMap(({ user }) => (user ? [[user.user_id, user]] : [])));
    const above = shown.some((other) => other.host !== site.host);
    return {
      rule,
      users: [...users.values()],
      ...(above && { title: shown.map(named).join('; ') }),
    };
  });
}

/** What a menu offers for a site: to open the form, and nothing that stands for everyone. */
export function ruleItems(
  site: Site | null,
  sites: SiteRule[],
  open: (draft: SiteRuleDraft) => void,
): KebabItem[] {
  if (!site) return [];
  const standing = rulesOn(site, sites).filter(({ users }) => !users.length);
  return (['allow', 'block'] as const)
    .filter((rule) => rule === 'block' || site.allowable)
    .filter((rule) => !standing.some((other) => other.rule === rule))
    .map((rule) => ({
      label: `${RULE[rule].label} site…`,
      onSelect: () => open({ host: site.host, rule, user_id: '' }),
    }));
}

/** What happens once `site` is removed from `sites`. */
export function removal(site: SiteRule, sites: SiteRule[]): string {
  const { rule, user } = site;
  if (rule === 'allow' && site.blocked_by)
    return `It will not come back when ${site.blocked_by} is no longer blocked.`;
  const rest = sites.filter((other) => covers(other, site));
  const stays = `It stays ${RULE[rule].done.toLowerCase()} for`;
  if (rest.some((other) => !other.user)) return `${stays} everyone.`;
  const names = [...new Set(rest.map((other) => other.user!.display_name))];
  if (user && names.length) return `${stays} ${user.display_name}.`;
  const then =
    rule === 'block'
      ? `${user ? `${user.display_name}'s tasks` : 'Tasks'} can reach it again from the next ` +
        'one on, where they are allowed to.'
      : user
        ? `Programs in ${user.display_name}'s chats cannot reach it from the next message on.`
        : 'Programs in chats and full-access jobs cannot reach it from the next task on.';
  return names.length ? `${then} ${stays} ${list(names)}.` : then;
}
