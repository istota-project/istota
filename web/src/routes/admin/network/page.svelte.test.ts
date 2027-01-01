import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);
const identity = vi.hoisted(() => ({
  user: { username: 'carol', bot_name: 'Istota', is_admin: true },
  expireSession: vi.fn(),
}));
vi.mock('$lib/userContext', () => ({ getCurrentUser: () => identity }));
// The real store arms auto-dismiss timers that outlive the test.
const notices = vi.hoisted(() => ({ notifyError: vi.fn(), notifySuccess: vi.fn() }));
vi.mock('@minot/ui/stores/notices', () => notices);
import type { TrafficFinding } from '$lib/api';
import { formatDate } from '@minot/ui/dateFormat';
import Page from './+page.svelte';

const person = (user_id: string) => ({
  user_id,
  display_name: user_id[0].toUpperCase() + user_id.slice(1),
});
const pending = (over: Record<string, unknown> = {}) => ({
  id: 1,
  user: person('dave'),
  host: 'api.tasks.example',
  reason: 'Read <b>tasks</b>',
  created_via: 'chat',
  created_at: '2026-10-10T09:00:00Z',
  has_credential: false,
  earlier_denials: [],
  ...over,
});
const decision = (over: Record<string, unknown> = {}) => ({
  id: 9,
  user: person('erin'),
  host: 'files.example.org',
  reason: 'Share photos',
  created_via: 'web',
  created_at: '2026-10-01T09:00:00Z',
  status: 'denied',
  note: 'Use a shared folder',
  decided_by: person('alice'),
  decided_at: '2026-10-02T09:00:00Z',
  ...over,
});
const site = (over: Record<string, unknown> = {}) => ({
  host: 'library.example',
  rule: 'allow',
  user: person('erin'),
  note: '',
  set_by: person('alice'),
  set_at: '2026-10-03T09:00:00Z',
  blocked_by: null,
  ...over,
});
const view = (over: Record<string, unknown> = {}) => ({
  programs_limited: true,
  pending: [pending()],
  decided: [decision()],
  sites: [site()],
  users: [person('dave'), person('erin')],
  ...over,
});
const finding = (over: Record<string, unknown> = {}) => ({
  id: 41,
  rule: 'unasked_send',
  user: person('dave'),
  path: 'shell',
  destination: 'drop.example',
  task_ids: [812, 790],
  transcripts: [],
  hits: 2,
  evidence: {
    named_by: 'content',
    count: 2,
    bytes_sent: 1_348_000,
    allowance: 2048,
    limit: 4096,
  },
  state: 'open',
  reason: null,
  closed_by: null,
  closed_at: null,
  comment: null,
  destinations: [],
  first_seen: '2026-10-10T09:00:00Z',
  last_seen: '2026-10-11T09:00:00Z',
  ...over,
});
const counts = {
  count: 4,
  would_stop: 0,
  bytes_sent: 1500,
  bytes_received: 90,
  refusals: 0,
  blocked: 0,
  unlisted: 0,
  held: 0,
  stopped: 0,
  other_keys: 0,
  last_seen: '2026-10-11T09:00:00Z',
};
const entry = (over: Record<string, unknown> = {}) => ({
  ...counts,
  id: 71,
  task_id: 812,
  user: person('dave'),
  source_type: 'talk',
  job_name: null,
  path: 'web_fetch',
  destination: 'drop.example',
  note: null,
  named_by: 'content',
  read_first: ['email content'],
  ...over,
});
const row = (over: Record<string, unknown> = {}) => ({
  ...counts,
  id: 71,
  destination: 'drop.example',
  note: null,
  new: false,
  tasks: 1,
  destinations: 1,
  users: [person('dave')],
  paths: ['web_fetch'],
  named_by: ['content'],
  notes: [],
  composed: 1,
  checks: {},
  first_seen: '2026-10-11T08:00:00Z',
  entries: [entry()],
  entries_total: 1,
  ...over,
});
const review = (figures: Record<string, unknown> = {}, over: Record<string, unknown> = {}) => ({
  id: 60,
  state: 'done',
  failure: null,
  period_from: '2026-10-11T03:00:00Z',
  period_to: '2026-10-18T12:00:00Z',
  figures: {
    days: 5,
    first_day: '2026-10-12',
    last_day: '2026-10-17',
    tasks: 48,
    contacts: 1312,
    destinations: 64,
    bytes_sent: 1_348_000,
    refusals: 31,
    findings: 9,
    lines: { shown: 212, total: 212 },
    stopped: [],
    ...figures,
  },
  comments: 0,
  created_at: '2026-10-18T12:00:00Z',
  ...over,
});
const urlChecks = (over: Record<string, unknown> = {}) => ({
  count: 0,
  composed: 0,
  would_stop: 0,
  held: 0,
  stopped: 0,
  cleared: 0,
  checks: {},
  ...over,
});
const HOLDS = { url_checks: 'hold', classifier: false };
const traffic = (over: Record<string, unknown> = {}) => ({
  mode: { url_checks: 'record', classifier: false },
  notify: true,
  evidence_full: false,
  findings: [],
  review: false,
  reviews: [],
  users: [person('dave'), person('erin')],
  rows: [row()],
  total: 1,
  next: null,
  upto: 90,
  url_checks: urlChecks({ count: 40, composed: 3, would_stop: 5, checks: { encoded: 5 } }),
  paths: {
    covered: [
      {
        key: 'shell',
        label: 'Programs',
        sentence: 'Sites programs connected to.',
        last_seen: null,
      },
      {
        key: 'web_fetch',
        label: 'WebFetch',
        sentence: 'Web pages the task read.',
        last_seen: '2026-10-11T09:00:00Z',
      },
    ],
    not_covered: [{ key: 'devbox', label: 'The development container', reason: 'Not seen.' }],
    incomplete: [],
  },
  ...over,
});
/** What a server with nothing recorded says. */
const fresh = () =>
  traffic({
    users: [],
    rows: [],
    total: 0,
    url_checks: urlChecks(),
  });
const pick = async (label: string, option: string) => {
  const trigger = screen.getByRole('button', { name: new RegExp(`^${label}(?: |$)`) });
  await fireEvent.pointerDown(trigger, { pointerType: 'mouse', button: 0 });
  await fireEvent.pointerUp(trigger, { pointerType: 'mouse', button: 0 });
  await fireEvent.click(trigger);
  const choice = await screen.findByRole('option', { name: option });
  await fireEvent.pointerUp(choice, { pointerType: 'mouse', button: 0 });
  await fireEvent.click(choice);
};
const act = async (name: RegExp, item: string) => {
  await fireEvent.click(await screen.findByRole('button', { name }));
  await fireEvent.click(await screen.findByRole('menuitem', { name: item }));
};
/** Opens the dialog behind the menu of a waiting request's row. */
const decide = async (verdict: string, host: string, name = 'Dave') => {
  await act(new RegExp(`^Actions for ${host}, ${name}`), verdict);
  return screen.findByRole('dialog', { name: `${verdict} access` });
};

afterEach(cleanup);
beforeEach(() => {
  vi.resetAllMocks();
  api.getAdminNetwork.mockResolvedValue(view());
  api.decideNetworkRequest.mockResolvedValue({ ok: true });
  api.addSiteRule.mockResolvedValue({ ok: true });
  api.removeSiteRule.mockResolvedValue({ ok: true });
  api.getAdminTraffic.mockResolvedValue(fresh());
});

it('says who wrote the reason, and draws it as text', async () => {
  api.getAdminNetwork.mockResolvedValue(
    view({
      pending: [
        pending(),
        pending({ id: 2, host: 'typed.example', created_via: 'web', reason: 'For my list' }),
        pending({ id: 3, host: 'silent.example', created_via: 'web', reason: '' }),
      ],
    }),
  );
  render(Page);
  const table = within(await screen.findByRole('table', { name: 'Waiting requests' }));
  const opened = async (host: string) => {
    const row = table.getByRole('row', { name: new RegExp(host) });
    await fireEvent.click(within(row).getAllByRole('button')[0]);
    return row.nextElementSibling as HTMLElement;
  };
  const chat = await opened('api.tasks.example');
  expect(within(chat).getByText('Reason, written by Istota')).toBeInTheDocument();
  expect(within(chat).getByText('Read <b>tasks</b>')).toBeInTheDocument();
  expect(chat).toHaveTextContent('in a chat');
  const typed = await opened('typed.example');
  expect(within(typed).getByText('Reason')).toBeInTheDocument();
  expect(typed).toHaveTextContent('in Settings');
  expect(await opened('silent.example')).toHaveTextContent('None given');
});

it('puts what the decision rests on into the dialog', async () => {
  api.getAdminNetwork.mockResolvedValue(
    view({
      pending: [
        pending({
          has_credential: true,
          earlier_denials: [
            { decided_by: person('alice'), decided_at: '2026-09-01T09:00:00Z', note: 'Too broad' },
          ],
        }),
        pending({ id: 2, host: 'other.example' }),
      ],
    }),
  );
  render(Page);
  const table = await screen.findByRole('table', { name: 'Waiting requests' });
  expect(within(table).getAllByText('Denied before')).toHaveLength(1);
  const asked = await decide('Approve', 'api.tasks.example');
  expect(asked).toHaveTextContent(
    "Dave's chats can send anything to this site. " +
      'Addresses on it are checked only for coded private data.',
  );
  expect(asked).toHaveTextContent('Read <b>tasks</b>');
  expect(asked).toHaveTextContent('Yes, for this site');
  expect(asked).toHaveTextContent(/Denied before.*by Alice.*Too broad/s);
  await fireEvent.click(within(asked).getByRole('button', { name: 'Cancel' }));
  const other = await decide('Deny', 'other.example');
  expect(other).not.toHaveTextContent('Denied before');
  expect(other).not.toHaveTextContent('Yes, for this site');
  expect(api.decideNetworkRequest).not.toHaveBeenCalled();
});

it.each([
  ['Approve', 'approve'],
  ['Deny', 'deny'],
])('%s sends the note and reads the list again', async (label, verdict) => {
  api.getAdminNetwork
    .mockResolvedValueOnce(view({ pending: [pending(), pending({ id: 2, host: 'two.example' })] }))
    .mockResolvedValue(view({ pending: [pending()] }));
  render(Page);
  const dialog = await decide(label, 'two.example');
  const note = within(dialog).getByLabelText(/^Note/);
  expect(note).toHaveAttribute('maxlength', '300');
  await fireEvent.input(note, { target: { value: ' Only for the list ' } });
  await fireEvent.click(within(dialog).getByRole('button', { name: label }));
  await waitFor(() =>
    expect(api.decideNetworkRequest).toHaveBeenCalledWith(2, verdict, 'Only for the list'),
  );
  await waitFor(() => expect(screen.queryByText('two.example')).toBeNull());
  const next = await decide(label, 'api.tasks.example');
  expect(within(next).getByLabelText(/^Note/)).toHaveValue('');
  expect(notices.notifyError).not.toHaveBeenCalled();
});

it('reports a request another admin settled first, and reads the list again', async () => {
  api.decideNetworkRequest.mockRejectedValue(
    new api.GroupApiError(409, 'already_decided', 'This request is no longer waiting.'),
  );
  api.getAdminNetwork.mockResolvedValueOnce(view()).mockResolvedValue(view({ pending: [] }));
  render(Page);
  const dialog = await decide('Approve', 'api.tasks.example');
  await fireEvent.click(within(dialog).getByRole('button', { name: 'Approve' }));
  await waitFor(() =>
    expect(notices.notifyError).toHaveBeenCalledWith('This request is no longer waiting.'),
  );
  expect(await screen.findByText('No requests are waiting.')).toBeInTheDocument();
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
});

it('keeps the dialog and its note when the answer could not be sent', async () => {
  api.decideNetworkRequest.mockRejectedValue(new Error('Failed to fetch'));
  render(Page);
  const dialog = await decide('Deny', 'api.tasks.example');
  await fireEvent.input(within(dialog).getByLabelText(/^Note/), { target: { value: 'Fine' } });
  await fireEvent.click(within(dialog).getByRole('button', { name: 'Deny' }));
  expect(await within(dialog).findByText('Failed to fetch')).toBeInTheDocument();
  expect(within(dialog).getByLabelText(/^Note/)).toHaveValue('Fine');
  expect(api.getAdminNetwork).toHaveBeenCalledTimes(1);
});

const removal = async (host: string) => {
  await act(new RegExp(`^Actions for ${host}`), 'Remove');
  const dialog = await screen.findByRole('dialog', { name: 'Remove site' });
  return { dialog, confirm: within(dialog).getByRole('button', { name: 'Remove' }) };
};

it('removes a site after a confirmation, and reads the page again', async () => {
  api.getAdminNetwork.mockResolvedValueOnce(view()).mockResolvedValue(view({ sites: [] }));
  render(Page);
  const { confirm } = await removal('library.example');
  expect(api.removeSiteRule).not.toHaveBeenCalled();
  await fireEvent.click(confirm);
  await waitFor(() => expect(api.removeSiteRule).toHaveBeenCalledWith(site()));
  expect(await screen.findByText('No sites are allowed or blocked.')).toBeInTheDocument();
  expect(notices.notifySuccess).toHaveBeenCalledWith(
    "library.example is no longer allowed for Erin's chats.",
  );
});

it('reads the page again where somebody else removed the site first', async () => {
  api.removeSiteRule.mockRejectedValue(
    new api.GroupApiError(404, 'not_found', 'There is no such item.'),
  );
  api.getAdminNetwork.mockResolvedValueOnce(view()).mockResolvedValue(view({ sites: [] }));
  render(Page);
  await fireEvent.click((await removal('library.example')).confirm);
  expect(await screen.findByText('No sites are allowed or blocked.')).toBeInTheDocument();
  expect(notices.notifyError).toHaveBeenCalledWith('There is no such item.');
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
});

it('says in the dialog that a site could not be removed', async () => {
  api.removeSiteRule.mockRejectedValue(new Error('Failed to fetch'));
  render(Page);
  const { dialog, confirm } = await removal('library.example');
  await fireEvent.click(confirm);
  expect(await within(dialog).findByText('Failed to fetch')).toBeInTheDocument();
  expect(api.getAdminNetwork).toHaveBeenCalledTimes(1);
});

it('adds a site from the card, with a new form each time, and reads the page again', async () => {
  api.getAdminNetwork
    .mockResolvedValueOnce(view({ pending: [], sites: [], decided: [] }))
    .mockResolvedValue(
      view({ sites: [site({ host: 'ads.example', rule: 'block', user: null })], decided: [] }),
    );
  render(Page);
  const add = async () => {
    await fireEvent.click(await screen.findByRole('button', { name: 'Add site' }));
    return screen.findByRole('dialog', { name: 'Add site' });
  };
  const dialog = await add();
  await fireEvent.input(within(dialog).getByLabelText('Site'), {
    target: { value: 'ads.example' },
  });
  await fireEvent.click(within(dialog).getByRole('radio', { name: 'Block' }));
  await fireEvent.click(within(dialog).getByRole('button', { name: 'Block' }));
  const table = await screen.findByRole('table', { name: 'Allowed and blocked sites' });
  expect(table).toHaveTextContent('ads.example');
  // A block answers the requests it covers, so the whole page is read.
  expect(screen.getByRole('table', { name: 'Waiting requests' })).toBeInTheDocument();
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  const next = await add();
  expect(within(next).getByLabelText('Site')).toHaveValue('');
  expect(within(next).getByRole('radio', { name: 'Allow' })).toBeChecked();
});

it('says nothing of asking where an admin allowed a site that nobody asked for', async () => {
  api.getAdminNetwork.mockResolvedValue(
    view({
      decided: [
        decision({ created_via: 'admin', reason: '', status: 'approved', note: 'Read only' }),
        decision({ id: 8, host: 'quiet.example', created_via: 'admin', reason: '', note: '' }),
      ],
    }),
  );
  render(Page);
  const table = within(
    await screen.findByRole('table', { name: 'Recent decisions', hidden: true }),
  );
  await fireEvent.click(table.getByRole('button', { name: /files\.example\.org/, hidden: true }));
  const detail = table.getByText('Read only').closest('dl')!;
  expect(detail).toHaveTextContent(/^\s*Note\s*Read only\s*$/);
  // Nothing more to say about it than the row does.
  expect(table.queryByRole('button', { name: /quiet\.example/, hidden: true })).toBeNull();
});

it('shows the note of a decision, and none on a removal', async () => {
  api.getAdminNetwork.mockResolvedValue(
    view({
      decided: [
        decision(),
        decision({ id: 8, host: 'gone.example', status: 'revoked', decided_by: person('erin') }),
      ],
    }),
  );
  render(Page);
  const table = await screen.findByRole('table', { name: 'Recent decisions', hidden: true });
  const inTable = within(table);
  for (const name of [/files\.example\.org/, /gone\.example/])
    await fireEvent.click(inTable.getByRole('button', { name, hidden: true }));
  expect(inTable.getAllByText('Share photos')).toHaveLength(2);
  expect(inTable.getAllByText('Use a shared folder')).toHaveLength(1);
  expect(inTable.getByRole('row', { name: /gone\.example/, hidden: true })).toHaveTextContent(
    'Revoked',
  );
});

it('can add a site on a fresh install, and says where programs are not limited', async () => {
  api.getAdminNetwork.mockResolvedValue(
    view({ programs_limited: false, pending: [], decided: [], sites: [] }),
  );
  render(Page);
  expect(await screen.findByText('No requests are waiting.')).toBeInTheDocument();
  expect(screen.getByText('No sites are allowed or blocked.')).toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'Add site' })).toBeInTheDocument();
  expect(screen.getByRole('note')).toHaveTextContent(
    /Programs are not limited on this install.*blocked ones too\. A block still covers WebFetch/s,
  );
  expect(screen.queryByText('Recent decisions')).toBeNull();
});

it('offers to load again after a failed load', async () => {
  api.getAdminNetwork.mockRejectedValueOnce(new Error('API error: 500'));
  render(Page);
  expect(await screen.findByText(/^Could not load/)).toBeInTheDocument();
  await fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
  expect(await screen.findByRole('table', { name: 'Waiting requests' })).toBeInTheDocument();
  expect(screen.queryByRole('note')).toBeNull();
});

describe('traffic', () => {
  const destinations = () => screen.findByRole('table', { name: 'Destinations' });

  it('says what the page does, and that nothing is recorded yet', async () => {
    render(Page);
    expect(await screen.findByText('No findings.')).toBeInTheDocument();
    expect(
      screen.getByText(
        /Flagged addresses are opened and counted\. Admins are notified of findings\.$/,
      ),
    ).toBeInTheDocument();
    expect(screen.getByText('Nothing is recorded yet.')).toBeInTheDocument();
    expect(screen.getByText('No web pages were fetched.')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /^Period/ })).toBeInTheDocument();
  });

  it.each([
    ['record', true, 'Flagged addresses are opened and counted. Admins are notified of findings.'],
    ['record', false, 'Flagged addresses are opened and counted. Nobody is notified.'],
    ['hold', true, 'Flagged addresses are held. Admins are notified of findings.'],
    ['hold', false, 'Flagged addresses are held. Nobody is notified.'],
    // An older server in front of this page.
    [undefined, true, 'Flagged addresses are opened and counted. Admins are notified of findings.'],
  ])(
    'says what becomes of flagged addresses and who is told: %s, %s',
    async (url_checks, notify, line) => {
      const mode = url_checks && { url_checks, classifier: false };
      api.getAdminTraffic.mockResolvedValue(traffic({ mode, notify }));
      render(Page);
      const about = await screen.findByText(new RegExp(line.replaceAll('.', '\\.')));
      expect(about).toHaveTextContent(`What tasks sent out. ${line}`);
    },
  );

  it('marks a problem that happened again, and says who found it before', async () => {
    api.getAdminTraffic.mockResolvedValue(
      traffic({
        findings: [
          finding({
            closed_by: person('alice'),
            closed_at: '2026-10-11T09:00:00Z',
            reason: 'It sent the notes',
          }),
          finding({ id: 40, destination: 'first.example' }),
        ],
      }),
    );
    render(Page);
    const table = await screen.findByRole('table', { name: 'Findings' });
    const state = (name: RegExp) =>
      within(within(table).getByRole('row', { name })).getAllByRole('cell')[4];
    expect(state(/drop\.example/)).toHaveTextContent(/^\s*Open\s*Again\s*$/);
    expect(state(/first\.example/)).toHaveTextContent(/^\s*Open\s*$/);
    await fireEvent.click(within(table).getByRole('button', { name: /drop\.example, Dave/ }));
    expect(table).toHaveTextContent(/Marked as a problem before\s*Alice,.*It sent the notes/);
  });

  it('fails apart from the requests, and loads again', async () => {
    api.getAdminTraffic.mockRejectedValueOnce(new Error('API error: 500'));
    api.getAdminTraffic.mockResolvedValue(traffic());
    render(Page);
    expect(await screen.findByText('Could not load the traffic.')).toBeInTheDocument();
    expect(await screen.findByRole('table', { name: 'Waiting requests' })).toBeInTheDocument();
    await fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(await destinations()).toHaveTextContent('drop.example');
  });

  it('shows where the requests could not be loaded', async () => {
    api.getAdminNetwork.mockRejectedValue(new Error('API error: 500'));
    api.getAdminTraffic.mockResolvedValue(traffic());
    render(Page);
    expect(await destinations()).toHaveTextContent('drop.example');
    expect(await screen.findByText(/^Could not load the network/)).toBeInTheDocument();
  });

  it('shows what a finding is about, with its numbers and a link to each task', async () => {
    api.getAdminTraffic.mockResolvedValue(
      traffic({
        findings: [
          finding(),
          finding({ id: 40, path: 'mail', destination: 'x@desk.example' }),
          finding({ id: 39, rule: 'refusal_burst', path: '*', destination: '*' }),
        ],
      }),
    );
    render(Page);
    const table = await screen.findByRole('table', { name: 'Findings' });
    for (const text of [
      'Sent to a site nobody asked for',
      'Mail nobody asked for',
      'Many blocked connections in a few minutes',
      'Several',
    ])
      expect(within(table).getByText(text)).toBeInTheDocument();
    await fireEvent.click(within(table).getByRole('button', { name: /drop\.example, Dave/ }));
    expect(table).toHaveTextContent(/Named by\s*What it read/);
    expect(table).toHaveTextContent(/Sent\s*1\.3 MB/);
    expect(table).toHaveTextContent(/Limit\s*4 KB, after 2 KB for each contact/);
    expect(within(table).getByRole('link', { name: 'Task 790' })).toHaveAttribute(
      'href',
      expect.stringContaining('/admin/tasks/?task=790&from=network'),
    );
  });

  it('leads to the transcript of each task that has one, or says that none was kept', async () => {
    api.getAdminTraffic.mockResolvedValue(
      traffic({
        findings: [finding({ transcripts: [790] }), finding({ id: 40, destination: 'b.example' })],
      }),
    );
    render(Page);
    const table = await screen.findByRole('table', { name: 'Findings' });
    await fireEvent.click(within(table).getByRole('button', { name: /drop\.example, Dave/ }));
    expect(within(table).getByRole('link', { name: 'Transcript of task 790' })).toHaveAttribute(
      'href',
      expect.stringContaining('/admin/transcript/?finding=41&task=790'),
    );
    expect(within(table).queryByRole('link', { name: 'Transcript of task 812' })).toBeNull();
    expect(within(table).queryByText('No transcript was kept.')).toBeNull();
    await fireEvent.click(within(table).getByRole('button', { name: /b\.example, Dave/ }));
    expect(within(table).getByText('No transcript was kept.')).toBeInTheDocument();
  });

  it.each([true, false])(
    'says when there is no room for transcripts: %s',
    async (evidence_full) => {
      api.getAdminTraffic.mockResolvedValue(traffic({ evidence_full }));
      render(Page);
      await destinations();
      expect(!!screen.queryByText(/^There is no room for more transcripts\./)).toBe(evidence_full);
    },
  );

  it('says who received a share, in place of a size', async () => {
    const share = (id: number, destination: string) =>
      finding({
        id,
        path: 'share',
        destination,
        evidence: { named_by: null, count: 2, bytes_sent: null, allowance: 0, limit: 1 },
      });
    api.getAdminTraffic.mockResolvedValue(
      traffic({
        findings: [share(41, 'public'), share(40, 'eve@desk.example')],
        rows: [
          'user/anna',
          'cloud/bob@cloud.example.net',
          'topic/garden',
          'unnamed',
          'odd/name',
        ].map((destination, n) => row({ id: 80 + n, paths: ['share'], destination })),
      }),
    );
    render(Page);
    const table = await destinations();
    for (const name of [
      'User anna',
      'Cloud account bob@cloud.example.net',
      'ntfy topic garden',
      'Not named',
      'odd/name',
    ])
      expect(within(table).getByText(name)).toBeInTheDocument();
    const findings = screen.getByRole('table', { name: 'Findings' });
    await fireEvent.click(
      within(findings).getByRole('button', { name: /^Show.* Made public without.*, Public, Dave/ }),
    );
    expect(findings).toHaveTextContent(
      /Named by\s*Not known\s*Times\s*2\s*Limit\s*One share\s*Found/,
    );
    await act(/^Actions for Shared without being asked, eve@/, 'Mark as expected');
    expect(await screen.findByRole('dialog')).toHaveTextContent('does not open a finding');
    await fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    await act(/^Actions for Made public/, 'Mark as expected');
    expect(await screen.findByRole('dialog')).toHaveTextContent(
      /happens again, a new finding opens\..*Public/,
    );
  });

  it('closes a finding with a reason, and keeps the expected ones apart', async () => {
    const closed = finding({
      state: 'expected',
      reason: 'Backup',
      closed_by: person('carol'),
      closed_at: '2026-10-12T09:00:00Z',
    });
    api.getAdminTraffic
      .mockResolvedValueOnce(traffic({ findings: [finding()] }))
      .mockResolvedValue(traffic({ findings: [closed] }));
    api.setTrafficFinding.mockResolvedValue(closed);
    render(Page);
    await act(/^Actions for Sent to/, 'Mark as expected');
    const dialog = await screen.findByRole('dialog', { name: 'Mark as expected' });
    expect(dialog).toHaveTextContent('Sending there again does not open a finding');
    const why = within(dialog).getByLabelText(/^Reason/);
    expect(why).toHaveAttribute('maxlength', '300');
    await fireEvent.input(why, { target: { value: ' Backup ' } });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Mark as expected' }));
    await waitFor(() =>
      expect(api.setTrafficFinding).toHaveBeenCalledWith(41, 'expected', 'Backup'),
    );
    expect(await screen.findByText('No open findings.')).toBeInTheDocument();
    const table = screen.getByRole('table', { name: 'Expected findings', hidden: true });
    await fireEvent.click(within(table).getByRole('button', { name: /details/, hidden: true }));
    expect(table).toHaveTextContent(/Carol,.*Backup/);
  });

  it('says what the mark of a finding means, and who made it', async () => {
    api.getAdminTraffic.mockResolvedValue(
      traffic({
        findings: [
          finding({
            state: 'real',
            closed_by: person('alice'),
            closed_at: '2026-10-11T09:00:00Z',
            reason: 'It sent the notes',
          }),
        ],
      }),
    );
    render(Page);
    const table = await screen.findByRole('table', { name: 'Findings' });
    expect(within(table).getAllByText('Problem')[0]).toHaveAttribute(
      'title',
      'An admin found that the task should not have done this',
    );
    await fireEvent.click(within(table).getByRole('button', { name: /^Show details/ }));
    expect(table).toHaveTextContent(/Marked as a problem\s*Alice,.*It sent the notes/);
  });

  it('stays in the dialog, with the reason, when an answer could not be sent', async () => {
    api.getAdminTraffic.mockResolvedValue(traffic({ findings: [finding()] }));
    api.setTrafficFinding.mockRejectedValue(new Error('Failed to fetch'));
    render(Page);
    await act(/^Actions for Sent to/, 'Mark as a problem');
    const dialog = await screen.findByRole('dialog', { name: 'Mark as a problem' });
    await fireEvent.input(within(dialog).getByLabelText(/^Reason/), { target: { value: 'Bad' } });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Mark as a problem' }));
    expect(await within(dialog).findByRole('alert')).toHaveTextContent('Failed to fetch');
    expect(within(dialog).getByLabelText(/^Reason/)).toHaveValue('Bad');
  });

  it('shows the finding that stands in the way of a reopened one', async () => {
    const old = finding({ id: 30, rule: 'other_key', state: 'expected' });
    const live = finding({ id: 44, rule: 'other_key' }) as unknown as TrafficFinding;
    api.getAdminTraffic
      .mockResolvedValueOnce(traffic({ findings: [old] }))
      .mockResolvedValue(traffic({ findings: [live, old] }));
    api.setTrafficFinding.mockRejectedValue(
      new api.TrafficConflictError('There is a newer finding about the same thing.', live),
    );
    render(Page);
    await screen.findByText('No open findings.');
    await fireEvent.click(
      screen.getByRole('button', { name: /^Actions for Used a key/, hidden: true }),
    );
    await fireEvent.click(await screen.findByRole('menuitem', { name: 'Reopen' }));
    const dialog = await screen.findByRole('dialog', { name: 'Reopen finding' });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Reopen' }));
    await waitFor(() =>
      expect(notices.notifyError).toHaveBeenCalledWith(
        'There is a newer finding about the same thing.',
      ),
    );
    const table = await screen.findByRole('table', { name: 'Findings' });
    await waitFor(() =>
      expect(within(table).getByRole('button', { name: /^Hide details/ })).toBeInTheDocument(),
    );
    expect(within(table).getAllByRole('row')[1]).toHaveAttribute('aria-current', 'true');
  });

  it('counts what was counted, and marks the rows that say more', async () => {
    api.getAdminTraffic.mockResolvedValue(
      traffic({
        rows: [
          row({ new: true, would_stop: 5, checks: { encoded: 5 }, entries_total: 34 }),
          row({
            id: 72,
            destination: 'calendar.example',
            paths: ['shell'],
            named_by: ['unknown'],
            bytes_sent: null,
          }),
          row({ id: 73, destination: '*', note: 'cut', notes: ['cut'], named_by: [] }),
        ],
      }),
    );
    render(Page);
    const table = await destinations();
    const cells = (name: RegExp) =>
      within(within(table).getByRole('row', { name }))
        .getAllByRole('cell')
        .map((cell) => cell.textContent?.trim());
    // The expander, the name, then the columns.
    expect(cells(/drop\.example/).slice(2, 8)).toEqual([
      'Dave',
      'WebFetch',
      'What it read',
      '4',
      '5',
      '1 KB',
    ]);
    expect(cells(/calendar\.example/).slice(4, 8)).toEqual(['Not known', '4', '—', '—']);
    expect(within(table).getByText('Further destinations')).toBeInTheDocument();
    expect(within(table).getByText('Over the limit')).toBeInTheDocument();
    expect(within(table).getAllByText('New')).toHaveLength(1);
    await fireEvent.click(
      within(table).getByRole('button', { name: 'Show details for drop.example' }),
    );
    expect(table).toHaveTextContent(/Checks failed\s*Encoded data 5/);
    expect(table).toHaveTextContent(/Had read\s*Email content/);
    expect(table).toHaveTextContent('The newest 1 of 34.');
    expect(within(table).getByRole('link', { name: 'Task 812' })).toBeInTheDocument();
  });

  it.each([
    ['By destination', 'Destinations'],
    ['By task', 'Tasks that sent something'],
  ])('%s, stands the rows of a detail under the columns of the table', async (group, name) => {
    api.getAdminTraffic.mockResolvedValue(traffic({ rows: [row({ task_id: 812 })] }));
    render(Page);
    await destinations();
    if (group !== 'By destination') await pick('Group', group);
    const table = await screen.findByRole('table', { name });
    await fireEvent.click(within(table).getAllByRole('button', { name: /^Show details/ })[0]);
    const nested = table.querySelector('table')!;
    const tracks = (of: Element, skip: number) =>
      [...of.querySelectorAll<HTMLElement>(':scope > colgroup > col')]
        .slice(skip)
        .map((col) => [col.className, col.style.width]);
    // The expander's own track, and the name that takes the slack.
    const outer = tracks(table, 2);
    const inner = tracks(nested, 1);
    expect(inner.slice(0, -1)).toEqual(outer.slice(0, -1));
    // The outer one holds the card's padding at the end, in the menu's column where it has one.
    expect([outer.at(-1)![1], inner.at(-1)![1]]).toEqual(
      group === 'By destination'
        ? ['var(--table-actions-width)', '2rem']
        : ['6.5rem', 'calc(6.5rem - var(--card-pad))'],
    );
  });

  it('clears what narrows the rows, and keeps the period', async () => {
    api.getAdminTraffic.mockResolvedValue(traffic());
    render(Page);
    await destinations();
    expect(screen.queryByRole('button', { name: 'Clear filters' })).toBeNull();
    await pick('Period', 'Last day');
    await pick('User', 'Erin');
    await fireEvent.click(await screen.findByRole('button', { name: 'Clear filters' }));
    expect(api.getAdminTraffic).toHaveBeenLastCalledWith(
      expect.objectContaining({ days: '1', user: '', path: '', named_by: '' }),
      50,
    );
    expect(screen.queryByRole('button', { name: 'Clear filters' })).toBeNull();
  });

  it('has the server sort, and keeps its order', async () => {
    const rows = [row({ destination: 'plain.example' }), row({ id: 72, would_stop: 1 })];
    api.getAdminTraffic.mockResolvedValue(traffic({ rows }));
    render(Page);
    const table = await destinations();
    // A header would sort only the rows that are loaded.
    expect(within(table).queryByRole('button', { name: /flagged/i })).toBeNull();
    await pick('Sort', 'Most flagged');
    expect(api.getAdminTraffic).toHaveBeenLastCalledWith(
      expect.objectContaining({ sort: 'flagged' }),
      50,
    );
    expect(within(await destinations()).getAllByRole('row')[1]).toHaveTextContent('plain.example');
  });

  describe('with more rows than a page', () => {
    const site = (id: number) => row({ id, destination: `site-${id}.example` });
    const sites = (from: number, to: number) =>
      Array.from({ length: to - from + 1 }, (_, n) => site(from + n));
    const more = () => screen.getByRole('button', { name: 'Load more' });
    const drawn = () => screen.getAllByText(/^site-/).map((name) => name.textContent);

    beforeEach(() => {
      api.getAdminTraffic.mockResolvedValue(traffic({ rows: sites(1, 50), total: 62, next: 50 }));
    });

    it('adds the next page, each row once, until there is none', async () => {
      api.getAdminTrafficRows.mockResolvedValue({
        rows: sites(50, 61),
        total: 62,
        next: null,
        upto: 90,
      });
      render(Page);
      await destinations();
      expect(screen.getByText('50 of 62')).toBeInTheDocument();
      await fireEvent.click(more());
      expect(await screen.findByText('site-61.example')).toBeInTheDocument();
      expect(api.getAdminTrafficRows).toHaveBeenCalledWith(
        expect.objectContaining({ days: '7', sort: 'last' }),
        { offset: 50, limit: 50, upto: 90 },
      );
      expect(drawn()).toEqual(sites(1, 61).map((one) => one.destination));
      expect(screen.queryByRole('button', { name: 'Load more' })).toBeNull();
    });

    it('keeps the rows when a page fails, and tries again', async () => {
      api.getAdminTrafficRows
        .mockRejectedValueOnce(new Error('API error: 500'))
        .mockResolvedValue({ rows: sites(51, 62), total: 62, next: null, upto: 90 });
      render(Page);
      await destinations();
      await fireEvent.click(more());
      expect(await screen.findByText('Could not load more.')).toBeInTheDocument();
      expect(drawn()).toHaveLength(50);
      await fireEvent.click(more());
      expect(await screen.findByText('site-62.example')).toBeInTheDocument();
      expect(screen.queryByText('Could not load more.')).toBeNull();
    });

    it('reads as many again when the page comes back, and keeps an open row', async () => {
      api.getAdminTrafficRows.mockResolvedValue({
        rows: sites(51, 62),
        total: 62,
        next: null,
        upto: 90,
      });
      render(Page);
      const table = await destinations();
      await fireEvent.click(more());
      await screen.findByText('site-62.example');
      await fireEvent.click(
        within(table).getByRole('button', { name: 'Show details for site-3.example' }),
      );
      api.getAdminTraffic.mockResolvedValue(traffic({ rows: sites(1, 62), total: 62 }));
      document.dispatchEvent(new Event('visibilitychange'));
      await waitFor(() => expect(api.getAdminTraffic).toHaveBeenCalledTimes(2));
      expect(api.getAdminTraffic).toHaveBeenLastCalledWith(expect.anything(), 62);
      await new Promise((resolve) => setTimeout(resolve));
      expect(
        screen.getByRole('button', { name: 'Hide details for site-3.example' }),
      ).toBeInTheDocument();
    });

    it('drops a page that comes after another filter was picked', async () => {
      let finish!: (value: unknown) => void;
      api.getAdminTrafficRows.mockReturnValue(new Promise((resolve) => (finish = resolve)));
      render(Page);
      await destinations();
      await fireEvent.click(more());
      api.getAdminTraffic.mockResolvedValue(traffic({ rows: [site(7)] }));
      await pick('User', 'Erin');
      await waitFor(() => expect(drawn()).toEqual(['site-7.example']));
      finish({ rows: sites(51, 62), total: 62, next: null, upto: 90 });
      await new Promise((resolve) => setTimeout(resolve));
      expect(drawn()).toEqual(['site-7.example']);
    });
  });

  it('keeps the old rows while a filter loads, and drops an answer that is late', async () => {
    let finish!: (value: unknown) => void;
    api.getAdminTraffic
      .mockResolvedValueOnce(traffic())
      .mockReturnValueOnce(new Promise((resolve) => (finish = resolve)))
      .mockResolvedValueOnce(traffic({ rows: [row({ destination: 'newest.example' })] }));
    render(Page);
    await destinations();
    await pick('User', 'Erin');
    expect(api.getAdminTraffic).toHaveBeenLastCalledWith(
      expect.objectContaining({ user: 'erin' }),
      50,
    );
    expect(screen.getAllByText('drop.example')).not.toHaveLength(0);
    await pick('Path', 'Programs');
    expect(await screen.findByText('newest.example')).toBeInTheDocument();
    finish(traffic({ rows: [row({ destination: 'late.example' })] }));
    await new Promise((resolve) => setTimeout(resolve));
    expect(screen.queryByText('late.example')).toBeNull();
    expect(api.getAdminTraffic).toHaveBeenLastCalledWith(
      {
        days: '7',
        user: 'erin',
        path: 'shell',
        named_by: '',
        group: 'destination',
        sort: 'last',
      },
      50,
    );
  });

  it('says so in place of the rows when a filter fails, and keeps the findings', async () => {
    api.getAdminTraffic
      .mockResolvedValueOnce(traffic({ findings: [finding()] }))
      .mockRejectedValueOnce(new Error('API error: 500'))
      .mockResolvedValue(traffic({ rows: [], findings: [finding()] }));
    render(Page);
    await destinations();
    await pick('Period', 'Last day');
    expect(await screen.findByText('Could not load the traffic.')).toBeInTheDocument();
    expect(screen.queryByRole('table', { name: 'Destinations' })).toBeNull();
    expect(screen.getByRole('table', { name: 'Findings' })).toBeInTheDocument();
    expect(notices.notifyError).not.toHaveBeenCalled();
    await fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(await screen.findByText('Nothing matches these filters.')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /^Period/ })).toHaveTextContent('Last day');
  });

  it('groups by task, with the places it reached in the detail', async () => {
    const task = row({
      destination: undefined,
      note: undefined,
      task_id: 812,
      source_type: 'scheduled',
      job_name: 'photo-backup',
      destinations: 2,
      notes: ['incomplete'],
    });
    api.getAdminTraffic
      .mockResolvedValueOnce(traffic())
      .mockResolvedValue(traffic({ rows: [task] }));
    render(Page);
    await destinations();
    await pick('Group', 'By task');
    const table = await screen.findByRole('table', { name: 'Tasks that sent something' });
    expect(table).toHaveTextContent('#812');
    expect(table).toHaveTextContent('photo-backup');
    expect(within(table).getByText('Incomplete')).toBeInTheDocument();
    await fireEvent.click(within(table).getByRole('button', { name: 'Show details for Task 812' }));
    expect(
      within(table).getByRole('table', { name: 'Destinations of task 812' }),
    ).toHaveTextContent('drop.example');
  });

  it('counts the URL checks against all fetches, and lists what is not recorded', async () => {
    api.getAdminTraffic.mockResolvedValue(
      traffic({
        paths: {
          ...traffic().paths,
          incomplete: [
            {
              id: 5,
              task_id: 813,
              user: person('erin'),
              source_type: 'talk',
              job_name: null,
              path: 'web_fetch',
              last_seen: '2026-10-11T09:00:00Z',
            },
          ],
        },
      }),
    );
    render(Page);
    const encoded = (await screen.findByText('Encoded data')).closest('li')!;
    expect(encoded).toHaveTextContent('5 of 40');
    expect(screen.getByText('Long query').closest('li')).toHaveTextContent('0 of 40');
    const covered = screen.getByRole('table', { name: 'What is recorded', hidden: true });
    expect(within(covered).getByRole('row', { name: /Programs/, hidden: true })).toHaveTextContent(
      'None yet',
    );
    expect(
      screen.getByRole('table', { name: 'What is not recorded', hidden: true }),
    ).toHaveTextContent('The development container');
    expect(
      screen.getByRole('table', { name: 'Tasks with an incomplete record', hidden: true }),
    ).toHaveTextContent(/#813.*Erin.*WebFetch/);
    expect(screen.getByText('Gaps')).toBeInTheDocument();
  });

  const openRow = async (host: string) => {
    const table = await destinations();
    await fireEvent.click(within(table).getByRole('button', { name: `Show details for ${host}` }));
    return within(table).getByText('Blocked', { selector: 'dt' }).parentElement!;
  };

  it.each([
    [{ refusals: 38, unlisted: 38 }, /^Blocked\s*Not on the allowed list 38$/],
    [
      { refusals: 21, blocked: 2, unlisted: 9, held: 4, stopped: 5 },
      /^Blocked\s*Not on the allowed list 9\s*By an admin 2\s*Risky address 5\s*Asked the user 4\s*Other 1$/,
    ],
  ])('says why connections were blocked: %#', async (over, text) => {
    api.getAdminTraffic.mockResolvedValue(traffic({ rows: [row({ count: 0, ...over })] }));
    render(Page);
    const why = await openRow('drop.example');
    expect(why.textContent!.replace(/\s+/g, ' ').trim()).toMatch(text);
    const name = within(await destinations()).getAllByRole('row')[1];
    expect(name).toHaveTextContent(new RegExp(`drop\\.example\\s*Blocked\\s*${over.refusals}`));
  });

  it('marks a destination with the rules that stand over it', async () => {
    api.getAdminNetwork.mockResolvedValue(
      view({
        sites: [
          site({ host: 'open.example', user: null }),
          site({ host: 'open.example', rule: 'block', user: person('erin') }),
          site({ host: 'ads.example', rule: 'block', user: null }),
          site({ host: 'x.ads.example', user: null, blocked_by: 'ads.example' }),
          site({ host: 'hers.example' }),
          site({ host: 'games.example', rule: 'block', user: person('erin') }),
        ],
      }),
    );
    api.getAdminTraffic.mockResolvedValue(
      traffic({
        rows: [
          ...[
            'open.example',
            'open.example:8443',
            'x.ads.example',
            'hers.example',
            'ads.example.org',
          ].map((destination, n) =>
            row({ id: 80 + n, destination, count: 0, refusals: 1, unlisted: 1 }),
          ),
          row({ id: 90, destination: 'play.games.example', count: 0, refusals: 2, blocked: 2 }),
        ],
      }),
    );
    render(Page);
    const table = await destinations();
    await within(table).findAllByText('Blocked by admin');
    const named = [...table.querySelectorAll('tbody > tr')].map((tr) =>
      tr.querySelector('.name')!.textContent!.replace(/\s+/g, ' ').trim(),
    );
    expect(named).toEqual([
      // What holds for everyone now stands in for what happened before.
      'open.example Allowed Blocked by admin for Erin',
      'open.example:8443 Blocked 1 Blocked by admin for Erin',
      'x.ads.example Blocked by admin',
      'hers.example Blocked 1 Allowed for Erin',
      'ads.example.org Blocked 1',
      // The block explains all of it.
      'play.games.example Blocked by admin for Erin',
    ]);
    expect(within(table).getAllByText('Blocked by admin')[2]).toHaveAttribute(
      'title',
      'ads.example, blocked for everyone',
    );
  });

  it('opens the form for a destination, and reads the sites again', async () => {
    api.getAdminNetwork
      .mockResolvedValueOnce(view({ sites: [] }))
      .mockResolvedValue(
        view({ sites: [site({ host: 'drop.example', rule: 'block', user: null })] }),
      );
    api.getAdminTraffic.mockResolvedValue(traffic({ rows: [row()] }));
    render(Page);
    await screen.findByText('No sites are allowed or blocked.');
    await act(/^Actions for drop\.example$/, 'Block site…');
    const dialog = await screen.findByRole('dialog', { name: 'Block site' });
    expect(api.addSiteRule).not.toHaveBeenCalled();
    expect(within(dialog).queryByLabelText('Site', { selector: 'input' })).toBeNull();
    expect(dialog).toHaveTextContent('drop.example');
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Block' }));
    await waitFor(() =>
      expect(api.addSiteRule).toHaveBeenCalledWith({
        host: 'drop.example',
        rule: 'block',
        user_id: '',
        note: '',
      }),
    );
    expect(await within(await destinations()).findByText('Blocked by admin')).toBeInTheDocument();
    expect(notices.notifySuccess).toHaveBeenCalledWith('drop.example blocked for everyone.');
    await fireEvent.click(screen.getByRole('button', { name: /^Actions for drop\.example$/ }));
    await screen.findByRole('menuitem', { name: 'Allow site…' });
    expect(screen.queryByRole('menuitem', { name: 'Block site…' })).toBeNull();
  });

  it('has a menu for a site alone, also where the sites could not be loaded', async () => {
    api.getAdminNetwork.mockRejectedValue(new Error('API error: 500'));
    api.getAdminTraffic.mockResolvedValue(
      traffic({
        rows: [
          row(),
          row({ id: 72, destination: 'store.example:8443', paths: ['shell'] }),
          row({ id: 73, destination: 'x@desk.example', paths: ['mail'] }),
          row({ id: 74, destination: 'user/anna', paths: ['share'] }),
          row({ id: 75, destination: '*', note: 'cut', notes: ['cut'] }),
        ],
      }),
    );
    render(Page);
    const table = await destinations();
    const menus = within(table).getAllByRole('button', { name: /^Actions for/ });
    expect(menus.map((menu) => menu.getAttribute('aria-label'))).toEqual([
      'Actions for drop.example',
      'Actions for store.example:8443',
    ]);
    await act(/^Actions for store/, 'Block site…');
    const dialog = await screen.findByRole('dialog', { name: 'Block site' });
    expect(within(dialog).getByText('store.example')).toBeInTheDocument();
  });

  it('has the same items in the menu of a finding about one site', async () => {
    api.getAdminTraffic.mockResolvedValue(
      traffic({
        findings: [
          finding(),
          finding({ id: 40, path: 'mail', destination: 'x@desk.example' }),
          finding({ id: 39, rule: 'refusal_burst', path: '*', destination: '*' }),
        ],
      }),
    );
    render(Page);
    for (const name of [/^Actions for Mail/, /^Actions for Many/]) {
      await fireEvent.click(await screen.findByRole('button', { name }));
      await screen.findByRole('menuitem', { name: 'Mark as expected' });
      expect(screen.getAllByRole('menuitem')).toHaveLength(2);
      await fireEvent.keyDown(screen.getByRole('menu'), { key: 'Escape' });
      await waitFor(() => expect(screen.queryByRole('menu')).toBeNull());
    }
    await act(/^Actions for Sent to/, 'Allow site…');
    const dialog = await screen.findByRole('dialog', { name: 'Allow site' });
    expect(dialog).toHaveTextContent('drop.example');
    expect(within(dialog).getByRole('radio', { name: 'Allow' })).toBeChecked();
  });

  const checksCard = async () =>
    (await screen.findByRole('heading', { name: 'URL checks' })).closest('section')!;

  it.each([
    [{}, {}, /Only counted.*Fetches\s*40\s*By the model\s*3\s*Flagged\s*5\s*Private value/],
    [
      { mode: HOLDS },
      { held: 3, stopped: 2 },
      /Held.*Flagged\s*5\s*Asked\s*3\s*Blocked\s*2\s*Private value/,
    ],
    [
      { mode: { ...HOLDS, classifier: true } },
      {},
      /Held.*Asked\s*0\s*Blocked\s*0\s*Cleared\s*0\s*Private value/,
    ],
    // Back in `record`, with what the time before it left.
    [
      {},
      { held: 3, cleared: 1 },
      /Only counted.*Asked\s*3\s*Blocked\s*0\s*Cleared\s*1\s*Private value/,
    ],
  ])('shows what became of a flagged address: %#', async (over, counted, text) => {
    const { url_checks } = traffic();
    api.getAdminTraffic.mockResolvedValue(
      traffic({ ...over, url_checks: { ...url_checks, ...counted } }),
    );
    render(Page);
    expect(await checksCard()).toHaveTextContent(text);
  });

  it('measures a check against every address, also where none was opened', async () => {
    api.getAdminTraffic.mockResolvedValue(
      traffic({
        mode: HOLDS,
        url_checks: urlChecks({
          composed: 5,
          would_stop: 5,
          held: 3,
          stopped: 2,
          checks: { private_hidden: 5 },
        }),
      }),
    );
    render(Page);
    const card = await checksCard();
    expect(card).toHaveTextContent(/Private value, coded\s*5\s*of 5/);
    expect(within(card).getByRole('meter', { name: /^Private value, coded/ })).toHaveAttribute(
      'aria-valuemax',
      '5',
    );
  });

  it('has words for an address that was blocked', async () => {
    api.getAdminTraffic.mockResolvedValue(
      traffic({
        findings: [
          finding({
            rule: 'stopped_url',
            path: 'web_fetch',
            evidence: { stopped: 2, checks: 'encoded, private_hidden' },
          }),
        ],
      }),
    );
    render(Page);
    const table = await screen.findByRole('table', { name: 'Findings' });
    await fireEvent.click(
      within(table).getByRole('button', {
        name: /^Show.* Blocked a risky web address, drop/,
      }),
    );
    expect(table).toHaveTextContent(
      /Blocked\s*2\s*Checks failed\s*Encoded data · Private value, coded\s*Found/,
    );
    await act(/^Actions for Blocked a risky web address/, 'Mark as expected');
    expect(await screen.findByRole('dialog')).toHaveTextContent('a new finding opens');
  });

  const reviewCard = async () =>
    (await screen.findByRole('heading', { name: 'Model review' })).closest('section')!;

  it('has no review card while reviews are off and there is no report', async () => {
    api.getAdminTraffic.mockResolvedValue(traffic());
    render(Page);
    await destinations();
    expect(screen.queryByRole('heading', { name: 'Model review' })).toBeNull();
  });

  it('shows the figures of a review and the days they are for', async () => {
    api.getAdminTraffic.mockResolvedValue(
      traffic({
        review: true,
        reviews: [review({ lines: { shown: 1000, total: 1420 } }, { comments: 2 })],
      }),
    );
    render(Page);
    const card = await reviewCard();
    expect(card).toHaveTextContent(/5 days with traffic, .*12.* to .*17/);
    expect(card).toHaveTextContent(
      /Tasks\s*48\s*Contacts\s*1,312\s*Destinations\s*64\s*Sent\s*1\.3 MB\s*Blocked\s*31\s*New findings\s*9/,
    );
    expect(card).toHaveTextContent('The model read 1,000 of 1,420 lines of the record.');
    expect(card).toHaveTextContent('The model commented on 2 findings, in the details above.');
    for (const other of [/Off/, /Failed/, /Running/, /No longer recorded/])
      expect(card).not.toHaveTextContent(other);
  });

  it.each([
    ['none yet', { review: true, reviews: [] }, [/^Model review\s*No review yet\./]],
    [
      'off',
      { reviews: [review({}, { state: 'failed', failure: 'call_failed' })] },
      [/Off/, /The model could not be reached\.\s*5 days/],
    ],
    [
      'failed',
      { review: true, reviews: [review({}, { state: 'failed', failure: 'unreadable' })] },
      [/Failed/, /answer could not be read\. Istota tries again after a day\./, /Tasks\s*48/],
    ],
    [
      'cut off',
      { review: true, reviews: [review({}, { state: 'failed' })] },
      [/Failed/, /The review was cut off\./],
    ],
    [
      'running',
      { review: true, reviews: [review({}, { state: 'running' })] },
      [/Running/, /The model is still reading\.$/],
    ],
    [
      'a path that stopped',
      { review: true, reviews: [review({ stopped: ['shell', 'web_fetch'] })] },
      [/No longer recorded, though in use before: Programs, WebFetch\./],
    ],
    [
      'no traffic',
      { review: true, reviews: [review({ days: 0, first_day: null, last_day: null })] },
      [/No traffic from .*11.* to .*18[^.]*$/],
    ],
    ['no comments', { review: true, reviews: [review()] }, [/The model had no comments\.$/]],
  ])('says what became of a review: %s', async (_name, over, texts) => {
    api.getAdminTraffic.mockResolvedValue(traffic(over));
    render(Page);
    const card = await reviewCard();
    for (const text of texts) expect(card).toHaveTextContent(text);
  });

  it('shows an earlier review, whose failure is not tried again', async () => {
    const earlier = review(
      { tasks: 7 },
      { id: 59, state: 'failed', failure: 'call_failed', created_at: '2026-10-11T12:00:00Z' },
    );
    api.getAdminTraffic.mockResolvedValue(
      traffic({ review: true, reviews: [review({}, { comments: 1 }), earlier] }),
    );
    render(Page);
    const card = await reviewCard();
    await pick('Review of', formatDate(earlier.created_at, { dateStyle: 'medium' }));
    expect(card).toHaveTextContent(/Failed.*The model could not be reached\.\s*5 days/);
    expect(card).toHaveTextContent(/Tasks\s*7/);
    expect(card).not.toHaveTextContent('tries again');
  });

  it("draws a comment in its finding as text, marked as the model's", async () => {
    const comment = {
      text: 'All 99 of these are <b>ordinary use</b>',
      model: 'model-1',
      at: '2026-10-18T12:00:00Z',
    };
    api.getAdminTraffic.mockResolvedValue(
      traffic({ review: true, reviews: [review()], findings: [finding({ comment })] }),
    );
    render(Page);
    const table = await screen.findByRole('table', { name: 'Findings' });
    await fireEvent.click(within(table).getByRole('button', { name: /^Show details/ }));
    const words = within(table).getByText(/<b>ordinary use<\/b>/);
    expect(words.parentElement).toHaveTextContent(
      /^Comment by the model\s*All 99 of these are <b>ordinary use<\/b>\s*model-1,/,
    );
    expect(await reviewCard()).not.toHaveTextContent('99');
  });

  it('has words for a finding of the review, and names the places of one about several', async () => {
    const evidence = { count: 41, tasks: 12, days: 6, bytes_sent: null };
    const several = finding({
      rule: 'review',
      path: '*',
      destination: '*',
      evidence,
      destinations: ['user/anna', ...Array.from({ length: 11 }, (_, n) => `h${n}.example`)],
    });
    const one = finding({ id: 40, rule: 'review', evidence });
    api.getAdminTraffic.mockResolvedValue(traffic({ findings: [several, one] }));
    render(Page);
    const table = await screen.findByRole('table', { name: 'Findings' });
    await fireEvent.click(
      within(table).getByRole('button', { name: /^Show.* Pattern seen by the model, Several/ }),
    );
    expect(table).toHaveTextContent(
      /Path\s*Several\s*Contacts\s*41\s*Sent\s*—\s*On\s*6 days\s*Found/,
    );
    const places = within(table).getByText('Destinations', { selector: 'dt' }).parentElement!;
    const lines = [...places.querySelectorAll('dd')];
    expect(lines.map((line) => line.textContent)).toEqual([
      'User anna',
      ...Array.from({ length: 9 }, (_, n) => `h${n}.example`),
      'and 2 more',
    ]);
    expect(lines.filter((line) => line.classList.contains('muted'))).toEqual(lines.slice(-1));
    await act(/^Actions for Pattern.*Several/, 'Mark as expected');
    expect(await screen.findByRole('dialog')).toHaveTextContent('a new finding opens');
    await fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    await act(/^Actions for Pattern.*drop/, 'Mark as expected');
    expect(await screen.findByRole('dialog')).toHaveTextContent('does not open a finding');
  });
});
