import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import CredentialsCard from './CredentialsCard.svelte';
import type { CredentialGrantsSettings, CredentialSummary } from '$lib/api';
vi.mock('$app/paths', () => ({ base: '/istota' }));
vi.mock('$lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('$lib/api')>()),
  getCredentialGrants: vi.fn(),
  saveCredentialGrant: vi.fn(),
  grantExistingCredentials: vi.fn(),
  revokeCredentialGrant: vi.fn(),
  deleteCredential: vi.fn(),
  createCredential: vi.fn(),
  updateLocalCredential: vi.fn(),
  showRecoveryCodes: vi.fn(),
  startStepUp: vi.fn(),
}));
import {
  showRecoveryCodes,
  startStepUp,
  getCredentialGrants,
  updateLocalCredential,
  saveCredentialGrant,
  grantExistingCredentials,
  revokeCredentialGrant,
  deleteCredential,
} from '$lib/api';
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

function portal(over: Partial<CredentialSummary> = {}): CredentialSummary {
  return {
    name: 'portal',
    source: 'local',
    hosts: ['portal.example'],
    headers: ['authorization'],
    revealable: false,
    grant: null,
    ...over,
  };
}

function local(over: Partial<CredentialSummary> = {}): CredentialSummary {
  return portal({
    name: 'openrouter_key',
    source: 'local',
    hosts: ['openrouter.ai'],
    url: 'openrouter.ai',
    username_set: false,
    ...over,
  });
}

function settings(over: Partial<CredentialGrantsSettings> = {}): CredentialGrantsSettings {
  return {
    credentials: [portal()],
    rooms: [],
    grant_existing_available: false,
    sandboxed: true,
    can_add: true,
    add_blocked_reason: '',
    broker_enabled: true,
    ...over,
  };
}

// bits-ui opens the menu on pointerdown, which jsdom only partly implements;
// the keyboard path is equivalent (see KebabMenu.svelte.test.ts).
async function openMenu(credential: string) {
  await fireEvent.keyDown(screen.getByLabelText(`Actions for ${credential}`), { key: 'Enter' });
}
async function chooseAction(credential: string, action: string) {
  await openMenu(credential);
  await fireEvent.click(await screen.findByText(action));
}
async function menuLabels(credential: string): Promise<string[]> {
  await openMenu(credential);
  const items = await screen.findAllByRole('menuitem');
  return items.map((item) => (item.textContent ?? '').trim());
}

function row(name: string): HTMLElement {
  return screen.getByTestId(`credential-${name}`);
}

function words(el: HTMLElement): string {
  return (el.textContent ?? '').replace(/\s+/g, ' ').trim();
}

describe('the list', () => {
  it('shows one row per credential with its site and access', async () => {
    vi.mocked(getCredentialGrants).mockResolvedValue(
      settings({
        sandboxed: false,
        credentials: [
          portal(),
          portal({
            name: 'billing',
            source: 'config',
            hosts: ['billing.example', 'api.billing.example'],
            revealable: true,
            grant: { scope_mode: 'rooms', rooms: ['r1', 'r2'], allow_scheduled: true },
          }),
        ],
      }),
    );
    render(CredentialsCard);
    await screen.findByText('portal.example');

    expect(within(row('portal')).getByText('No access yet')).toBeTruthy();
    const billing = row('billing');
    expect(within(billing).getByText('billing.example, api.billing.example')).toBeTruthy();
    expect(within(billing).getByText('Readable by tasks')).toBeTruthy();
    expect(within(billing).queryByText('No access yet')).toBeNull();
    expect(billing.textContent).toContain('2 rooms · scheduled');
    expect(screen.getByText(/values are not contained/i)).toBeTruthy();
  });

  it('labels every row with exactly one source badge', async () => {
    vi.mocked(getCredentialGrants).mockResolvedValue(
      settings({
        credentials: [
          local(),
          portal(),
          portal({ name: 'forge.github', source: 'config', hosts: ['github.com'] }),
        ],
      }),
    );
    render(CredentialsCard);
    await screen.findByText('portal.example');

    const expected: Record<string, string> = {
      openrouter_key: 'Istota',
      portal: 'Istota',
      'forge.github': 'Git account',
    };
    for (const [name, label] of Object.entries(expected)) {
      const badges = within(row(name))
        .getAllByText(/^(Istota|KeePassXC|Git account)$/)
        .map((el) => el.textContent);
      expect(badges).toEqual([label]);
    }
    expect(document.body.textContent).not.toContain('Password vault');
  });

  it('tints each source badge by its own kind, at the compact size', async () => {
    vi.mocked(getCredentialGrants).mockResolvedValue(
      settings({
        credentials: [
          local(),
          portal(),
          portal({ name: 'forge.github', source: 'config', hosts: ['github.com'] }),
        ],
      }),
    );
    render(CredentialsCard);
    await screen.findByText('portal.example');

    const sources: Record<string, string> = {
      openrouter_key: 'local',
      portal: 'local',
      'forge.github': 'config',
    };
    for (const [name, source] of Object.entries(sources)) {
      const badge = row(name).querySelector(`.cred-source-${source} .badge`);
      expect(badge?.classList.contains('badge-sm')).toBe(true);
    }
    for (const badge of row('openrouter_key').querySelectorAll('.badge')) {
      expect(badge.classList.contains('badge-sm')).toBe(true);
    }
  });

  it('says what to do about a missing site, by source', async () => {
    vi.mocked(getCredentialGrants).mockResolvedValue(
      settings({ credentials: [local({ hosts: [], url: '' }), portal({ hosts: [] })] }),
    );
    render(CredentialsCard);
    await waitFor(() => expect(row('portal')).toBeTruthy());

    expect(words(row('openrouter_key'))).toContain('No site. Add one to choose who may use it.');
    expect(words(row('portal'))).toContain('No site. Add one to choose who may use it.');
    expect(document.body.textContent).not.toContain('Unbound');
    expect(document.body.textContent).not.toContain('istota_hosts');
  });

  it('shows the count once, in the header', async () => {
    vi.mocked(getCredentialGrants).mockResolvedValue(
      settings({ credentials: [local(), portal()] }),
    );
    render(CredentialsCard);
    await screen.findByText('portal.example');
    expect(screen.getByRole('heading', { name: 'Credentials' })).toBeTruthy();
    expect(screen.getByText('2')).toBeTruthy();
  });

  it('says so when there are none', async () => {
    vi.mocked(getCredentialGrants).mockResolvedValue(settings({ credentials: [] }));
    render(CredentialsCard);
    await screen.findByText('No credentials yet.');
    expect(document.body.textContent).not.toContain('KeePassXC');
  });

  it('warns that access is not enforced only while the broker is off', async () => {
    vi.mocked(getCredentialGrants).mockResolvedValue(settings({ broker_enabled: false }));
    render(CredentialsCard);
    await screen.findByText(/not enforced until your administrator/i);
    cleanup();

    vi.mocked(getCredentialGrants).mockResolvedValue(settings({ broker_enabled: true }));
    render(CredentialsCard);
    await screen.findByText('portal.example');
    expect(screen.queryByText(/not enforced until your administrator/i)).toBeNull();
  });

  it('disables Add and says why when the store is withheld', async () => {
    vi.mocked(getCredentialGrants).mockResolvedValue(
      settings({ can_add: false, add_blocked_reason: 'Tasks here cannot use stored credentials.' }),
    );
    render(CredentialsCard);
    await screen.findByText('Tasks here cannot use stored credentials.');
    expect(
      (screen.getByRole('button', { name: 'Add credential' }) as HTMLButtonElement).disabled,
    ).toBe(true);
  });

  it('enables Add when the store is available', async () => {
    vi.mocked(getCredentialGrants).mockResolvedValue(settings());
    render(CredentialsCard);
    await screen.findByText('portal.example');
    expect(
      (screen.getByRole('button', { name: 'Add credential' }) as HTMLButtonElement).disabled,
    ).toBe(false);
    expect(screen.queryByTestId('add-blocked')).toBeNull();
  });
});

describe('the row menu', () => {
  it('offers edit and delete for a credential added in Istota', async () => {
    vi.mocked(getCredentialGrants).mockResolvedValue(
      settings({
        credentials: [local({ grant: { scope_mode: 'all', rooms: [], allow_scheduled: false } })],
      }),
    );
    render(CredentialsCard);
    await screen.findByText('openrouter.ai');
    expect(await menuLabels('openrouter_key')).toEqual([
      'Edit',
      'Edit access',
      'Revoke access',
      'History',
      'Delete',
    ]);
  });

  it('offers only removal of the stored copy for a imported credential', async () => {
    vi.mocked(getCredentialGrants).mockResolvedValue(settings());
    render(CredentialsCard);
    await screen.findByText('portal.example');
    expect(await menuLabels('portal')).toEqual(['Edit', 'Edit access', 'History', 'Delete']);
  });

  it('offers only access for a Git account, and says where it is managed', async () => {
    vi.mocked(getCredentialGrants).mockResolvedValue(
      settings({ credentials: [portal({ name: 'forge.github', source: 'config' })] }),
    );
    render(CredentialsCard);
    await screen.findByText('portal.example');
    const link = within(row('forge.github')).getByRole('link', { name: 'Settings, Connections' });
    expect(link.getAttribute('href')).toMatch(/\/settings\/connections$/);
    expect(within(row('forge.github')).getByText(/^Managed in/)).toBeInTheDocument();
    expect(await menuLabels('forge.github')).toEqual(['Edit access']);
  });

  it('goes from adding the first site on to who may use it', async () => {
    vi.mocked(getCredentialGrants)
      .mockResolvedValueOnce(settings({ credentials: [local({ hosts: [], url: '' })] }))
      .mockResolvedValue(settings({ credentials: [local()] }));
    vi.mocked(updateLocalCredential).mockResolvedValue({
      ok: true,
      name: 'openrouter_key',
      username_name: null,
      url_name: null,
      grant: null,
    });
    render(CredentialsCard);
    await screen.findByText(/No site/);
    expect(await menuLabels('openrouter_key')).not.toContain('Edit access');
    await fireEvent.click(await screen.findByText('Add a site'));
    await fireEvent.input(await screen.findByLabelText(/^Site/), {
      target: { value: 'openrouter.ai' },
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    expect(await screen.findByRole('dialog', { name: 'Access for openrouter_key' })).toBeTruthy();
  });

  it('offers no access edit for a generated credential with no site', async () => {
    vi.mocked(getCredentialGrants).mockResolvedValue(
      settings({ credentials: [portal({ source: 'generated', hosts: [] })] }),
    );
    render(CredentialsCard);
    await screen.findByText(/No site/);
    await openMenu('portal');
    const edit = await screen.findByText('Edit access');
    expect(edit.hasAttribute('data-disabled')).toBe(true);
  });

  it('gives access to a readable credential with no site, without the HTTP override', async () => {
    vi.mocked(getCredentialGrants).mockResolvedValue(
      settings({ credentials: [local({ hosts: [], url: '', revealable: true })] }),
    );
    vi.mocked(saveCredentialGrant).mockResolvedValue({ ok: true });
    render(CredentialsCard);
    await screen.findByText('No site, only read by tasks');
    expect(words(row('openrouter_key'))).toContain('No access yet');
    expect(await menuLabels('openrouter_key')).not.toContain('Add a site');
    await fireEvent.click(await screen.findByText('Edit access'));
    const dialog = await screen.findByRole('dialog', { name: 'Access for openrouter_key' });
    expect(within(dialog).queryByText(/Allow HTTP/)).toBeNull();
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save access' }));
    await waitFor(() =>
      expect(saveCredentialGrant).toHaveBeenCalledWith('openrouter_key', {
        scope_mode: 'all',
        rooms: [],
        allow_scheduled: false,
        allow_http: false,
      }),
    );
  });

  it('goes from letting tasks read it on to who may use it', async () => {
    vi.mocked(getCredentialGrants)
      .mockResolvedValueOnce(settings({ credentials: [local({ hosts: [], url: '' })] }))
      .mockResolvedValue(
        settings({ credentials: [local({ hosts: [], url: '', revealable: true })] }),
      );
    vi.mocked(updateLocalCredential).mockResolvedValue({
      ok: true,
      name: 'openrouter_key',
      username_name: null,
      url_name: null,
      grant: null,
    });
    render(CredentialsCard);
    await screen.findByText(/No site/);
    await chooseAction('openrouter_key', 'Edit');
    await fireEvent.click(
      await screen.findByRole('checkbox', { name: 'Tasks may read the secret' }),
    );
    await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    expect(await screen.findByRole('dialog', { name: 'Access for openrouter_key' })).toBeTruthy();
  });
});

describe('access', () => {
  it('edits access from the row menu and saves narrow defaults', async () => {
    vi.mocked(getCredentialGrants).mockResolvedValue(settings());
    vi.mocked(saveCredentialGrant).mockResolvedValue({ ok: true });
    render(CredentialsCard);
    await screen.findByText('portal.example');
    await chooseAction('portal', 'Edit access');
    expect(screen.getByRole('dialog', { name: 'Access for portal' })).toBeTruthy();
    expect(
      (
        screen.getByLabelText('Allow scheduled tasks', {
          exact: false,
          selector: 'input',
        }) as HTMLInputElement
      ).checked,
    ).toBe(false);
    await fireEvent.click(screen.getByRole('button', { name: 'Save access' }));
    await waitFor(() =>
      expect(saveCredentialGrant).toHaveBeenCalledWith('portal', {
        scope_mode: 'all',
        rooms: [],
        allow_scheduled: false,
        allow_http: false,
      }),
    );
  });

  it('cancels access edits without saving', async () => {
    vi.mocked(getCredentialGrants).mockResolvedValue(settings());
    render(CredentialsCard);
    await screen.findByText('portal.example');
    await chooseAction('portal', 'Edit access');
    const dialog = screen.getByRole('dialog', { name: 'Access for portal' });
    await fireEvent.click(within(dialog).getByRole('checkbox', { name: /^Allow scheduled tasks/ }));
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(saveCredentialGrant).not.toHaveBeenCalled();
    await chooseAction('portal', 'Edit access');
    expect(screen.getByRole('checkbox', { name: /^Allow scheduled tasks/ })).not.toBeChecked();
  });

  it('asks before revoking access', async () => {
    vi.mocked(getCredentialGrants).mockResolvedValue(
      settings({
        credentials: [portal({ grant: { scope_mode: 'all', rooms: [], allow_scheduled: false } })],
      }),
    );
    vi.mocked(revokeCredentialGrant).mockResolvedValue({ ok: true });
    render(CredentialsCard);
    await screen.findByText('portal.example');
    await chooseAction('portal', 'Revoke access');
    expect(revokeCredentialGrant).not.toHaveBeenCalled();
    const dialog = screen.getByRole('dialog');
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Revoke' }));
    await waitFor(() => expect(revokeCredentialGrant).toHaveBeenCalledWith('portal'));
  });

  it('requires confirmation for allow-all-existing and keeps a failed save visible', async () => {
    vi.mocked(getCredentialGrants).mockResolvedValue(settings({ grant_existing_available: true }));
    vi.mocked(grantExistingCredentials).mockResolvedValue({ ok: true, count: 1 });
    render(CredentialsCard);
    await screen.findByText('portal.example');
    await fireEvent.click(screen.getByRole('button', { name: 'Allow all existing' }));
    expect(grantExistingCredentials).not.toHaveBeenCalled();
    const dialog = screen.getByRole('dialog');
    await fireEvent.click(dialog.querySelector('.btn-primary')!);
    await waitFor(() => expect(grantExistingCredentials).toHaveBeenCalledOnce());
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    await chooseAction('portal', 'Edit access');
    vi.mocked(saveCredentialGrant).mockRejectedValueOnce(new Error('Could not save policy'));
    await fireEvent.click(screen.getByRole('button', { name: 'Save access' }));
    await waitFor(() =>
      expect(screen.getByRole('dialog').textContent).toContain('Could not save policy'),
    );
  });

  it('drops unavailable room selections so access can still be narrowed', async () => {
    vi.mocked(getCredentialGrants).mockResolvedValue(
      settings({
        credentials: [
          portal({
            grant: {
              scope_mode: 'rooms',
              rooms: ['live-room', 'deleted-room'],
              allow_scheduled: false,
            },
          }),
        ],
        rooms: [{ token: 'live-room', name: 'Personal' }],
      }),
    );
    vi.mocked(saveCredentialGrant).mockResolvedValue({ ok: true });
    render(CredentialsCard);
    await screen.findByText('portal.example');
    await chooseAction('portal', 'Edit access');
    await fireEvent.click(screen.getByRole('button', { name: 'Save access' }));
    await waitFor(() =>
      expect(saveCredentialGrant).toHaveBeenCalledWith('portal', {
        scope_mode: 'rooms',
        rooms: ['live-room'],
        allow_scheduled: false,
        allow_http: false,
      }),
    );
  });

  it('requires an explicit HTTP override', async () => {
    vi.mocked(getCredentialGrants).mockResolvedValue(
      settings({ credentials: [portal({ hosts: ['http://192.0.2.10:8080'] })] }),
    );
    render(CredentialsCard);
    await screen.findByText('http://192.0.2.10:8080');
    expect(within(row('portal')).getByText('HTTPS required')).toBeTruthy();
    await chooseAction('portal', 'Edit access');
    const toggle = screen.getByLabelText('Allow HTTP (override HTTPS requirement)');
    expect((toggle as HTMLInputElement).checked).toBe(false);
    await fireEvent.click(toggle);
    await fireEvent.click(screen.getByRole('button', { name: 'Save access' }));
    await waitFor(() =>
      expect(saveCredentialGrant).toHaveBeenCalledWith(
        'portal',
        expect.objectContaining({ allow_http: true }),
      ),
    );
  });
});

describe('deletion', () => {
  it('removes the stored copy of a imported credential after confirming', async () => {
    vi.mocked(getCredentialGrants).mockResolvedValue(settings());
    vi.mocked(deleteCredential).mockResolvedValue({ ok: true, deleted: true });
    render(CredentialsCard);
    await screen.findByText('portal.example');
    await chooseAction('portal', 'Delete');
    const dialog = screen.getByRole('dialog', { name: 'Delete credential' });
    expect(words(dialog)).toContain('You can restore it from history');
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    expect(deleteCredential).not.toHaveBeenCalled();
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    await chooseAction('portal', 'Delete');
    vi.mocked(getCredentialGrants).mockResolvedValue(settings({ credentials: [] }));
    await fireEvent.click(
      within(screen.getByRole('dialog')).getByRole('button', { name: 'Delete' }),
    );
    await waitFor(() => expect(deleteCredential).toHaveBeenCalledWith('portal'));
    await screen.findByText('No credentials yet.');
  });

  it('says a deleted Istota credential can be restored from history', async () => {
    vi.mocked(getCredentialGrants).mockResolvedValue(settings({ credentials: [local()] }));
    vi.mocked(deleteCredential).mockResolvedValue({ ok: true, deleted: true });
    render(CredentialsCard);
    await screen.findByText('openrouter.ai');
    await chooseAction('openrouter_key', 'Delete');
    const dialog = screen.getByRole('dialog', { name: 'Delete credential' });
    expect(words(dialog)).toContain(
      'Delete openrouter_key? Tasks lose it now. You can restore it from history until its saved versions expire.',
    );
    expect(words(dialog)).not.toContain('KeePassXC');
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Delete' }));
    await waitFor(() => expect(deleteCredential).toHaveBeenCalledWith('openrouter_key'));
  });

  it('keeps a credential visible if deletion fails', async () => {
    vi.mocked(getCredentialGrants).mockResolvedValue(settings());
    vi.mocked(deleteCredential).mockRejectedValueOnce(new Error('Could not delete credential'));
    render(CredentialsCard);
    await screen.findByText('portal.example');
    await chooseAction('portal', 'Delete');
    await fireEvent.click(
      within(screen.getByRole('dialog')).getByRole('button', { name: 'Delete' }),
    );
    await screen.findByRole('alert');
    expect(row('portal')).toBeTruthy();
  });
});

describe('the credential form', () => {
  it('opens empty each time, so a cancelled value does not come back', async () => {
    vi.mocked(getCredentialGrants).mockResolvedValue(settings());
    render(CredentialsCard);
    await screen.findByText('portal.example');
    await fireEvent.click(screen.getByRole('button', { name: 'Add credential' }));
    const value = screen.getByLabelText(/^Secret/) as HTMLInputElement;
    await fireEvent.input(value, { target: { value: 'sk-or-secret' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    await fireEvent.click(screen.getByRole('button', { name: 'Add credential' }));
    expect((screen.getByLabelText(/^Secret/) as HTMLInputElement).value).toBe('');
    expect(document.body.textContent).not.toContain('sk-or-secret');
  });

  it('opens Edit for an Istota credential with its site filled in', async () => {
    vi.mocked(getCredentialGrants).mockResolvedValue(settings({ credentials: [local()] }));
    render(CredentialsCard);
    await screen.findByText('openrouter.ai');
    await chooseAction('openrouter_key', 'Edit');
    const dialog = screen.getByRole('dialog', { name: 'Edit openrouter_key' });
    expect((within(dialog).getByLabelText('Site') as HTMLInputElement).value).toBe('openrouter.ai');
  });
});

it('labels local and vault credentials with two-factor', async () => {
  vi.mocked(getCredentialGrants).mockResolvedValue(
    settings({
      credentials: [portal({ otp: true }), local({ otp: true, otp_set: true })],
    }),
  );
  render(CredentialsCard);
  await waitFor(() => expect(screen.getAllByText('2FA')).toHaveLength(2));
});

function made(over: Partial<CredentialSummary> = {}): CredentialSummary {
  return portal({
    name: 'generated_acme',
    source: 'generated',
    hosts: ['acme.example'],
    otp: true,
    ...over,
  });
}

describe('generated credentials', () => {
  it('retires after confirmation and keeps exported copies', async () => {
    vi.mocked(getCredentialGrants).mockResolvedValue(settings({ credentials: [made()] }));
    vi.mocked(deleteCredential).mockResolvedValue({ ok: true, deleted: true });
    render(CredentialsCard);
    await screen.findByText('acme.example');
    await chooseAction('generated_acme', 'Retire');
    const dialog = screen.getByRole('dialog', { name: 'Retire credential' });
    expect(words(dialog)).toContain(
      'exported copies stay as they are. You can restore it from history',
    );
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Retire' }));
    await waitFor(() => expect(deleteCredential).toHaveBeenCalledWith('generated_acme'));
  });

  it('shows recovery codes only after an emailed confirmation', async () => {
    vi.mocked(getCredentialGrants).mockResolvedValue(
      settings({ credentials: [made({ recovery: true })] }),
    );
    vi.mocked(startStepUp).mockResolvedValue({
      request_id: 'r',
      expires_at: 'later',
      method: 'email' as const,
      email_hint: 'a•••@example.com',
    });
    vi.mocked(showRecoveryCodes).mockResolvedValue({
      codes: ['fixture-rc-1111', 'fixture-rc-2222'],
      spent: [0],
      format: 'codes',
    });
    render(CredentialsCard);
    await screen.findByText('acme.example');
    await chooseAction('generated_acme', 'Show recovery codes');
    await screen.findByText(/a•••@example.com/);
    expect(showRecoveryCodes).not.toHaveBeenCalled();
    await fireEvent.input(screen.getByLabelText('Confirmation code'), {
      target: { value: '123456' },
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Confirm' }));
    expect((await screen.findByTestId('recovery-codes')).textContent).toBe(
      '(used) fixture-rc-1111\nfixture-rc-2222',
    );
    expect(showRecoveryCodes).toHaveBeenCalledWith('generated_acme', {
      request_id: 'r',
      code: '123456',
    });
  });

  it('offers no reveal for a generated credential without codes', async () => {
    vi.mocked(getCredentialGrants).mockResolvedValue(settings({ credentials: [made()] }));
    render(CredentialsCard);
    await screen.findByText('acme.example');
    expect(await menuLabels('generated_acme')).not.toContain('Show recovery codes');
  });
});
