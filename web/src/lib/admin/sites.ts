/** The words Admin > Network access has for allowed and blocked sites. */
import type { NetworkPerson, SiteRule, SiteRuleKind } from '$lib/api';

/** What the form for a rule opens with. `user_id` is empty for everyone. */
export interface SiteRuleDraft {
  host: string;
  rule: SiteRuleKind;
  user_id: string;
}

type Who = NetworkPerson | null;

export const RULE: Record<SiteRuleKind, { label: string; done: string }> = {
  allow: { label: 'Allow', done: 'Allowed' },
  block: { label: 'Block', done: 'Blocked' },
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

/** Whether `other` goes on doing for `site` what `site` does. */
function covers(other: SiteRule, site: SiteRule): boolean {
  if (other === site || other.rule !== site.rule || other.blocked_by) return false;
  if (site.user && other.user && other.user.user_id !== site.user.user_id) return false;
  if (other.host === site.host) return other.user?.user_id !== site.user?.user_id;
  // A block takes in the names below its own, an allow does not.
  return site.rule === 'block' && site.host.endsWith(`.${other.host}`);
}

function list(names: string[]): string {
  if (names.length > 2) return `${names.length} users`;
  return names.join(' and ');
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
