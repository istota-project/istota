import { afterEach, describe, expect, it, vi } from 'vitest';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
vi.mock('$app/paths', () => ({ base: '/istota' }));
const double = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => double);
await fillApiDouble(double);
const notices = vi.hoisted(() => ({ notifyError: vi.fn() }));
vi.mock('@minot/ui/stores/notices', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@minot/ui/stores/notices')>()),
  notifyError: notices.notifyError,
}));
import ForgeAccountsCard from './ForgeAccountsCard.svelte';
import { AuthError, type ForgeAccount, type ForgeAccountsSettings } from '$lib/api';

function row(overrides: Partial<ForgeAccount> = {}): ForgeAccount {
  return {
    forge: 'gitlab',
    label: 'GitLab',
    state: 'connected',
    url: 'https://git.example.com',
    username: 'alice-bot',
    default_owner: 'tools',
    reviewer: 'bob',
    has_grant: true,
    default_url: 'https://gitlab.com',
    ...overrides,
  };
}
const blank = { url: '', username: '', default_owner: '', reviewer: '', has_grant: null };
const none = row({
  ...blank,
  forge: 'github',
  label: 'GitHub',
  state: 'none',
  default_url: 'https://github.com',
});

function answer(overrides: Partial<ForgeAccountsSettings> = {}): ForgeAccountsSettings {
  return {
    forges: [row(), none],
    identity: null,
    used_in: { tasks: true, devbox: false },
    broker_enabled: true,
    refusal: '',
    ...overrides,
  };
}

function mount(first: ForgeAccountsSettings | Error) {
  const load = vi.fn<() => Promise<ForgeAccountsSettings>>();
  if (first instanceof Error) load.mockRejectedValueOnce(first);
  else load.mockResolvedValue(first);
  const ok = () => vi.fn(async (..._args: unknown[]): Promise<unknown> => ({}));
  const api = {
    load,
    saveAccount: ok(),
    deleteAccount: ok(),
    saveIdentity: ok(),
    deleteIdentity: ok(),
  };
  const onSignedOut = vi.fn();
  render(ForgeAccountsCard, { api, onSignedOut });
  return { api, onSignedOut };
}

const card = () => screen.queryByRole('heading', { name: 'Git accounts' });
const item = async (text: string) =>
  (await screen.findAllByRole('listitem')).find((li) => li.textContent?.includes(text))!;

async function choose(name: string, option: string) {
  await fireEvent.click(await screen.findByRole('button', { name: `Actions for ${name}` }));
  await fireEvent.click(await screen.findByRole('menuitem', { name: option }));
}

async function options(name: string) {
  await fireEvent.click(await screen.findByRole('button', { name: `Actions for ${name}` }));
  return (await screen.findAllByRole('menuitem')).map((o) => o.textContent?.trim());
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('a row', () => {
  it('of a connected account names the server, the user, the owner and the reviewer', async () => {
    mount(answer());
    const li = await item('GitLab');
    expect(within(li).getByText('Connected')).toBeVisible();
    expect(li).toHaveTextContent('alice-bot at git.example.com');
    expect(li).toHaveTextContent('Default namespace tools · Reviewer bob');
    expect(within(li).queryByRole('button', { name: /Connect/ })).toBeNull();
    expect(await options('GitLab')).toEqual(['Edit', 'Disconnect']);
  });

  it('with nothing stored offers Connect alone', async () => {
    mount(answer());
    const li = await item('GitHub');
    expect(within(li).getByText('Not connected')).toBeVisible();
    expect(within(li).getAllByRole('button')).toHaveLength(1);
    await fireEvent.click(within(li).getByRole('button', { name: 'Connect GitHub' }));
    expect(await screen.findByRole('heading', { name: 'Connect GitHub' })).toBeInTheDocument();
    expect(screen.getByRole('textbox', { name: 'Server URL' })).toHaveValue('https://github.com');
  });

  it('that cannot be read offers Connect and Disconnect', async () => {
    mount(answer({ forges: [row({ ...blank, state: 'unreadable' })] }));
    const li = await item('GitLab');
    expect(within(li).getByText('Reconnect needed')).toBeVisible();
    expect(li).toHaveTextContent('The saved token can no longer be read');
    expect(within(li).getByRole('button', { name: 'Connect GitLab' })).toBeEnabled();
    expect(await options('GitLab')).toEqual(['Disconnect']);
  });

  it('without a grant says so and links to Credentials', async () => {
    mount(answer({ forges: [row({ has_grant: false })] }));
    const li = await item('GitLab');
    expect(within(li).getByText('No access')).toBeVisible();
    expect(li).toHaveTextContent('No task may use this account');
    expect(within(li).getByRole('link', { name: 'Credentials' })).toHaveAttribute(
      'href',
      '/istota/settings/credentials',
    );
  });

  it('with no grant to judge is connected', async () => {
    mount(answer({ forges: [row({ has_grant: null })] }));
    const li = await item('GitLab');
    expect(within(li).getByText('Connected')).toBeVisible();
    expect(li).not.toHaveTextContent('No task may use');
  });
});

describe('who uses the accounts', () => {
  it('is the devbox alone for a user without tasks of their own', async () => {
    mount(answer({ used_in: { tasks: false, devbox: true }, broker_enabled: false }));
    expect(await screen.findByText(/Your devbox uses them/)).toBeInTheDocument();
    expect(document.body.textContent).not.toMatch(/task/i);
    await choose('GitLab', 'Edit');
    expect(await screen.findByRole('dialog')).not.toHaveTextContent(/task/i);
    await fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    await choose('GitLab', 'Disconnect');
    expect(
      await screen.findByText(/Your devbox will have no access to git\.example\.com\./),
    ).toBeInTheDocument();
  });

  it('is both where both are named', async () => {
    mount(answer({ used_in: { tasks: true, devbox: true } }));
    expect(
      await screen.findByText(
        /Your tasks and your devbox use them to clone, push and open merge or pull requests\./,
      ),
    ).toBeInTheDocument();
  });

  it('decides whether the form warns about the token', async () => {
    mount(answer({ broker_enabled: false }));
    await choose('GitLab', 'Edit');
    expect(await screen.findByText(/tasks can read this token/)).toBeInTheDocument();
  });
});

it('opens the form with an empty token field every time', async () => {
  const { api } = mount(answer());
  await choose('GitLab', 'Edit');
  await fireEvent.input(await screen.findByLabelText('Access token'), {
    target: { value: 'made-up' },
  });
  await fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  await choose('GitLab', 'Edit');
  expect(await screen.findByLabelText('Access token')).toHaveValue('');
  await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
  await waitFor(() => expect(api.load).toHaveBeenCalledTimes(2));
  expect(api.saveAccount.mock.calls[0][1]).not.toHaveProperty('token');
});

describe('Disconnect', () => {
  it('says what it does and reads the list again', async () => {
    const { api } = mount(answer());
    await choose('GitLab', 'Disconnect');
    expect(
      await screen.findByText(
        'Tasks will have no access to git.example.com. The token keeps working until you revoke it there.',
      ),
    ).toBeInTheDocument();
    await fireEvent.click(screen.getByRole('button', { name: 'Disconnect' }));
    await waitFor(() => expect(api.deleteAccount).toHaveBeenCalledWith('gitlab'));
    await waitFor(() => expect(api.load).toHaveBeenCalledTimes(2));
  });

  it('reports a failure as a notice and an ended session to the page', async () => {
    const { api, onSignedOut } = mount(answer());
    api.deleteAccount.mockRejectedValueOnce(new Error('Something went wrong. Try again.'));
    await choose('GitLab', 'Disconnect');
    await fireEvent.click(await screen.findByRole('button', { name: 'Disconnect' }));
    await waitFor(() =>
      expect(notices.notifyError).toHaveBeenCalledExactlyOnceWith(
        'Something went wrong. Try again.',
      ),
    );
    expect(api.load).toHaveBeenCalledOnce();
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    api.deleteAccount.mockRejectedValueOnce(new AuthError());
    await choose('GitLab', 'Disconnect');
    await fireEvent.click(await screen.findByRole('button', { name: 'Disconnect' }));
    await waitFor(() => expect(onSignedOut).toHaveBeenCalledOnce());
    expect(notices.notifyError).toHaveBeenCalledOnce();
  });
});

describe('the commit identity', () => {
  it('is set in a form, with a refusal beside its field', async () => {
    const { api } = mount(answer());
    api.saveIdentity.mockRejectedValueOnce(
      Object.assign(new Error('Use one email address'), { field: 'email' }),
    );
    await fireEvent.click(await screen.findByRole('button', { name: 'Set commit identity' }));
    const email = await screen.findByRole('textbox', { name: 'Email' });
    await fireEvent.input(screen.getByRole('textbox', { name: 'Name' }), {
      target: { value: 'Alice Novak' },
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(email).toHaveAccessibleDescription('Use one email address'));
    await fireEvent.input(email, { target: { value: 'alice@example.com' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() =>
      expect(api.saveIdentity).toHaveBeenLastCalledWith({
        name: 'Alice Novak',
        email: 'alice@example.com',
      }),
    );
    await waitFor(() => expect(api.load).toHaveBeenCalledTimes(2));
  });

  it('that is set can be edited and removed', async () => {
    const { api } = mount(
      answer({ identity: { name: 'Alice Novak', email: 'alice@example.com' } }),
    );
    expect(await item('Commit identity')).toHaveTextContent('Alice Novak · alice@example.com');
    await choose('commit identity', 'Edit');
    expect(await screen.findByRole('textbox', { name: 'Name' })).toHaveValue('Alice Novak');
    await fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    await choose('commit identity', 'Remove');
    await fireEvent.click(await screen.findByRole('button', { name: 'Remove' }));
    await waitFor(() => expect(api.deleteIdentity).toHaveBeenCalledOnce());
  });
});

it('says why writes are refused and disables every one', async () => {
  mount(answer({ refusal: 'Credentials need a sandboxed deployment.' }));
  expect(await screen.findByText('Credentials need a sandboxed deployment.')).toBeVisible();
  expect(screen.getByRole('button', { name: 'Connect GitHub' })).toBeDisabled();
  expect(screen.getByRole('button', { name: 'Set commit identity' })).toBeDisabled();
  await fireEvent.click(screen.getByRole('button', { name: 'Actions for GitLab' }));
  for (const option of await screen.findAllByRole('menuitem'))
    expect(option).toHaveAttribute('data-disabled');
});

describe('the list', () => {
  it('that is a 404 is no card and no error', async () => {
    const { api } = mount(Object.assign(new Error('There is no such item.'), { status: 404 }));
    await waitFor(() => expect(api.load).toHaveBeenCalledOnce());
    await Promise.resolve();
    expect(card()).toBeNull();
    expect(screen.queryByRole('alert')).toBeNull();
    expect(notices.notifyError).not.toHaveBeenCalled();
  });

  it('that fails at first is said in the card, with a retry', async () => {
    const { api } = mount(
      Object.assign(new Error('Something went wrong. Try again.'), { status: 500 }),
    );
    expect(await screen.findByRole('alert')).toHaveTextContent('Something went wrong. Try again.');
    api.load.mockResolvedValue(answer());
    await fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(await item('GitLab')).toBeInTheDocument();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('that fails after a change stays on screen, with a notice', async () => {
    const { api } = mount(answer());
    await choose('GitLab', 'Disconnect');
    api.load.mockRejectedValueOnce(new Error('Offline'));
    await fireEvent.click(await screen.findByRole('button', { name: 'Disconnect' }));
    await waitFor(() => expect(notices.notifyError).toHaveBeenCalledWith('Offline'));
    expect(await item('GitLab')).toBeInTheDocument();
  });

  it('for an ended session goes to the page', async () => {
    const { onSignedOut } = mount(new AuthError());
    await waitFor(() => expect(onSignedOut).toHaveBeenCalledOnce());
    expect(card()).toBeNull();
  });
});
