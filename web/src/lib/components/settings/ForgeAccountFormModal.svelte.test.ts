import { afterEach, describe, expect, it, vi } from 'vitest';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);
import ForgeAccountFormModal from './ForgeAccountFormModal.svelte';
import { AuthError, type ForgeAccount } from '$lib/api';

function row(overrides: Partial<ForgeAccount> = {}): ForgeAccount {
  return {
    forge: 'gitlab',
    label: 'GitLab',
    state: 'none',
    url: '',
    username: '',
    default_owner: '',
    reviewer: '',
    has_grant: null,
    default_url: 'https://gitlab.com',
    ...overrides,
  };
}

const gitea = row({ forge: 'gitea', label: 'Gitea/Forgejo', default_url: '' });

const connected = row({
  state: 'connected',
  url: 'https://git.example.com',
  username: 'alice-bot',
  default_owner: 'alice',
  reviewer: 'bob',
  has_grant: true,
});

function mount(account: ForgeAccount, extra: Record<string, unknown> = {}) {
  const props = {
    account,
    save: vi.fn(async (..._args: unknown[]): Promise<unknown> => ({})),
    onClose: vi.fn(),
    onSaved: vi.fn(),
    onSignedOut: vi.fn(),
    ...extra,
  };
  render(ForgeAccountFormModal, props);
  return props;
}

const field = (name: string | RegExp) => screen.getByRole('textbox', { name });
const token = () => screen.getByLabelText('Access token');
const type = (input: HTMLElement, value: string) => fireEvent.input(input, { target: { value } });
const press = (name: string) => fireEvent.click(screen.getByRole('button', { name }));
const link = () => screen.queryByRole('link', { name: 'Create a token' });

afterEach(cleanup);

it('connects with the suggested server and an empty token field', async () => {
  const props = mount(row());
  expect(screen.getByRole('heading', { name: 'Connect GitLab' })).toBeInTheDocument();
  expect(field('Server URL')).toHaveValue('https://gitlab.com');
  expect(token()).toHaveValue('');
  expect(token()).toHaveAttribute('type', 'password');
  await type(token(), ' made-up ');
  await type(field(/Username/), 'alice');
  await type(field(/Default namespace/), 'tools');
  await press('Connect');
  await waitFor(() => expect(props.onSaved).toHaveBeenCalledOnce());
  expect(props.save).toHaveBeenCalledWith('gitlab', {
    url: 'https://gitlab.com',
    token: 'made-up',
    username: 'alice',
    default_owner: 'tools',
    reviewer: '',
  });
  expect(props.onClose).toHaveBeenCalledOnce();
});

it('keeps the stored token when it is left blank on edit, and says so', async () => {
  const props = mount(connected);
  expect(token()).toHaveValue('');
  expect(screen.getByText(/Leave blank to keep the stored token/)).toBeVisible();
  await type(field(/Reviewer/), 'carol');
  await press('Save');
  await waitFor(() => expect(props.save).toHaveBeenCalledOnce());
  const [, input] = props.save.mock.calls[0];
  expect(input).toMatchObject({ url: 'https://git.example.com', reviewer: 'carol' });
  expect(input).not.toHaveProperty('token');
});

it('asks for the token again once the address is another server', async () => {
  const props = mount(connected);
  await type(field('Server URL'), 'https://git.example.org');
  expect(screen.queryByText(/Leave blank/)).toBeNull();
  expect(screen.getByText(/The address changed, so enter a token/)).toBeVisible();
  expect(token()).toHaveAttribute('placeholder', 'Enter value');
  await press('Save');
  expect(
    await screen.findByText('Enter the access token for this server address'),
  ).toBeInTheDocument();
  expect(token()).toHaveAttribute('aria-invalid', 'true');
  expect(props.save).not.toHaveBeenCalled();
  // The same server in another spelling keeps it.
  await type(field('Server URL'), 'https://git.example.com/');
  expect(screen.getByText(/Leave blank to keep the stored token/)).toBeVisible();
});

it('needs a token for an account that could not be read', async () => {
  const props = mount(row({ state: 'unreadable' }));
  expect(field('Server URL')).toHaveValue('https://gitlab.com');
  await press('Connect');
  expect(await screen.findByText(/Enter the access token/)).toBeInTheDocument();
  expect(props.save).not.toHaveBeenCalled();
});

it('starts with no address where there is none to suggest, and asks for it and the token', async () => {
  const props = mount(gitea);
  expect(field('Server URL')).toHaveValue('');
  expect(link()).toBeNull();
  await type(field('Server URL'), '  ');
  await press('Connect');
  expect(await screen.findByText('Enter the server address')).toBeInTheDocument();
  expect(field('Server URL')).toHaveAttribute('aria-invalid', 'true');
  expect(token()).toHaveAttribute('aria-invalid', 'true');
  expect(props.save).not.toHaveBeenCalled();
  await type(token(), 'made-up');
  await press('Connect');
  expect(token()).not.toHaveAttribute('aria-invalid', 'true');
  expect(await screen.findByText('Enter the server address')).toBeInTheDocument();
  expect(props.save).not.toHaveBeenCalled();
  await type(field('Server URL'), 'https://git.example.com');
  await press('Connect');
  await waitFor(() => expect(props.save).toHaveBeenCalledOnce());
});

describe('a refusal', () => {
  const PRIVATE =
    'git.lan resolves to a private or reserved address. It needs a grant from the operator in config.toml, below [private_hosts]: "git.lan" = ["developer"]. If the host is there already, "developer" goes into its list. Nothing was sent.';

  it.each([
    ['url', 'Server URL', PRIVATE],
    ['token', 'Access token', 'Use an access token of at most 1024 characters, with no spaces'],
    ['username', /Username/, 'Use at most 255 letters'],
    ['default_owner', /Default namespace/, 'Use at most 255 letters'],
    ['reviewer', /Reviewer/, "Use the reviewer's username, not their numeric id"],
  ])('about %s goes beside its field and keeps the draft', async (name, label, message) => {
    const props = mount(connected, {
      save: vi.fn().mockRejectedValue(Object.assign(new Error(message), { field: name })),
    });
    await type(token(), 'made-up');
    await press('Save');
    expect(await screen.findByText(message)).toBeInTheDocument();
    expect(screen.getByLabelText(label)).toHaveAccessibleDescription(
      expect.stringContaining(message),
    );
    expect(screen.queryByRole('alert')).toBeNull();
    expect(token()).toHaveValue('made-up');
    expect(props.onClose).not.toHaveBeenCalled();
  });

  it('about no field is the form’s', async () => {
    mount(connected, {
      save: vi.fn().mockRejectedValue(new Error('The credential store is not configured')),
    });
    await press('Save');
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'The credential store is not configured',
    );
  });

  it('for an ended session goes to the page', async () => {
    const props = mount(connected, { save: vi.fn().mockRejectedValue(new AuthError()) });
    await press('Save');
    await waitFor(() => expect(props.onSignedOut).toHaveBeenCalledOnce());
    expect(props.onClose).toHaveBeenCalledOnce();
  });
});

describe('the token link', () => {
  it('follows the GitLab server typed, and never carries the token', async () => {
    mount(row());
    await type(token(), 'made-up');
    await type(field('Server URL'), 'https://git.example.com/');
    expect(link()).toHaveAttribute(
      'href',
      'https://git.example.com/-/user_settings/personal_access_tokens?name=Istota&scopes=api',
    );
    expect(link()).toHaveAttribute('target', '_blank');
    expect(link()).toHaveAttribute('rel', 'noopener noreferrer');
    expect(screen.getByText(/A token needs the/)).toHaveTextContent(
      'A token needs the api scope. Create a token',
    );
  });

  it('opens GitHub’s form with its own scope', () => {
    mount(row({ forge: 'github', label: 'GitHub', default_url: 'https://github.com' }));
    expect(link()).toHaveAttribute(
      'href',
      'https://github.com/settings/tokens/new?description=Istota&scopes=repo',
    );
    expect(screen.getByText(/A token needs the/)).toHaveTextContent('repo scope');
    expect(field(/Default owner/)).toBeInTheDocument();
  });

  it('names both scopes of a Gitea token, and what to choose for each', async () => {
    mount(gitea);
    await type(field('Server URL'), 'https://git.example.com');
    expect(link()).toHaveAttribute('href', 'https://git.example.com/user/settings/applications');
    expect(screen.getByText(/A token needs the/)).toHaveTextContent(
      'A token needs the repository and issue scopes, each set to Read and write. Create a token',
    );
    expect(field(/Default owner/)).toBeInTheDocument();
    expect(screen.getByText(/asked to review each pull request/)).toBeInTheDocument();
  });

  it('is absent while the address is not one, and the scope stays', async () => {
    mount(row());
    for (const bad of ['', 'http://git.example.com', 'git.example.com', 'javascript:alert(1)']) {
      await type(field('Server URL'), bad);
      expect(link()).toBeNull();
    }
    expect(screen.getByText(/A token needs the/)).toBeVisible();
  });
});

it('warns when the account would review its own work', async () => {
  mount(connected);
  expect(screen.queryByText(/account's own username/)).toBeNull();
  await type(field(/Reviewer/), 'Alice-Bot');
  expect(screen.getByText(/account's own username/)).toBeVisible();
  await type(field(/Reviewer/), '');
  await type(field(/Username/), '');
  expect(screen.queryByText(/account's own username/)).toBeNull();
});

it('says that tasks can read the token only where they can', () => {
  mount(row());
  expect(screen.queryByText(/tasks can read this token/)).toBeNull();
  cleanup();
  mount(row(), { tokenReadable: true });
  expect(screen.getByText(/tasks can read this token/)).toBeVisible();
});
