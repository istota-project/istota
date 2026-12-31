import { afterEach, beforeEach, expect, it, vi } from 'vitest';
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
const grant = (over: Record<string, unknown> = {}) => ({
  user: person('erin'),
  host: 'library.example',
  reason: '',
  approved_by: person('alice'),
  approved_at: '2026-10-03T09:00:00Z',
  ...over,
});
const view = (over: Record<string, unknown> = {}) => ({
  programs_limited: true,
  pending: [pending()],
  approved: [grant()],
  decided: [decision()],
  ...over,
});
const card = async (host: string) =>
  (await screen.findByRole('heading', { name: host })).closest<HTMLElement>('.ui-card')!;

afterEach(cleanup);
beforeEach(() => {
  vi.resetAllMocks();
  api.getAdminNetwork.mockResolvedValue(view());
  api.decideNetworkRequest.mockResolvedValue({ ok: true });
  api.revokeNetworkSite.mockResolvedValue({ ok: true });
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
  const chat = await card('api.tasks.example');
  expect(within(chat).getByText('Reason, written by Istota')).toBeInTheDocument();
  expect(within(chat).getByText('Read <b>tasks</b>')).toBeInTheDocument();
  expect(chat).toHaveTextContent('in a chat');
  const typed = await card('typed.example');
  expect(within(typed).getByText('Reason')).toBeInTheDocument();
  expect(typed).toHaveTextContent('Settings');
  expect(await card('silent.example')).toHaveTextContent('None given');
});

it('shows a stored credential and why the site was denied before', async () => {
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
  const asked = await card('api.tasks.example');
  expect(asked).toHaveTextContent('Yes, for this site');
  expect(asked).toHaveTextContent(/Denied before.*by Alice.*Too broad/s);
  const other = await card('other.example');
  expect(other).not.toHaveTextContent('Denied before');
  expect(other).not.toHaveTextContent('Yes, for this site');
});

it.each([
  ['Approve', 'approve'],
  ['Deny', 'deny'],
])('%s sends the note of its own card and reads the list again', async (label, verdict) => {
  api.getAdminNetwork
    .mockResolvedValueOnce(view({ pending: [pending(), pending({ id: 2, host: 'two.example' })] }))
    .mockResolvedValue(view({ pending: [pending()] }));
  render(Page);
  const asked = await card('two.example');
  const note = within(asked).getByLabelText(/^Note/);
  expect(note).toHaveAttribute('maxlength', '300');
  await fireEvent.input(note, { target: { value: ' Only for the list ' } });
  await fireEvent.click(
    within(asked).getByRole('button', { name: `${label} two.example for Dave` }),
  );
  await waitFor(() =>
    expect(api.decideNetworkRequest).toHaveBeenCalledWith(2, verdict, 'Only for the list'),
  );
  await waitFor(() => expect(screen.queryByRole('heading', { name: 'two.example' })).toBeNull());
  expect(within(await card('api.tasks.example')).getByLabelText(/^Note/)).toHaveValue('');
  expect(notices.notifyError).not.toHaveBeenCalled();
});

it('reports a request another admin settled first, and reads the list again', async () => {
  api.decideNetworkRequest.mockRejectedValue(
    new api.GroupApiError(409, 'already_decided', 'This request is no longer waiting.'),
  );
  api.getAdminNetwork.mockResolvedValueOnce(view()).mockResolvedValue(view({ pending: [] }));
  render(Page);
  await fireEvent.click(await screen.findByRole('button', { name: /^Approve api/ }));
  await waitFor(() =>
    expect(notices.notifyError).toHaveBeenCalledWith('This request is no longer waiting.'),
  );
  expect(await screen.findByText('No requests are waiting.')).toBeInTheDocument();
});

it('keeps the request and its note when the answer could not be sent', async () => {
  api.decideNetworkRequest.mockRejectedValue(new Error('Failed to fetch'));
  render(Page);
  const asked = await card('api.tasks.example');
  await fireEvent.input(within(asked).getByLabelText(/^Note/), { target: { value: 'Fine' } });
  const deny = within(asked).getByRole('button', { name: /^Deny/ });
  await fireEvent.click(deny);
  await waitFor(() => expect(notices.notifyError).toHaveBeenCalledWith('Failed to fetch'));
  await waitFor(() => expect(deny).toBeEnabled());
  expect(within(asked).getByLabelText(/^Note/)).toHaveValue('Fine');
  expect(api.getAdminNetwork).toHaveBeenCalledTimes(1);
});

it('revokes by user and host after a confirmation, also with no request behind it', async () => {
  api.getAdminNetwork
    .mockResolvedValueOnce(view({ approved: [grant({ approved_by: null, approved_at: null })] }))
    .mockResolvedValue(view({ approved: [] }));
  render(Page);
  await fireEvent.click(
    await screen.findByRole('button', { name: 'Actions for library.example, Erin' }),
  );
  await fireEvent.click(await screen.findByRole('menuitem', { name: 'Revoke' }));
  const dialog = await screen.findByRole('dialog', { name: 'Revoke access' });
  expect(dialog).toHaveTextContent('library.example for Erin');
  expect(api.revokeNetworkSite).not.toHaveBeenCalled();
  await fireEvent.click(within(dialog).getByRole('button', { name: 'Revoke' }));
  await waitFor(() =>
    expect(api.revokeNetworkSite).toHaveBeenCalledWith('erin', 'library.example'),
  );
  expect(await screen.findByText('No sites are approved.')).toBeInTheDocument();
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

it('says so where programs are not limited, on the empty page too', async () => {
  api.getAdminNetwork.mockResolvedValue({
    programs_limited: false,
    pending: [],
    approved: [],
    decided: [],
  });
  render(Page);
  expect(await screen.findByText('No requests')).toBeInTheDocument();
  expect(screen.getByRole('note')).toHaveTextContent('Programs are not limited on this install');
  expect(screen.queryByText('Approved')).toBeNull();
});

it('offers to load again after a failed load', async () => {
  api.getAdminNetwork.mockRejectedValueOnce(new Error('API error: 500'));
  render(Page);
  expect(await screen.findByText(/^Could not load/)).toBeInTheDocument();
  await fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
  expect(await card('api.tasks.example')).toBeInTheDocument();
  expect(screen.queryByRole('note')).toBeNull();
});
