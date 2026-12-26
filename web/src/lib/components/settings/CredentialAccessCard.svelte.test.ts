import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api, {});
import Harness from './credentialAccessCardHarness.test.svelte';

const digest = 'a'.repeat(64);
const offered = [
  { name: 'portal', hosts: ['portal.example'] },
  { name: 'shop', hosts: ['shop.example'] },
];

function subject(overrides = {}) {
  return {
    subject: 'assignment:41',
    kind: 'assignment',
    label: 'Assignment 41',
    state: 'limited',
    by_default: null,
    hosts: [],
    skills: [],
    approvals: [],
    credentials: [],
    credentials_unavailable: '',
    job: null,
    waiting_on: [],
    refused: [],
    ...overrides,
  };
}

const jobSubject = (overrides = {}) =>
  subject({
    subject: 'cron:digest',
    kind: 'cron',
    job: { digest, prompt: 'Read the portal.', hidden_characters: false },
    ...overrides,
  });

const onChanged = vi.fn();

beforeEach(() => {
  api.approveNetworkCredential.mockResolvedValue({ ok: true });
  api.removeNetworkGrant.mockResolvedValue({ ok: true });
  api.dismissNetworkRefusal.mockResolvedValue({ ok: true });
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

function show(value: object, credentials: object | null = offered) {
  render(Harness, {
    props: { subject: value as never, offered: credentials as never, onChanged },
  });
}
const click = (name: string) => fireEvent.click(screen.getByRole('button', { name }));

it('adds one to an assignment only after the confirmation, with no digest', async () => {
  show(subject());
  await click('Add portal');
  expect(api.approveNetworkCredential).not.toHaveBeenCalled();
  const dialog = await screen.findByRole('dialog');
  expect(within(dialog).getByText(/only sent to portal.example/)).toBeTruthy();
  await fireEvent.click(within(dialog).getByRole('button', { name: 'Approve' }));
  await waitFor(() =>
    expect(api.approveNetworkCredential).toHaveBeenCalledWith('assignment:41', 'portal', ''),
  );
  expect(onChanged).toHaveBeenCalled();
});

it('says that one without a site is read, and names no site', async () => {
  show(subject(), [...offered, { name: 'signing_key', hosts: [] }]);
  await click('Add signing_key');
  const dialog = await screen.findByRole('dialog');
  expect(within(dialog).getByText(/It reads signing_key itself/)).toBeTruthy();
  expect(within(dialog).queryByText(/only sent to/)).toBeNull();
});

it('approves a request for the job text it shows, with what changed since', async () => {
  show(
    jobSubject({
      refused: [
        {
          entry: 'credential:portal',
          dropped_approval: {
            approved_at: '2026-12-01T00:00:00Z',
            text_changed_at: '2026-12-02T00:00:00Z',
            carried_over: false,
            changes: [{ field: 'prompt', lines: ['-Old words.', '+Read the portal.'] }],
          },
        },
      ],
    }),
  );
  expect(screen.getByText(/needs approving again/)).toBeTruthy();
  await click('Approve portal');
  const dialog = await screen.findByRole('dialog');
  expect(within(dialog).getByText('Read the portal.')).toBeTruthy();
  expect(within(dialog).getByText(/Old words/)).toBeTruthy();
  await fireEvent.click(within(dialog).getByRole('button', { name: 'Approve' }));
  await waitFor(() =>
    expect(api.approveNetworkCredential).toHaveBeenCalledWith('cron:digest', 'portal', digest),
  );
});

it('cannot approve a name the owner has not stored, and can dismiss it', async () => {
  show(subject({ refused: [{ entry: 'credential:nothing' }, { entry: 'news.example' }] }));
  expect(screen.getByText('You have no stored credential with this name.')).toBeTruthy();
  expect(screen.queryByRole('button', { name: 'Approve nothing' })).toBeNull();
  expect(screen.queryByText('news.example')).toBeNull();
  await click('Dismiss nothing');
  await waitFor(() =>
    expect(api.dismissNetworkRefusal).toHaveBeenCalledWith('assignment:41', 'credential:nothing'),
  );
});

it('takes one back by name', async () => {
  show(subject({ credentials: ['portal'] }));
  expect(screen.queryByRole('button', { name: 'Add portal' })).toBeNull();
  await click('Remove portal');
  await waitFor(() =>
    expect(api.removeNetworkGrant).toHaveBeenCalledWith('assignment:41', 'credential:portal'),
  );
});

it('says why a job with a room has none here, and offers nothing', () => {
  show(jobSubject({ credentials_unavailable: 'This job has a room.' }));
  expect(screen.getByText('This job has a room.')).toBeTruthy();
  expect(screen.queryByRole('button')).toBeNull();
});

it('draws nothing where no approval is checked', () => {
  show(subject(), null);
  expect(screen.queryByText('Credentials')).toBeNull();
});
