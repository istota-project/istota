import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);
const identity = vi.hoisted(() => ({
  user: { username: 'carol', features: { assignments: true } },
  expireSession: vi.fn(),
}));
vi.mock('$lib/userContext', () => ({ getCurrentUser: () => identity }));
// The real store arms auto-dismiss timers that outlive the test.
const notices = vi.hoisted(() => ({ notify: vi.fn(), notifyError: vi.fn() }));
vi.mock('@minot/ui/stores/notices', () => notices);
import ChatNetworkCard from './ChatNetworkCard.svelte';

const view = (over: Record<string, unknown> = {}) => ({
  approved: [{ host: 'api.recipes.example', approved_at: '2026-10-03T09:00:00Z', blocked: false }],
  pending: [
    {
      id: 7,
      host: 'api.podcasts.example',
      reason: 'Look up <b>new</b> episodes',
      created_at: '2026-10-10T09:00:00Z',
    },
  ],
  denied: [
    {
      id: 5,
      host: 'uploads.print.example',
      note: 'Send them by mail instead',
      decided_at: '2026-10-02T09:00:00Z',
    },
  ],
  ...over,
});
const refusal = (status: number, message: string, field: string | null = null) =>
  Object.assign(new Error(message), { status, field });
const row = async (host: string) => (await screen.findByText(host)).closest('tr')!;
async function choose(host: string, action: string) {
  await fireEvent.click(await screen.findByRole('button', { name: `Actions for ${host}` }));
  await fireEvent.click(await screen.findByRole('menuitem', { name: action }));
}
async function ask(host: string, reason = '') {
  await fireEvent.click(await screen.findByRole('button', { name: 'Ask for a site' }));
  const dialog = await screen.findByRole('dialog', { name: 'Ask for a site' });
  await fireEvent.input(within(dialog).getByLabelText('Site'), { target: { value: host } });
  await fireEvent.input(within(dialog).getByLabelText(/^Reason/), { target: { value: reason } });
  await fireEvent.click(within(dialog).getByRole('button', { name: 'Send request' }));
  return dialog;
}

afterEach(cleanup);
beforeEach(() => {
  vi.resetAllMocks();
  api.getChatNetwork.mockResolvedValue(view());
  api.askForChatSite.mockResolvedValue({ ok: true, status: 'requested' });
  api.withdrawChatSite.mockResolvedValue({ ok: true });
  api.removeChatSite.mockResolvedValue({ ok: true });
});

it('lists each site with its state, what was said about it and what can be done', async () => {
  render(ChatNetworkCard);
  const waiting = await row('api.podcasts.example');
  expect(waiting).toHaveTextContent('Waiting');
  expect(waiting).toHaveTextContent('Look up <b>new</b> episodes');
  expect(await row('api.recipes.example')).toHaveTextContent('Approved');
  const denied = await row('uploads.print.example');
  expect(denied).toHaveTextContent('Denied');
  expect(denied).toHaveTextContent('Send them by mail instead');
  expect(within(denied).queryByRole('button')).toBeNull();
  expect(screen.getByText(/^Reading web pages/)).toHaveTextContent(
    'Scheduled jobs and assignments are approved on their own pages.',
  );
});

it('says that an administrator blocked an approved site, which can still be removed', async () => {
  const site = (host: string, blocked: boolean) => ({ host, approved_at: null, blocked });
  api.getChatNetwork.mockResolvedValue(
    view({
      approved: [site('ads.example', true), site('fine.example', false)],
      pending: [],
      denied: [],
    }),
  );
  render(ChatNetworkCard);
  const blocked = await row('ads.example');
  expect(blocked).toHaveTextContent('Blocked');
  expect(blocked).not.toHaveTextContent('Approved');
  expect(blocked).toHaveTextContent('An administrator blocked this site.');
  const fine = await row('fine.example');
  expect(fine).toHaveTextContent('Approved');
  expect(fine).not.toHaveTextContent('locked');
  await choose('ads.example', 'Remove');
  expect(await screen.findByRole('dialog', { name: 'Remove site' })).toBeInTheDocument();
});

it('leaves out a denial that a later request, approval or denial has overtaken', async () => {
  const denial = (id: number, host: string, note = '') => ({
    id,
    host,
    note,
    decided_at: '2026-10-01T09:00:00Z',
  });
  api.getChatNetwork.mockResolvedValue(
    view({
      denied: [
        denial(6, 'twice.example', 'The newer note'),
        denial(4, 'api.podcasts.example'),
        denial(3, 'twice.example', 'The older note'),
        denial(2, 'api.recipes.example'),
      ],
    }),
  );
  render(ChatNetworkCard);
  expect(await row('twice.example')).toHaveTextContent('The newer note');
  // The header and one row for each of the three sites.
  expect(screen.getAllByRole('row')).toHaveLength(4);
});

it('asks for a site and reads the list again', async () => {
  api.getChatNetwork
    .mockResolvedValueOnce(view({ approved: [], pending: [], denied: [] }))
    .mockResolvedValue(view());
  render(ChatNetworkCard);
  expect(await screen.findByText(/^No sites yet/)).toBeInTheDocument();
  await fireEvent.click(screen.getByRole('button', { name: 'Ask for a site' }));
  const dialog = await screen.findByRole('dialog');
  expect(within(dialog).getByRole('button', { name: 'Send request' })).toBeDisabled();
  expect(within(dialog).getByLabelText(/^Reason/)).toHaveAttribute('maxlength', '300');
  await fireEvent.input(within(dialog).getByLabelText('Site'), {
    target: { value: ' api.podcasts.example ' },
  });
  await fireEvent.click(within(dialog).getByRole('button', { name: 'Send request' }));
  await waitFor(() => expect(api.askForChatSite).toHaveBeenCalledWith('api.podcasts.example', ''));
  expect(await row('api.podcasts.example')).toHaveTextContent('Waiting');
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  expect(notices.notify).not.toHaveBeenCalled();
});

it('says so when the site was already waiting', async () => {
  api.askForChatSite.mockResolvedValue({ ok: true, status: 'already_requested' });
  render(ChatNetworkCard);
  await ask('api.podcasts.example', 'Again');
  await waitFor(() =>
    expect(notices.notify).toHaveBeenCalledWith(expect.stringMatching(/already waiting/)),
  );
});

it('puts a refused site beside its field and any other refusal in the dialog', async () => {
  api.askForChatSite
    .mockRejectedValueOnce(refusal(400, 'Name one public host.', 'host'))
    .mockRejectedValueOnce(refusal(409, 'Your chats can already reach that host.'));
  render(ChatNetworkCard);
  const dialog = await ask('http://localhost', 'For my list');
  const site = within(dialog).getByLabelText('Site');
  await waitFor(() => expect(site).toHaveAttribute('aria-invalid', 'true'));
  expect(within(dialog).getByText('Name one public host.')).toBeInTheDocument();
  expect(within(dialog).queryByRole('alert')).toBeNull();

  await fireEvent.input(site, { target: { value: 'api.recipes.example' } });
  await fireEvent.click(within(dialog).getByRole('button', { name: 'Send request' }));
  expect(await within(dialog).findByRole('alert')).toHaveTextContent(
    'Your chats can already reach that host.',
  );
  expect(within(dialog).queryByText('Name one public host.')).toBeNull();
  expect(within(dialog).getByLabelText(/^Reason/)).toHaveValue('For my list');
  expect(notices.notifyError).not.toHaveBeenCalled();
});

it('withdraws a request', async () => {
  api.getChatNetwork
    .mockResolvedValueOnce(view())
    .mockResolvedValue(view({ pending: [], denied: [] }));
  render(ChatNetworkCard);
  await choose('api.podcasts.example', 'Withdraw');
  await waitFor(() => expect(api.withdrawChatSite).toHaveBeenCalledWith(7));
  await waitFor(() => expect(screen.queryByText('api.podcasts.example')).toBeNull());
});

it('reports a request an admin settled first, and reads the list again', async () => {
  api.withdrawChatSite.mockRejectedValue(refusal(409, 'This request is no longer waiting.'));
  api.getChatNetwork.mockResolvedValueOnce(view()).mockResolvedValue(view({ pending: [] }));
  render(ChatNetworkCard);
  await choose('api.podcasts.example', 'Withdraw');
  await waitFor(() =>
    expect(notices.notifyError).toHaveBeenCalledWith('This request is no longer waiting.'),
  );
  await waitFor(() => expect(screen.queryByText('api.podcasts.example')).toBeNull());
});

it('removes an approved site after a confirmation', async () => {
  api.getChatNetwork
    .mockResolvedValueOnce(view({ pending: [], denied: [] }))
    .mockResolvedValue(view({ approved: [], pending: [], denied: [] }));
  render(ChatNetworkCard);
  await choose('api.recipes.example', 'Remove');
  const dialog = await screen.findByRole('dialog', { name: 'Remove site' });
  expect(dialog).toHaveTextContent('api.recipes.example');
  expect(api.removeChatSite).not.toHaveBeenCalled();
  await fireEvent.click(within(dialog).getByRole('button', { name: 'Remove' }));
  await waitFor(() => expect(api.removeChatSite).toHaveBeenCalledWith('api.recipes.example'));
  expect(await screen.findByText(/^No sites yet/)).toBeInTheDocument();
});

it('offers to load again after a failed load, and nothing to ask with until then', async () => {
  api.getChatNetwork.mockRejectedValueOnce(new Error('API error: 500'));
  render(ChatNetworkCard);
  expect(await screen.findByRole('alert')).toHaveTextContent(/^Could not load/);
  expect(screen.queryByRole('button', { name: 'Ask for a site' })).toBeNull();
  await fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
  expect(await row('api.recipes.example')).toBeInTheDocument();
});

it('ends the session on a dialog send that finds none', async () => {
  api.askForChatSite.mockRejectedValue(new api.AuthError());
  render(ChatNetworkCard);
  const dialog = await ask('api.podcasts.example');
  await waitFor(() => expect(identity.expireSession).toHaveBeenCalled());
  expect(within(dialog).queryByRole('alert')).toBeNull();
});
