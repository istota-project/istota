import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
const notices = vi.hoisted(() => ({ notifyError: vi.fn() }));
vi.mock('@minot/ui/stores/notices', async (importOriginal) => ({
  ...(await importOriginal<object>()),
  notifyError: notices.notifyError,
}));
await fillApiDouble(api, {});
import { AuthError } from '$lib/api';
import Harness from './networkAccessCardHarness.test.svelte';

const job = {
  run_state: 'running',
  digest: 'a'.repeat(64),
  once: false,
  waiting: false,
  reach: 'private',
  settable: true,
  needs_approval: { public: true, open: true },
  prompt: 'Read the news and summarise it.',
  command: '',
  skill: '',
  skill_args: '',
  publish_shared_kv: '',
  publish_shared_kv_trusted: false,
  hidden_characters: false,
};

function subject(overrides = {}) {
  return {
    subject: 'cron:digest',
    kind: 'cron',
    label: 'Scheduled job: digest',
    state: 'limited',
    by_default: null,
    hosts: [],
    skills: [],
    approvals: [],
    job,
    waiting_on: [],
    refused: [],
    ...overrides,
  };
}

const expireSession = vi.fn();
const onChanged = vi.fn();

beforeEach(() => {
  api.addNetworkGrant.mockResolvedValue({ ok: true });
  api.setNetworkJobAccess.mockResolvedValue({ ok: true });
  api.removeNetworkGrant.mockResolvedValue({ ok: true });
  api.dismissNetworkRefusal.mockResolvedValue({ ok: true });
  api.approveNetworkJobMail.mockResolvedValue({ ok: true });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

async function card(name = 'Scheduled job: digest') {
  const heading = await screen.findByRole('heading', { name });
  return within(heading.closest('section') as HTMLElement);
}

function show(...subjects: object[]) {
  render(Harness, { props: { subjects: subjects as never, expireSession, onChanged } });
}

function showSending(sendingMail: string | null, ...subjects: object[]) {
  render(Harness, {
    props: { subjects: subjects as never, expireSession, onChanged, sendingMail },
  });
}

const mailJob = { ...job, send_mail: 'policy', mail_approved: false };

it('asks to let a limited job send mail under the setting, and approves its text', async () => {
  showSending('untrusted', subject({ job: mailJob, refused: [{ entry: 'mail', hits: 1 }] }));
  const view = await card();
  expect(
    view.getByText(/may send mail under your Sending mail setting \(Approve mail to untrusted/),
  ).toBeTruthy();
  expect(view.getByText(/every mail it writes waits for you/)).toBeTruthy();
  await fireEvent.click(view.getByRole('button', { name: 'Let it send mail' }));
  const dialog = await screen.findByRole('dialog');
  expect(within(dialog).getByText(/approving this exact text/)).toBeTruthy();
  expect(within(dialog).getByText('Read the news and summarise it.')).toBeTruthy();
  await fireEvent.click(within(dialog).getByRole('button', { name: 'Approve' }));
  await waitFor(() =>
    expect(api.approveNetworkJobMail).toHaveBeenCalledWith('cron:digest', 'a'.repeat(64)),
  );
  expect(onChanged).toHaveBeenCalled();
});

it('takes an approval back by removing its grant', async () => {
  showSending('off', subject({ job: { ...mailJob, mail_approved: true } }));
  const view = await card();
  expect(view.getByText(/sends mail under your Sending mail setting \(Don't approve/)).toBeTruthy();
  await fireEvent.click(view.getByRole('button', { name: 'Hold its mail again' }));
  await waitFor(() =>
    expect(api.removeNetworkGrant).toHaveBeenCalledWith('cron:digest', `mail:${'a'.repeat(64)}`),
  );
});

it('says nothing to approve where the job is not limited', async () => {
  showSending('untrusted', subject({ state: 'open', job: mailJob }));
  const view = await card();
  expect(view.queryByRole('button', { name: 'Let it send mail' })).toBeNull();
  expect(view.getByText(/which it already does with\s+full access/)).toBeTruthy();
});

it('asks nothing of a job that holds its mail', async () => {
  showSending('untrusted', subject());
  const view = await card();
  expect(view.queryByText(/Sending mail setting/)).toBeNull();
});

it('re-asks after an edit with the diff and approves the new text for mail', async () => {
  showSending(
    'untrusted',
    subject({
      job: mailJob,
      refused: [
        {
          entry: 'mail',
          hits: 1,
          dropped_approval: {
            approved_at: '2026-10-01T09:00:00Z',
            carried_over: false,
            text_changed_at: '2026-10-02T09:00:00Z',
            changes: [{ field: 'send_mail', lines: ['-', '+policy'] }],
          },
        },
      ],
    }),
  );
  const view = await card();
  expect(view.getByText('Mail it sends')).toBeTruthy();
  expect(view.queryByRole('button', { name: 'Let it send mail' })).toBeNull();
  await fireEvent.click(
    view.getByRole('button', {
      name: 'Approve this text for sending mail under your setting',
    }),
  );
  await waitFor(() =>
    expect(api.approveNetworkJobMail).toHaveBeenCalledWith('cron:digest', 'a'.repeat(64)),
  );
  expect(api.setNetworkJobAccess).not.toHaveBeenCalled();
});

it('shows each state in words', async () => {
  show(
    subject({ state: 'open', approvals: ['open:' + 'a'.repeat(64)], job: null }),
    subject({ subject: 'cron:pub', label: 'Scheduled job: pub', state: 'public', job: null }),
    subject({
      subject: 'cron:lim',
      label: 'Scheduled job: lim',
      hosts: ['news.example.com'],
      skills: ['browse'],
      job: null,
    }),
  );
  expect((await card()).getByText('Full access')).toBeInTheDocument();
  expect((await card('Scheduled job: pub')).getByText('Public')).toBeInTheDocument();
  const limited = await card('Scheduled job: lim');
  expect(limited.getByText('Limited')).toBeInTheDocument();
  expect(limited.getByText('news.example.com')).toBeInTheDocument();
  expect(limited.getByText('browse')).toBeInTheDocument();
});

it('names a publish target with the job text it approves', async () => {
  show(
    subject({
      job: { ...job, publish_shared_kv: 'ns/key', publish_shared_kv_trusted: true },
    }),
  );
  const view = await card();
  expect(view.getByText('ns/key')).toBeInTheDocument();
  expect(view.getByText(/marked trusted/)).toBeInTheDocument();
});

it('warns above a refused host, and Add goes through the route', async () => {
  show(
    subject({ refused: [{ entry: 'evil.example', hits: 2, last_seen: '2026-10-30 12:00:00' }] }),
  );
  const view = await card();
  expect(view.getByText(/a page it reads can make it ask/i)).toBeInTheDocument();
  expect(view.getByText('evil.example')).toBeInTheDocument();
  await fireEvent.click(view.getByRole('button', { name: 'Add evil.example' }));
  await waitFor(() =>
    expect(api.addNetworkGrant).toHaveBeenCalledWith('cron:digest', 'evil.example'),
  );
  // An ordinary host asks nothing further.
  expect(screen.queryByRole('dialog')).toBeNull();
  await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
});

it('Dismiss goes through its own route', async () => {
  show(
    subject({ refused: [{ entry: 'evil.example', hits: 1, last_seen: '2026-10-30 12:00:00' }] }),
  );
  const view = await card();
  await fireEvent.click(view.getByRole('button', { name: 'Dismiss evil.example' }));
  await waitFor(() =>
    expect(api.dismissNetworkRefusal).toHaveBeenCalledWith('cron:digest', 'evil.example'),
  );
  expect(api.addNetworkGrant).not.toHaveBeenCalled();
});

it('adds a host by hand and keeps a refusal beside the field', async () => {
  api.addNetworkGrant.mockRejectedValueOnce(
    Object.assign(new Error('A host needs at least two labels.'), { field: 'entry' }),
  );
  show(subject());
  const view = await card();
  const input = view.getByLabelText('Add a host');
  await fireEvent.input(input, { target: { value: 'nope' } });
  await fireEvent.click(view.getByRole('button', { name: 'Add host' }));
  expect(await view.findByText('A host needs at least two labels.')).toBeInTheDocument();
  expect((input as HTMLInputElement).value).toBe('nope');
  expect(notices.notifyError).not.toHaveBeenCalled();

  await fireEvent.input(input, { target: { value: 'news.example.com' } });
  await fireEvent.click(view.getByRole('button', { name: 'Add host' }));
  await waitFor(() =>
    expect(api.addNetworkGrant).toHaveBeenLastCalledWith('cron:digest', 'news.example.com'),
  );
  await waitFor(() => expect((input as HTMLInputElement).value).toBe(''));
});

it('removes an entry, and a failed removal is a notice', async () => {
  api.removeNetworkGrant.mockRejectedValueOnce(new Error('That could not be saved.'));
  show(subject({ hosts: ['news.example.com'] }));
  const view = await card();
  await fireEvent.click(view.getByRole('button', { name: 'Remove news.example.com' }));
  await waitFor(() => expect(notices.notifyError).toHaveBeenCalledWith('That could not be saved.'));
  await fireEvent.click(view.getByRole('button', { name: 'Remove news.example.com' }));
  await waitFor(() =>
    expect(api.removeNetworkGrant).toHaveBeenLastCalledWith('cron:digest', 'news.example.com'),
  );
});

it.each([
  ['browse', /unbounded/i],
  ['devbox', /unbounded/i],
])('a grant of %s goes through a dialog that says it is unbounded', async (name, warning) => {
  show(subject({ refused: [{ entry: `skill:${name}`, hits: 1, last_seen: '2026-10-30' }] }));
  const view = await card();
  await fireEvent.click(view.getByRole('button', { name: `Add skill:${name}` }));
  const dialog = within(await screen.findByRole('dialog'));
  expect(dialog.getByText(warning)).toBeInTheDocument();
  expect(api.addNetworkGrant).not.toHaveBeenCalled();
  await fireEvent.click(dialog.getByRole('button', { name: 'Grant' }));
  await waitFor(() =>
    expect(api.addNetworkGrant).toHaveBeenCalledWith('cron:digest', `skill:${name}`),
  );
});

it('another external skill is added straight away from the list', async () => {
  show(subject());
  const view = await card();
  await fireEvent.click(view.getByText('Add a skill'));
  await fireEvent.click(view.getByRole('button', { name: 'Add skill wordpress', hidden: true }));
  await waitFor(() =>
    expect(api.addNetworkGrant).toHaveBeenCalledWith('cron:digest', 'skill:wordpress'),
  );
  expect(screen.queryByRole('dialog')).toBeNull();
});

it('a skill already granted is not offered', async () => {
  show(subject({ skills: ['wordpress'] }));
  const view = await card();
  expect(view.queryByRole('button', { name: 'Add skill wordpress', hidden: true })).toBeNull();
  expect(view.getByRole('button', { name: 'Add skill browse', hidden: true })).toBeInTheDocument();
});

function accessOption(view: ReturnType<typeof within>, name: string) {
  return view.getByRole('radio', { name, hidden: true });
}

function checked(view: ReturnType<typeof within>, name: string) {
  return accessOption(view, name).getAttribute('aria-checked') === 'true';
}

it('the text an approval covers says how the job answers mail', async () => {
  const precheck = 'istota-skill email watch --account gmail';
  show(subject({ job: { ...job, precheck, mail_posture_effective: 'correspondent' } }));
  const view = await card();
  await fireEvent.click(accessOption(view, 'Full access'));
  const dialog = within(await screen.findByRole('dialog'));
  expect(dialog.getByText(/Answers mail as a correspondent: no memory/)).toBeInTheDocument();
});

it('an explicit owner on a job that would answer as a correspondent says so', async () => {
  const precheck = 'istota-skill email watch --account gmail';
  const owner = {
    ...job,
    precheck,
    mail_posture: 'owner',
    mail_posture_effective: 'owner',
    mail_posture_default: 'correspondent',
  };
  show(subject({ job: owner }));
  const view = await card();
  await fireEvent.click(accessOption(view, 'Full access'));
  const dialog = within(await screen.findByRole('dialog'));
  expect(dialog.getByText(/full context loaded, including your memory/)).toBeInTheDocument();
  expect(dialog.queryByText(/as a correspondent/)).toBeNull();
});

it('the text an approval covers includes the precheck', async () => {
  const precheck = "istota-skill email watch --account gmail --to 'flat+*@example.com'";
  show(subject({ job: { ...job, precheck } }));
  const view = await card();
  await fireEvent.click(accessOption(view, 'Full access'));
  const dialog = within(await screen.findByRole('dialog'));
  expect(dialog.getByText(precheck)).toBeInTheDocument();
  expect(dialog.getByText(job.prompt)).toBeInTheDocument();
});

it('full access shows the whole text and sends the digest the page rendered', async () => {
  show(subject());
  const view = await card();
  await fireEvent.click(accessOption(view, 'Full access'));
  const dialog = within(await screen.findByRole('dialog'));
  expect(dialog.getByText(/unbounded/i)).toBeInTheDocument();
  expect(dialog.getByText(job.prompt)).toBeInTheDocument();
  expect(api.setNetworkJobAccess).not.toHaveBeenCalled();
  await fireEvent.click(dialog.getByRole('button', { name: 'Approve' }));
  await waitFor(() =>
    expect(api.setNetworkJobAccess).toHaveBeenCalledWith('cron:digest', 'open', job.digest),
  );
});

it('public is offered to a job that did not ask, and says what it loses', async () => {
  show(subject());
  const view = await card();
  await fireEvent.click(accessOption(view, 'Public'));
  const dialog = within(await screen.findByRole('dialog'));
  expect(dialog.getByText(/no memory, no files/)).toBeInTheDocument();
  expect(dialog.getByText(job.prompt)).toBeInTheDocument();
  await fireEvent.click(dialog.getByRole('button', { name: 'Approve' }));
  await waitFor(() =>
    expect(api.setNetworkJobAccess).toHaveBeenCalledWith('cron:digest', 'public', job.digest),
  );
});

it('a choice the operator covers says no approval is involved', async () => {
  show(subject({ job: { ...job, needs_approval: { public: false, open: true } } }));
  const view = await card();
  await fireEvent.click(accessOption(view, 'Public'));
  const dialog = within(await screen.findByRole('dialog'));
  expect(dialog.getByText(/without approval/)).toBeInTheDocument();
  await fireEvent.click(dialog.getByRole('button', { name: 'Change access' }));
  await waitFor(() =>
    expect(api.setNetworkJobAccess).toHaveBeenCalledWith('cron:digest', 'public', job.digest),
  );
});

it('the control shows what the job runs as, including by default', async () => {
  show(subject({ by_default: 'public' }));
  const view = await card();
  expect(checked(view, 'Public')).toBe(true);
  expect(checked(view, 'Limited')).toBe(false);
});

it('cancelling leaves the control on what the job runs as', async () => {
  show(subject());
  const view = await card();
  await fireEvent.click(accessOption(view, 'Full access'));
  const dialog = within(await screen.findByRole('dialog'));
  await fireEvent.click(dialog.getByRole('button', { name: 'Cancel' }));
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  expect(checked(view, 'Limited')).toBe(true);
  expect(checked(view, 'Full access')).toBe(false);
  expect(api.setNetworkJobAccess).not.toHaveBeenCalled();
});

it('limited needs no dialog, since it reaches less', async () => {
  show(subject({ state: 'open', approvals: ['open:' + job.digest] }));
  const view = await card();
  await fireEvent.click(accessOption(view, 'Limited'));
  expect(screen.queryByRole('dialog')).toBeNull();
  await waitFor(() =>
    expect(api.setNetworkJobAccess).toHaveBeenCalledWith('cron:digest', 'limited', job.digest),
  );
  await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
});

it('limited refused over the file still reloads, since the approval can be gone', async () => {
  api.setNetworkJobAccess.mockRejectedValueOnce(new Error('CRON.md could not be changed.'));
  show(subject({ state: 'open' }));
  const view = await card();
  await fireEvent.click(accessOption(view, 'Limited'));
  await waitFor(() =>
    expect(notices.notifyError).toHaveBeenCalledWith('CRON.md could not be changed.'),
  );
  expect(onChanged).toHaveBeenCalledTimes(1);
});

it('a refused choice stays in the dialog and the page reloads the text', async () => {
  api.setNetworkJobAccess.mockRejectedValueOnce(
    new Error("This job's text has changed. Reload the page and read it again."),
  );
  show(subject());
  const view = await card();
  await fireEvent.click(accessOption(view, 'Full access'));
  const dialog = within(await screen.findByRole('dialog'));
  await fireEvent.click(dialog.getByRole('button', { name: 'Approve' }));
  expect(await dialog.findByText(/text has changed/)).toBeInTheDocument();
  await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
});

it('a request from the job can still be dismissed', async () => {
  show(subject({ refused: [{ entry: 'public', hits: 1, last_seen: '2026-10-30' }] }));
  const view = await card();
  expect(view.getByText('This job asks for public access.')).toBeInTheDocument();
  await fireEvent.click(view.getByRole('button', { name: 'Dismiss public' }));
  await waitFor(() =>
    expect(api.dismissNetworkRefusal).toHaveBeenCalledWith('cron:digest', 'public'),
  );
});

it('a module job has no access to choose', async () => {
  show(subject({ job: { ...job, settable: false } }));
  const view = await card();
  expect(view.queryByRole('radio', { name: 'Public', hidden: true })).toBeNull();
});

it('a subject with no job has no access to choose', async () => {
  show(subject({ subject: 'assignment:7', kind: 'assignment', label: 'Assignment 7', job: null }));
  const view = await card('Assignment 7');
  expect(view.queryByRole('radio', { name: 'Full access', hidden: true })).toBeNull();
  expect(view.getByLabelText('Add a host')).toBeInTheDocument();
});

it('a name and a host are drawn as text', async () => {
  show(
    subject({
      subject: 'cron:<img src=x onerror=alert(1)>',
      label: 'Scheduled job: <img src=x onerror=alert(1)>',
      refused: [{ entry: 'evil.example', hits: 1, last_seen: '2026-10-30' }],
    }),
  );
  await screen.findByText(/Scheduled job: <img/);
  expect(document.querySelector('img[src="x"]')).toBeNull();
});

it('says what a waiting one-time job needs, a dismissed request included', async () => {
  show(
    subject({
      job: { ...job, once: true, waiting: true },
      waiting_on: ['news.example.com'],
    }),
  );
  expect(await screen.findByText(/will not run until you approve/)).toBeTruthy();
  expect(screen.getByText('news.example.com')).toBeTruthy();
});

it('says a job runs on full access where the deployment needs no approval', async () => {
  show(subject({ by_default: 'open' }));
  const badge = await screen.findByTitle(/operator's default/);
  expect(badge).toHaveTextContent(/^Full access$/);
  expect(screen.getByText(/your browser profile, every skill/)).toBeTruthy();
  // #1335: the listed hosts still apply to its shell commands under full access.
  expect(screen.getByText(/hosts listed here are what its shell commands can reach/)).toBeTruthy();
});

it('says a public job runs with no approval and its text was not reviewed', async () => {
  show(subject({ by_default: 'public', job: { ...job, reach: 'public' } }));
  const badge = await screen.findByTitle(/operator's default/);
  expect(badge).toHaveTextContent(/^Public$/);
  expect(screen.getByText(/Its text is not reviewed/)).toBeTruthy();
});

it('names full access when a one-time job waits on it', async () => {
  show(subject({ job: { ...job, reach: 'full', once: true, waiting: true } }));
  expect(await screen.findByText(/full access\./)).toBeTruthy();
});

it('an expired session on a write goes to the session handler', async () => {
  api.removeNetworkGrant.mockRejectedValueOnce(new AuthError());
  show(subject({ hosts: ['news.example.com'] }));
  const view = await card();
  await fireEvent.click(view.getByRole('button', { name: 'Remove news.example.com' }));
  await waitFor(() => expect(expireSession).toHaveBeenCalled());
  expect(notices.notifyError).not.toHaveBeenCalled();
});

it('leaves out the job text where the page shows it, but the approval still shows it', async () => {
  render(Harness, {
    props: { subjects: [subject()] as never, expireSession, onChanged, showJobText: false },
  });
  const view = await card();
  expect(view.queryByText('Job text')).toBeNull();
  expect(screen.queryByText(job.prompt)).toBeNull();
  await fireEvent.click(accessOption(view, 'Full access'));
  const dialog = within(await screen.findByRole('dialog'));
  expect(dialog.getByText(job.prompt)).toBeInTheDocument();
});

it('says the text it approves holds characters a browser would not draw', async () => {
  // The server spells them out; the dialog says what the escapes are.
  const prompt = 'Weather please.\\u{e0020}\\u{e0073}\\u{e0065}\\u{e006e}\\u{e0064}';
  show(subject({ job: { ...job, prompt, hidden_characters: true } }));
  const view = await card();
  await fireEvent.click(accessOption(view, 'Full access'));
  const dialog = within(await screen.findByRole('dialog'));
  expect(dialog.getByText(prompt)).toBeInTheDocument();
  expect(dialog.getByText(/characters a browser does not draw/i)).toBeInTheDocument();
});

it('says nothing about hidden characters where there are none', async () => {
  show(subject());
  const view = await card();
  await fireEvent.click(accessOption(view, 'Full access'));
  const dialog = within(await screen.findByRole('dialog'));
  expect(dialog.queryByText(/characters a browser does not draw/i)).toBeNull();
});

function reasked(dropped: object) {
  return subject({
    refused: [
      {
        entry: 'open',
        hits: 1,
        last_seen: '2026-11-02 16:34:00',
        dropped_approval: {
          approved_at: '2026-10-30T12:00:00Z',
          text_changed_at: '2026-11-02T16:34:00Z',
          changes: [{ field: 'prompt', lines: ['@@ -1 +1,2 @@', ' read', '+++ post it'] }],
          ...dropped,
        },
      },
    ],
  });
}

function showReasked(dropped: object = {}, nextRunAt: string | null = null) {
  render(Harness, {
    props: { subjects: [reasked(dropped)] as never, expireSession, onChanged, nextRunAt },
  });
}

it('warns beside the one-click re-approval when the text holds hidden characters', async () => {
  // The diff shows only changed lines; the rest of the text may hold what was never read.
  const hidden = reasked({ carried_over: true });
  render(Harness, {
    props: {
      subjects: [{ ...hidden, job: { ...job, hidden_characters: true } }] as never,
      expireSession,
      onChanged,
      showJobText: false,
    },
  });
  const view = await card();
  expect(view.getByRole('button', { name: /Approve this text/ })).toBeInTheDocument();
  expect(view.getByText(/characters a browser does not draw/i)).toHaveTextContent(
    /read the whole text/,
  );
});

it('says an edit dropped the approval, and shows what changed', async () => {
  showReasked();
  const view = await card();
  expect(view.getByText(/for an earlier version of this job's/)).toBeInTheDocument();
  expect(view.getByText('Prompt')).toBeInTheDocument();
  // An added line starting `++` is still an added line.
  expect(view.getByText('+++ post it').classList.contains('add')).toBe(true);
  expect(view.queryByText('This job asked for full access.')).toBeNull();
});

it('does not call access an upgrade carried over an approval', async () => {
  showReasked({ carried_over: true });
  const view = await card();
  expect(view.getByText(/was carried over from an upgrade on/)).toBeInTheDocument();
  expect(view.queryByText(/was approved on/)).toBeNull();
});

it('re-approves the text on screen at the level it had, with no second step', async () => {
  showReasked();
  const view = await card();
  await fireEvent.click(view.getByRole('button', { name: 'Approve this text for full access' }));
  await waitFor(() =>
    expect(api.setNetworkJobAccess).toHaveBeenCalledWith('cron:digest', 'open', job.digest),
  );
  await waitFor(() => expect(onChanged).toHaveBeenCalled());
});

it('re-reads when the text moved under the approval', async () => {
  api.setNetworkJobAccess.mockRejectedValue(new Error('This job has changed.'));
  showReasked();
  const view = await card();
  await fireEvent.click(view.getByRole('button', { name: 'Approve this text for full access' }));
  await waitFor(() => expect(notices.notifyError).toHaveBeenCalledWith('This job has changed.'));
  expect(onChanged).toHaveBeenCalled();
});

it('says what the next run will do without the approval', async () => {
  showReasked({}, '2026-11-03T07:15:00Z');
  expect((await card()).getByText(/will run\s+limited/)).toBeInTheDocument();
});

it('says nothing about a next run a job is not going to make', async () => {
  showReasked();
  expect((await card()).queryByText(/will run/)).toBeNull();
});

it('offers no shortcut for a change too long to show', async () => {
  showReasked({ changes: null });
  const view = await card();
  expect(view.getByText(/too long to compare/)).toBeInTheDocument();
  expect(view.queryByRole('button', { name: /Approve this text/ })).toBeNull();
});

it('says when the text is back to what was approved', async () => {
  showReasked({ changes: [] });
  const view = await card();
  expect(view.getByText('The text is back to what you approved.')).toBeInTheDocument();
  expect(view.getByRole('button', { name: /Approve this text/ })).toBeInTheDocument();
});

it('leaves a plain request as it was', async () => {
  show(subject({ refused: [{ entry: 'open', hits: 1, last_seen: '2026-11-02 16:34:00' }] }));
  const view = await card();
  expect(view.getByText('This job asked for full access.')).toBeInTheDocument();
  expect(view.queryByRole('button', { name: /Approve this text/ })).toBeNull();
});

it('leaves the state of the job to the page', async () => {
  show(subject({ job: { ...job, run_state: 'suspended' } }));
  const view = await card();
  expect(view.queryByText('Suspended')).toBeNull();
  expect(view.queryByText('!cron enable')).toBeNull();
  cleanup();
  show(subject({ job: { ...job, run_state: 'disabled' } }));
  const off = await card();
  expect(off.queryByText('Disabled')).toBeNull();
  expect(off.queryByText(/does not run/)).toBeNull();
});

describe('declared requests apart from refused ones (#1336)', () => {
  const declared = (entry: string) => ({
    entry,
    hits: 1,
    last_seen: '2026-12-20',
    origin: 'declared',
  });
  const runtime = (entry: string) => ({
    entry,
    hits: 1,
    last_seen: '2026-12-20',
    origin: 'runtime',
  });

  beforeEach(() => {
    api.decideNetworkDeclared.mockResolvedValue({ ok: true });
  });

  it('splits the two, with Approve and Deny for what the job declared', async () => {
    show(subject({ refused: [declared('news.example.com'), runtime('page-chose.example.net')] }));
    const view = await card();
    expect(view.getByRole('heading', { name: 'Declared by this job' })).toBeInTheDocument();
    expect(view.getByRole('heading', { name: 'Refused while running' })).toBeInTheDocument();
    expect(view.getByRole('button', { name: 'Add page-chose.example.net' })).toBeInTheDocument();
    expect(view.queryByRole('button', { name: 'Add news.example.com' })).toBeNull();
    await fireEvent.click(view.getByRole('button', { name: 'Approve news.example.com' }));
    await waitFor(() =>
      expect(api.addNetworkGrant).toHaveBeenCalledWith('cron:digest', 'news.example.com'),
    );
    await fireEvent.click(view.getByRole('button', { name: 'Deny news.example.com' }));
    await waitFor(() =>
      expect(api.dismissNetworkRefusal).toHaveBeenCalledWith('cron:digest', 'news.example.com'),
    );
    // One declared entry needs no Approve all.
    expect(view.queryByRole('button', { name: 'Approve all' })).toBeNull();
  });

  it('approves every declared entry at once, and never a refused one', async () => {
    show(
      subject({
        refused: [
          declared('news.example.com'),
          declared('api.example.com'),
          runtime('page-chose.example.net'),
        ],
      }),
    );
    const view = await card();
    await fireEvent.click(view.getByRole('button', { name: 'Approve all' }));
    const dialog = within(await screen.findByRole('dialog'));
    expect(dialog.getByText('news.example.com')).toBeInTheDocument();
    expect(dialog.queryByText('page-chose.example.net')).toBeNull();
    expect(dialog.queryByText(/approving this exact text/)).toBeNull();
    await fireEvent.click(dialog.getByRole('button', { name: 'Approve all' }));
    await waitFor(() =>
      expect(api.decideNetworkDeclared).toHaveBeenCalledWith(
        'cron:digest',
        'approve',
        ['news.example.com', 'api.example.com'],
        'a'.repeat(64),
      ),
    );
    await waitFor(() => expect(onChanged).toHaveBeenCalled());
  });

  it('shows the text and the reach warning when the set raises the reach', async () => {
    show(subject({ refused: [declared('open'), declared('news.example.com')] }));
    const view = await card();
    expect(view.queryByText('This job asked for full access.')).toBeNull();
    await fireEvent.click(view.getByRole('button', { name: 'Approve all' }));
    const dialog = within(await screen.findByRole('dialog'));
    expect(dialog.getByText('Full access')).toBeInTheDocument();
    expect(dialog.getByText(/Full access is unbounded/)).toBeInTheDocument();
    expect(dialog.getByText(/approving this exact text/)).toBeInTheDocument();
    expect(dialog.getByText('Read the news and summarise it.')).toBeInTheDocument();
  });

  it('warns of an unbounded skill in the set', async () => {
    show(subject({ refused: [declared('skill:browse'), declared('news.example.com')] }));
    const view = await card();
    await fireEvent.click(view.getByRole('button', { name: 'Approve all' }));
    const dialog = within(await screen.findByRole('dialog'));
    expect(dialog.getByText(/With browse, it can send what it holds/)).toBeInTheDocument();
  });

  it('keeps the page in step when the set moved, and says so', async () => {
    api.decideNetworkDeclared.mockRejectedValue(new Error("This job's requests have changed."));
    show(subject({ refused: [declared('news.example.com'), declared('api.example.com')] }));
    const view = await card();
    await fireEvent.click(view.getByRole('button', { name: 'Approve all' }));
    const dialog = within(await screen.findByRole('dialog'));
    await fireEvent.click(dialog.getByRole('button', { name: 'Approve all' }));
    expect(await dialog.findByText(/requests have changed/)).toBeInTheDocument();
    expect(onChanged).toHaveBeenCalled();
  });

  it('denies every declared entry at once', async () => {
    show(
      subject({
        refused: [declared('open'), declared('news.example.com'), runtime('x.example.net')],
      }),
    );
    const view = await card();
    await fireEvent.click(view.getByRole('button', { name: 'Deny all' }));
    await waitFor(() =>
      expect(api.decideNetworkDeclared).toHaveBeenCalledWith(
        'cron:digest',
        'deny',
        ['open', 'news.example.com'],
        '',
      ),
    );
  });

  it('lets a re-asked access request be denied on its own', async () => {
    const reasked = {
      ...declared('open'),
      dropped_approval: {
        approved_at: '2026-12-19T10:00:00Z',
        carried_over: false,
        text_changed_at: '2026-12-20T09:00:00Z',
        changes: [{ field: 'prompt', lines: ['-old', '+new'] }],
      },
    };
    show(subject({ refused: [reasked] }));
    const view = await card();
    await fireEvent.click(view.getByRole('button', { name: 'Deny Full access' }));
    await waitFor(() =>
      expect(api.dismissNetworkRefusal).toHaveBeenCalledWith('cron:digest', 'open'),
    );
  });

  it('opens the access dialog to approve a declared reach on its own', async () => {
    show(subject({ refused: [declared('open')] }));
    const view = await card();
    await fireEvent.click(view.getByRole('button', { name: 'Approve Full access' }));
    const dialog = within(await screen.findByRole('dialog'));
    expect(dialog.getByText(/Full access is unbounded/)).toBeInTheDocument();
  });
});
