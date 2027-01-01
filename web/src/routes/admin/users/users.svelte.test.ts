import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);
vi.mock('$app/paths', () => ({ base: '/istota' }));
const notices = vi.hoisted(() => ({ notifyError: vi.fn() }));
vi.mock('@minot/ui/stores/notices', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@minot/ui/stores/notices')>()),
  notifyError: notices.notifyError,
}));
import Page from './+page.svelte';

const rows = [
  {
    user_id: 'Legacy.User',
    display_name: 'Legacy',
    state: 'nextcloud_only',
    identity: null,
    is_admin: false,
  },
  {
    user_id: 'bob',
    display_name: 'Bob',
    state: 'passwordless',
    identity: { email: 'bob@example.com', disabled: false, last_login_at: null },
    is_admin: false,
  },
  {
    user_id: 'alice',
    display_name: 'Alice',
    state: 'password_set',
    identity: { email: 'alice@example.com', disabled: false, last_login_at: null },
    is_admin: true,
  },
];
// Just enough of the editor's payload for it to render; its own behaviour is
// adminUserModal.svelte.test.ts's subject.
const editorDetail = (userId: string) => ({
  user_id: userId,
  is_admin: false,
  identity: null,
  profile: {
    display_name: userId[0].toUpperCase() + userId.slice(1),
    timezone: 'UTC',
    email_addresses: [],
    trusted_email_senders: [],
    quiet_email_senders: [],
    outbound_approval: '',
    disabled_skills: [],
    disabled_modules: [],
    max_foreground_workers: 0,
    max_background_workers: 0,
    sms_phone_number: '',
  },
  channels: { log_channel: '', alerts_channel: '' },
  whatsapp: { number: '', status: 'unbound', identity: null, provider: null, last_seen_at: null },
  managed: [],
  options: {
    modules: [],
    skills: [],
    correspondent_scopes: ['web'],
    correspondent_default_scopes: ['email'],
    outbound_approval: ['', 'off', 'outside_threads', 'untrusted', 'all'],
    outbound_approval_floor: 'untrusted',
    email_enabled: true,
    email_login_enabled: true,
    sms_enabled: false,
    whatsapp_enabled: false,
  },
});
afterEach(cleanup);
beforeEach(() => {
  vi.clearAllMocks();
  api.getAdminUsers.mockResolvedValue({ users: rows, orphans: [], email_enabled: true });
  api.createAdminUser.mockResolvedValue({ sent: true });
  api.adminUserAction.mockResolvedValue({ sent: true });
  api.getAdminUser.mockImplementation(async (userId: string) => editorDetail(userId));
});

it('explains directory validation and prevents invalid new IDs', async () => {
  render(Page);
  await fireEvent.click(await screen.findByRole('button', { name: 'Add user' }));
  const id = await screen.findByLabelText('User ID');
  expect(screen.getByText(/directory name/)).toBeTruthy();
  expect(screen.getByText(/background work.*daemon reload/)).toBeTruthy();
  await fireEvent.input(id, { target: { value: '../escape' } });
  await fireEvent.input(screen.getByLabelText('Email'), { target: { value: 'new@example.com' } });
  await fireEvent.click(screen.getByRole('button', { name: 'Add and invite' }));
  expect((await screen.findByRole('alert')).textContent).toContain('lowercase');
  expect(api.createAdminUser).not.toHaveBeenCalled();
});

it('shows the three states and offers the editor and sign-out on a Nextcloud-only row', async () => {
  render(Page);
  const row = await screen.findByRole('row', { name: /Legacy/ });
  for (const state of ['Nextcloud only', 'Email code', 'Password set'])
    expect(screen.getByText(state, { selector: '.badge' })).toBeTruthy();
  // On a phone the two columns go, and the line under the name says both.
  expect(row.querySelector('.sign-in')).toHaveTextContent(/^Nextcloud only$/);
  const alice = screen.getByRole('row', { name: /Alice/ });
  expect(alice.querySelector('.sign-in')).toHaveTextContent('alice@example.com · Password set');
  await fireEvent.click(within(row).getByRole('button', { name: 'Actions for Legacy' }));
  const items = await screen.findAllByRole('menuitem');
  expect(items.map((item) => item.textContent?.trim())).toEqual([
    'Edit settings',
    'Sign out everywhere',
  ]);
});

it('marks an account that answers to somebody else, and one with nobody left', async () => {
  api.getAdminUsers.mockResolvedValue({
    users: [
      rows[0],
      { ...rows[1], delegated: { label: 'Team', problem: '' } },
      {
        ...rows[1],
        user_id: 'desk',
        display_name: 'Desk',
        delegated: { label: 'old', problem: 'group old, which is archived' },
      },
    ],
    orphans: [],
    email_enabled: true,
  });
  render(Page);
  expect(await screen.findByText('Delegated')).toHaveAttribute('title', 'Answers to Team');
  expect(screen.getByText('Unattended')).toHaveAttribute(
    'title',
    'Answers to group old, which is archived',
  );
  expect(
    within(screen.getByRole('row', { name: /Legacy/ })).queryByText(/Delegated|Unattended/),
  ).toBeNull();
});

it('opens the settings editor from a row click and from the menu', async () => {
  render(Page);
  await fireEvent.click(await screen.findByText('Bob'));
  expect(await screen.findByRole('dialog', { name: 'Settings for Bob' })).toBeTruthy();
  expect(api.getAdminUser).toHaveBeenLastCalledWith('bob');
  await fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

  await fireEvent.click(screen.getByRole('button', { name: 'Actions for Alice' }));
  const items = await screen.findAllByRole('menuitem');
  // Opening the menu is not a row click: the trigger stops propagation.
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(items[0]).toHaveTextContent('Edit settings');
  await fireEvent.click(items[0]);
  expect(await screen.findByRole('dialog', { name: 'Settings for Alice' })).toBeTruthy();
  expect(api.getAdminUser).toHaveBeenLastCalledWith('alice');
});

it('opens the editor on a user it has just created', async () => {
  render(Page);
  await fireEvent.click(await screen.findByRole('button', { name: 'Add user' }));
  const dialog = await screen.findByRole('dialog', { name: 'Add user' });
  await fireEvent.input(within(dialog).getByLabelText('User ID'), { target: { value: 'carol' } });
  await fireEvent.input(within(dialog).getByLabelText('Email'), {
    target: { value: 'carol@example.com' },
  });
  await fireEvent.click(within(dialog).getByRole('button', { name: 'Add and invite' }));
  await waitFor(() =>
    expect(api.createAdminUser).toHaveBeenCalledWith(
      {
        user_id: 'carol',
        email: 'carol@example.com',
        display_name: '',
      },
      undefined,
    ),
  );
  await waitFor(() => expect(api.getAdminUser).toHaveBeenCalledWith('carol'));
  expect(await screen.findByRole('dialog', { name: 'Settings for Carol' })).toBeTruthy();
  expect(screen.getByRole('status')).toHaveTextContent('invitation sent');
});

it('names disable and removal effects and sends links through the API', async () => {
  render(Page);
  await screen.findByRole('row', { name: /Bob/ });
  api.adminUserAction.mockRejectedValueOnce(new Error('The reset link could not be sent.'));
  await fireEvent.click(screen.getByRole('button', { name: 'Actions for Bob' }));
  // Sign-in is by a code the user requests themselves, so no admin action sends one.
  expect(screen.queryByRole('menuitem', { name: 'Send sign-in link' })).toBeNull();
  await fireEvent.click(await screen.findByRole('menuitem', { name: 'Send password reset' }));
  await waitFor(() => expect(api.adminUserAction).toHaveBeenCalledWith('bob', 'reset'));
  // A failed action is a notice; the table it was taken from stays as it was.
  await waitFor(() =>
    expect(notices.notifyError).toHaveBeenCalledWith('The reset link could not be sent.'),
  );
  expect(screen.queryByText(/could not be sent/)).toBeNull();
});

it('keeps a create error and the entered email in the dialog', async () => {
  api.createAdminUser.mockRejectedValueOnce(new Error('The invitation could not be sent.'));
  render(Page);
  await fireEvent.click(await screen.findByRole('button', { name: 'Add user' }));
  const dialog = await screen.findByRole('dialog', { name: 'Add user' });
  await fireEvent.input(within(dialog).getByLabelText('User ID'), { target: { value: 'dave' } });
  await fireEvent.input(within(dialog).getByLabelText('Email'), {
    target: { value: 'dave@example.com' },
  });
  await fireEvent.click(within(dialog).getByRole('button', { name: 'Add and invite' }));
  expect(await within(dialog).findByRole('alert')).toHaveTextContent('could not be sent');
  expect(within(dialog).getByLabelText('Email')).toHaveValue('dave@example.com');
  await waitFor(() => expect(api.getAdminUsers).toHaveBeenCalledTimes(2));
  expect(api.getAdminUser).not.toHaveBeenCalled();
});

async function submitNewUser(id: string) {
  render(Page);
  await fireEvent.click(await screen.findByRole('button', { name: 'Add user' }));
  const dialog = await screen.findByRole('dialog', { name: 'Add user' });
  await fireEvent.input(within(dialog).getByLabelText('User ID'), { target: { value: id } });
  await fireEvent.input(within(dialog).getByLabelText('Email'), {
    target: { value: `${id}@example.com` },
  });
  await fireEvent.click(within(dialog).getByRole('button', { name: 'Add and invite' }));
  return dialog;
}

it('asks the admin to confirm an ID that already carries access, then creates it', async () => {
  api.startStepUp.mockResolvedValue({
    method: 'password',
    methods: ['password'],
    request_id: 'r1',
    expires_at: '',
  });
  api.createAdminUser.mockRejectedValueOnce(
    new api.GroupApiError(403, '', 'This confirmation has expired. Start again.', 'dead'),
  );
  await submitNewUser('carol');
  const confirm = await screen.findByRole('dialog', { name: 'Confirm sensitive action' });
  expect(api.startStepUp).toHaveBeenCalledWith('admin_identity_change', 'carol');
  await fireEvent.input(await within(confirm).findByLabelText('Account password'), {
    target: { value: 'my passphrase' },
  });
  await fireEvent.click(within(confirm).getByRole('button', { name: 'Confirm' }));
  await waitFor(() =>
    expect(api.createAdminUser).toHaveBeenLastCalledWith(
      { user_id: 'carol', email: 'carol@example.com', display_name: '' },
      { request_id: 'r1', password: 'my passphrase' },
    ),
  );
  expect(await screen.findByRole('dialog', { name: 'Settings for Carol' })).toBeTruthy();
  await waitFor(() =>
    expect(screen.queryByRole('dialog', { name: 'Confirm sensitive action' })).toBeNull(),
  );
});

it('closes the form on a user who was saved but not invited', async () => {
  api.createAdminUser.mockRejectedValueOnce(
    new api.GroupApiError(502, '', 'The identity is saved; try sending again.'),
  );
  const saved = { ...rows[1], user_id: 'carol', display_name: 'Carol' };
  api.getAdminUsers
    .mockResolvedValueOnce({ users: rows, orphans: [], email_enabled: true })
    .mockResolvedValue({ users: [...rows, saved], orphans: [], email_enabled: true });
  await submitNewUser('carol');
  await waitFor(() =>
    expect(notices.notifyError).toHaveBeenCalledWith('The identity is saved; try sending again.'),
  );
  await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Add user' })).toBeNull());
  expect(screen.getByRole('row', { name: /Carol/ })).toBeTruthy();
});

it('says in the form why an admin with no email login cannot confirm', async () => {
  api.createAdminUser.mockRejectedValueOnce(
    new api.GroupApiError(403, '', 'On the server, istota auth add alice adds one.', 'unavailable'),
  );
  const dialog = await submitNewUser('carol');
  expect(await within(dialog).findByRole('alert')).toHaveTextContent('istota auth add alice');
  expect(screen.queryByRole('dialog', { name: 'Confirm sensitive action' })).toBeNull();
});

it('explains removal in a confirmation and only acts after confirmation', async () => {
  render(Page);
  await fireEvent.click(await screen.findByRole('button', { name: 'Actions for Bob' }));
  await fireEvent.click(await screen.findByRole('menuitem', { name: 'Remove email login' }));
  const dialog = await screen.findByRole('dialog', { name: 'Remove email login' });
  expect(dialog).toHaveTextContent('fresh Nextcloud sign-in');
  expect(dialog).toHaveTextContent('profile and user data are kept');
  expect(dialog).toHaveTextContent('Bob');
  expect(api.adminUserAction).not.toHaveBeenCalled();
  await fireEvent.click(within(dialog).getByRole('button', { name: 'Remove' }));
  await waitFor(() => expect(api.adminUserAction).toHaveBeenCalledWith('bob', 'remove'));
});

it('disables creation when email sign-in is off', async () => {
  api.getAdminUsers.mockResolvedValue({ users: rows, orphans: [], email_enabled: false });
  render(Page);
  expect(await screen.findByRole('button', { name: 'Add user' })).toBeDisabled();
});
