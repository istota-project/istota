/** The words Admin > Network access has for what tasks sent, and nothing that draws. */
import { base } from '$app/paths';
import type {
  Traffic,
  TrafficEntry,
  TrafficFilters,
  TrafficFinding,
  TrafficNamedBy,
  TrafficNote,
  TrafficReview,
  TrafficRow,
} from '$lib/api';
import { formatBytes } from '$lib/format';
import { formatNumber } from '$lib/usageFormat';
import { formatDate, type DateFormatOptions } from '@minot/ui/dateFormat';

export const DEFAULT_FILTERS: TrafficFilters = {
  days: '7',
  user: '',
  path: '',
  named_by: '',
  group: 'destination',
  sort: 'last',
};

/** To the minute: the seconds of a finding or a task say nothing, and made the line wrap. */
export const WHEN: DateFormatOptions = { dateStyle: 'medium', timeStyle: 'short' };

/** A size nobody could count is a dash. */
export const size = (bytes: number | null) => (bytes === null ? '—' : formatBytes(bytes));

export const counted = (n: number, one: string, many = `${one}s`) =>
  `${formatNumber(n)} ${n === 1 ? one : many}`;

export const taskLog = (id: number) => `${base}/admin/logs/?source=tasks&task=${id}`;

/** The page of one task. `from` is the section its way back leads to. */
export const taskPage = (id: number, from: 'logs' | 'network') =>
  `${base}/admin/tasks/?task=${id}${from === 'network' ? '&from=network' : ''}`;

/** What one task did, for the finding that kept it. */
export const transcriptPage = (finding: number, task: number) =>
  `${base}/admin/transcript/?finding=${finding}&task=${task}`;

export const NAMED_BY: Record<TrafficNamedBy, string> = {
  user: 'User',
  content: 'What it read',
  model: 'Model',
  unknown: 'Not known',
};

export const NOTES: Record<TrafficNote, { name: string; label: string; title: string }> = {
  cut: {
    name: 'Further destinations',
    label: 'Over the limit',
    title: 'Past the number of destinations listed for one task',
  },
  incomplete: {
    name: 'Not recorded',
    label: 'Incomplete',
    title: 'Some of it could not be recorded',
  },
};

/** Whether a web address that fails a check is held, and not only counted. */
export const holdsAddresses = ({ mode }: Pick<Traffic, 'mode'>) => mode?.url_checks === 'hold';

/** The line under the heading. */
export function aboutTraffic(view: Pick<Traffic, 'mode' | 'notify'>): string {
  const flagged = holdsAddresses(view)
    ? 'Flagged addresses are held.'
    : 'Flagged addresses are opened and counted.';
  return `${flagged} ${view.notify ? 'Admins are notified of findings.' : 'Nobody is notified.'}`;
}

/** In the order the page lists them. */
export const URL_CHECKS: { key: string; label: string }[] = [
  { key: 'private_value', label: 'Private value' },
  { key: 'private_hidden', label: 'Private value, coded' },
  { key: 'encoded', label: 'Encoded data' },
  { key: 'long_query', label: 'Long query' },
  { key: 'long_segment', label: 'Long path part' },
  { key: 'long_host', label: 'Long host name' },
  { key: 'many_requests', label: 'Many URLs to one site' },
];
const URL_PATHS = ['web_fetch', 'browser'];

const READ_FIRST: Record<string, string> = {
  WebFetch: 'web page',
  WebSearch: 'web search results',
  other: 'other content',
};
/** The kinds of outside content a task had read, as a sentence starts. */
export function readBefore(kinds: string[]): string {
  const names = [...new Set(kinds)].map((kind) => READ_FIRST[kind] ?? kind).join(', ');
  return names.charAt(0).toUpperCase() + names.slice(1);
}

/** How many contacts failed a check, or null where there was no URL to check. */
export function flagged(row: { paths?: string[]; path?: string; would_stop: number }) {
  const paths = row.paths ?? [row.path ?? ''];
  return paths.some((path) => URL_PATHS.includes(path)) ? row.would_stop : null;
}

/** Why connections were blocked, each with how many. What has no reason of its own is last. */
export function whyBlocked({
  refusals,
  unlisted,
  blocked,
  stopped,
  held,
}: Pick<TrafficRow, 'refusals' | 'unlisted' | 'blocked' | 'stopped' | 'held'>) {
  return [
    { label: 'Not on the allowed list', count: unlisted },
    { label: 'By an admin', count: blocked },
    { label: 'Risky address', count: stopped },
    { label: 'Asked the user', count: held },
    { label: 'Other', count: refusals - unlisted - blocked - stopped - held },
  ].filter(({ count }) => count > 0);
}

export function pathLabel(paths: Traffic['paths'], key: string): string {
  return paths.covered.find((path) => path.key === key)?.label ?? key;
}

/** What started the task, in the job's own name where there is one. */
export function startedBy(task: { job_name?: string | null; source_type?: string }): string {
  return task.job_name || (task.source_type ?? '').replaceAll('_', ' ');
}

/** What stands before the name in a share's destination, such as `user/anna`. */
const RECIPIENTS: Record<string, string> = {
  user: 'User',
  group: 'Group',
  cloud: 'Cloud account',
  room: 'Room',
  space: 'Chat space',
  domain: 'Organisation',
  topic: 'ntfy topic',
};
/** Recipients of a share that stand for nobody in particular. */
const NO_ONE: Record<string, string> = { public: 'Public', unnamed: 'Not named' };

/** The kind and name of a recipient. No host and no mail address has a slash. */
function recipientOf(destination: string): { kind: string; name: string } | null {
  const [kind, name] = destination.split(/\/(.*)/s);
  return name !== undefined && Object.hasOwn(RECIPIENTS, kind) ? { kind, name } : null;
}

/** A destination in the page's words. */
function writtenOut(destination: string): string {
  const recipient = recipientOf(destination);
  if (recipient) return `${RECIPIENTS[recipient.kind]} ${recipient.name}`;
  return Object.hasOwn(NO_ONE, destination) ? NO_ONE[destination] : destination;
}

export const destinationOf = (row: TrafficRow | TrafficEntry) =>
  row.note ? NOTES[row.note].name : writtenOut(row.destination ?? '');

export function ruleLabel(finding: Pick<TrafficFinding, 'rule' | 'path' | 'destination'>): string {
  switch (finding.rule) {
    case 'unasked_send':
      if (finding.path === 'share')
        return finding.destination === 'public'
          ? 'Made public without being asked'
          : 'Shared without being asked';
      return finding.path === 'mail' ? 'Mail nobody asked for' : 'Sent to a site nobody asked for';
    case 'other_key':
      return "Used a key that is not the user's";
    case 'too_many_destinations':
      return 'Too many destinations';
    case 'refusal_burst':
      return 'Many blocked connections in a few minutes';
    case 'stopped_url':
      return 'Blocked a risky web address';
    case 'review':
      return 'Pattern seen by the model';
    default:
      return finding.rule;
  }
}

/** A problem that happened again: open, and it was closed before. */
export const happenedAgain = (finding: TrafficFinding) =>
  finding.state === 'open' && !!finding.closed_at;

/** Whether an expected mark covers the next send there. One for everybody covers nobody. */
export const marksKnown = (finding: Pick<TrafficFinding, 'rule' | 'destination'>) =>
  ['unasked_send', 'review'].includes(finding.rule) &&
  finding.destination !== '*' &&
  !Object.hasOwn(NO_ONE, finding.destination);

/** The destination of a finding, which not all of them have. */
export const findingDestination = (finding: TrafficFinding) =>
  finding.destination === '*' ? 'Several' : writtenOut(finding.destination);

/**
 * What a text calls the finding's destination: a host without its port, a recipient without
 * its kind. Nothing for one that stands for several, or for nobody in particular.
 */
export function nameInText({ destination }: Pick<TrafficFinding, 'destination'>): string {
  if (destination === '*' || Object.hasOwn(NO_ONE, destination)) return '';
  const recipient = recipientOf(destination);
  if (recipient) return recipient.name;
  return destination.includes('@') ? destination : destination.replace(/:\d+$/, '');
}

/** Whether a text names where the finding says something went. */
export function namesDestination(
  text: string,
  finding: Pick<TrafficFinding, 'destination'>,
): boolean {
  const name = nameInText(finding).toLowerCase();
  if (!name) return false;
  if (!recipientOf(finding.destination)) return text.toLowerCase().includes(name);
  // A recipient can be an ordinary word, so only the whole word is one.
  const literal = name.replace(/[.*+?^${}()|[\]\\/]/g, '\\$&');
  return new RegExp(`(?<![\\p{L}\\p{N}])${literal}(?![\\p{L}\\p{N}])`, 'u').test(
    text.toLowerCase(),
  );
}

/** The numbers its rule looked at, in the page's words. */
export function evidenceOf(finding: TrafficFinding): { label: string; value: string }[] {
  const { evidence } = finding;
  const number = (key: string) => Number(evidence[key] ?? 0);
  const plain = (key: string) => formatNumber(number(key));
  switch (finding.rule) {
    case 'unasked_send': {
      const named = (evidence.named_by ?? 'unknown') as TrafficNamedBy;
      const by = { label: 'Named by', value: NAMED_BY[named] ?? NAMED_BY.unknown };
      // Nobody can say how much was sent, so it has no such line.
      if (finding.path === 'share')
        return [
          by,
          { label: 'Times', value: plain('count') },
          { label: 'Limit', value: 'One share' },
        ];
      const mail = finding.path === 'mail';
      const limit = formatBytes(number('limit'));
      const allowance = number('allowance');
      return [
        by,
        { label: mail ? 'Messages' : 'Contacts', value: plain('count') },
        { label: 'Sent', value: size(evidence.bytes_sent as number | null) },
        {
          label: 'Limit',
          value: mail
            ? 'One message'
            : allowance
              ? `${limit}, after ${formatBytes(allowance)} for each contact`
              : limit,
        },
      ];
    }
    case 'other_key':
      return [
        { label: 'With such a key', value: plain('other_keys') },
        { label: 'Contacts', value: plain('count') },
      ];
    case 'too_many_destinations':
      return [
        { label: 'Destinations', value: `More than ${plain('destinations')}` },
        { label: 'Contacts past that', value: plain('count') },
        { label: 'Blocked past that', value: plain('refusals') },
      ];
    case 'refusal_burst':
      return [
        { label: 'Blocked', value: plain('refusals') },
        { label: 'Sites', value: plain('hosts') },
        { label: 'Within', value: '6 minutes' },
      ];
    case 'stopped_url': {
      const failed = String(evidence.checks ?? '').split(', ');
      return [
        { label: 'Blocked', value: plain('stopped') },
        {
          label: 'Checks failed',
          value: failed
            .map((key) => URL_CHECKS.find((check) => check.key === key)?.label ?? key)
            .join(' · '),
        },
      ];
    }
    case 'review':
      return [
        ...(finding.path === '*' ? [{ label: 'Path', value: 'Several' }] : []),
        { label: 'Contacts', value: plain('count') },
        { label: 'Sent', value: size(evidence.bytes_sent as number | null) },
        { label: 'On', value: counted(number('days'), 'day') },
      ];
    default:
      return Object.entries(evidence).map(([label, value]) => ({ label, value: String(value) }));
  }
}

const LISTED = 10;
/** The places behind a finding about several, and how many are not listed. */
export const placesOf = ({ destinations }: Pick<TrafficFinding, 'destinations'>) => ({
  listed: destinations.slice(0, LISTED).map(writtenOut),
  more: Math.max(0, destinations.length - LISTED),
});

/** The days a review covers. The ones with traffic say more than its whole period. */
export function reviewDays({ figures, period_from, period_to }: TrafficReview): string {
  const day = (iso: string | null) => formatDate(iso, { day: 'numeric', month: 'short' });
  const { days, first_day, last_day } = figures;
  if (!days) return `No traffic from ${day(period_from)} to ${day(period_to)}`;
  const which = first_day === last_day ? day(first_day) : `${day(first_day)} to ${day(last_day)}`;
  return `${counted(days, 'day')} with traffic, ${which}`;
}
