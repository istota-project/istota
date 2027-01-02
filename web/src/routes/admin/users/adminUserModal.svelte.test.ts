/**
 * The admin user editor: one user's settings in a modal off the Users page.
 *
 * Driven against the `$lib/api` double, so what is asserted is what the
 * editor sends — only the changed keys, the login email through its own
 * route, the reset through its own — and how it reports a refusal.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import type { AdminUserDetail } from '$lib/api';
const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);
import AdminUserModal from './AdminUserModal.svelte';

function detail(overrides: Partial<AdminUserDetail> = {}): AdminUserDetail {
  return {
    user_id: 'bob',
    is_admin: false,
    identity: {
      email: 'bob@example.com',
      disabled: false,
      last_login_at: null,
      state: 'passwordless',
    },
    profile: {
      display_name: 'Bob',
      timezone: 'UTC',
      email_addresses: ['bob@example.com'],
      trusted_email_senders: [],
      quiet_email_senders: [],
      outbound_approval: '',
      answer_unknown_senders: '',
      correspondent_user_md: '',
      disabled_skills: [],
      disabled_modules: [],
      max_foreground_workers: 0,
      max_background_workers: 0,
      sms_phone_number: '+15550100002',
      correspondent_scopes: [],
      weak_turn_scopes: [],
    },
    channels: { log_channel: 'logtoken', alerts_channel: '' },
    whatsapp: {
      number: '+15550100002',
      status: 'enrolled',
      identity: '3f2a…9c1b',
      provider: 'baileys',
      last_seen_at: null,
    },
    managed: [],
    options: {
      modules: ['feeds', 'money'],
      skills: ['browse', 'email'],
      correspondent_scopes: ['web', 'calendar', 'contacts'],
      correspondent_default_scopes: ['email', 'markets', 'skills', 'transcribe', 'whisper'],
      weak_turn_options: { defaults: ['calendar', 'markets'], choices: ['bookmarks', 'relay'] },
      outbound_approval: ['', 'off', 'outside_threads', 'untrusted', 'all'],
      outbound_approval_floor: 'untrusted',
      outbound_approval_default: 'all',
      answer_unknown_senders: ['', 'on', 'off'],
      correspondent_user_md: ['', 'on', 'off'],
      answer_unknown_senders_default: false,
      email_enabled: true,
      email_login_enabled: true,
      sms_enabled: true,
      whatsapp_enabled: true,
    },
    ...overrides,
  };
}

const PROOF = { request_id: 'r1', password: 'my passphrase' };

/** The step-up dialog the login save opens, answered with the account password. */
async function confirmWithPassword() {
  const confirm = await screen.findByRole('dialog', { name: 'Confirm sensitive action' });
  await fireEvent.input(await within(confirm).findByLabelText('Account password'), {
    target: { value: PROOF.password },
  });
  await fireEvent.click(within(confirm).getByRole('button', { name: 'Confirm' }));
}

const props = () => ({
  userId: 'bob',
  onClose: vi.fn(),
  onChanged: vi.fn(),
  onSignedOut: vi.fn(),
});

async function open(d: AdminUserDetail = detail()) {
  api.getAdminUser.mockResolvedValue(d);
  const p = props();
  render(AdminUserModal, p);
  const dialog = await screen.findByRole('dialog', { name: /Settings for/ });
  return { dialog, ...p };
}

afterEach(cleanup);
beforeEach(() => {
  vi.clearAllMocks();
  api.updateAdminUser.mockImplementation(async () => detail());
  api.startStepUp.mockResolvedValue({
    method: 'password',
    methods: ['password'],
    request_id: PROOF.request_id,
    expires_at: '',
  });
});

describe('the admin user editor', () => {
  it('loads the user and sends only the changed keys on save', async () => {
    const { dialog, onChanged, onClose } = await open(
      detail({ profile: { ...detail().profile, full_name: '' } }),
    );
    expect(api.getAdminUser).toHaveBeenCalledWith('bob');
    for (const [label, value] of [
      [/Display name/, 'Robert'],
      [/Full name/, 'Robert Example'],
    ] as const) {
      const name = within(dialog).getByRole('textbox', { name: label });
      await fireEvent.input(name, { target: { value } });
    }
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() =>
      expect(api.updateAdminUser).toHaveBeenCalledWith('bob', {
        display_name: 'Robert',
        full_name: 'Robert Example',
      }),
    );
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(onChanged).toHaveBeenCalled();
  });

  const develop = (dialog: HTMLElement) =>
    within(dialog).queryByRole('checkbox', { name: 'Let the bot write code for this user' });

  it('gives the develop permission, and says what taking it away does', async () => {
    const off = detail({ permissions: [], holds_every_permission: false });
    off.options.developer_enabled = true;
    const first = await open(off);
    expect(develop(first.dialog)).not.toBeChecked();
    await fireEvent.click(develop(first.dialog)!);
    await fireEvent.click(within(first.dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(api.updateAdminUser).toHaveBeenCalledWith('bob', { develop: true }));
    cleanup();

    // Granted and then switched off on the server: still shown, to be taken away.
    const { dialog } = await open(detail({ permissions: ['develop'] }));
    expect(develop(dialog)).toBeChecked();
    expect(within(dialog).queryByText(/stops the tasks/)).toBeNull();
    await fireEvent.click(develop(dialog)!);
    expect(within(dialog).getByText(/stops the tasks/)).toBeTruthy();
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() =>
      expect(api.updateAdminUser).toHaveBeenLastCalledWith('bob', { develop: false }),
    );
  });

  it('shows the develop permission on and locked for an admin, and nowhere without [developer]', async () => {
    const admin = detail({ is_admin: true, permissions: [], holds_every_permission: true });
    admin.options.developer_enabled = true;
    const { dialog } = await open(admin);
    expect(develop(dialog)).toBeChecked();
    expect(develop(dialog)).toBeDisabled();
    expect(within(dialog).getByRole('button', { name: 'Save' })).toBeDisabled();
    cleanup();
    expect(develop((await open()).dialog)).toBeNull();
  });

  it('disables a managed field and badges it, and leaves the rest editable', async () => {
    const { dialog } = await open(detail({ managed: ['email_addresses', 'disabled_modules'] }));
    const addresses = within(dialog).getByRole('textbox', { name: /Email addresses/ });
    expect(addresses).toBeDisabled();
    expect(within(dialog).getAllByText('Set by deployment')).toHaveLength(2);
    expect(within(dialog).getByRole('button', { name: 'feeds' })).toBeDisabled();
    expect(within(dialog).getByRole('combobox', { name: 'Disabled skills' })).not.toBeDisabled();
    expect(within(dialog).getByRole('textbox', { name: /Display name/ })).not.toBeDisabled();
  });

  it('shows managed disabled skills as chips with no way to change them', async () => {
    const managed = detail({ managed: ['disabled_skills'] });
    managed.profile.disabled_skills = ['browse'];
    const { dialog } = await open(managed);
    expect(within(dialog).getByText('browse')).toBeTruthy();
    expect(within(dialog).queryByRole('button', { name: 'Remove browse' })).toBeNull();
    expect(within(dialog).queryByRole('combobox', { name: 'Disabled skills' })).toBeNull();
  });

  it('marks the field a 409 names and keeps the draft', async () => {
    api.updateAdminUser.mockRejectedValueOnce(
      new api.AdminUserWriteError('Already assigned to alice.', ['sms_phone_number']),
    );
    const { dialog, onClose } = await open();
    const sms = within(dialog).getByRole('textbox', { name: /SMS number/ });
    await fireEvent.input(sms, { target: { value: '+15550100009' } });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    expect(await within(dialog).findByText('Already assigned to alice.')).toBeTruthy();
    expect(sms).toHaveAttribute('aria-invalid', 'true');
    expect(sms).toHaveValue('+15550100009');
    expect(onClose).not.toHaveBeenCalled();
  });

  it('turns a skill off by picking it from the search list, and back on from its chip', async () => {
    const { dialog } = await open();
    const search = within(dialog).getByRole('combobox', { name: 'Disabled skills' });
    await fireEvent.input(search, { target: { value: 'brow' } });
    await fireEvent.keyDown(search, { key: 'ArrowDown' });
    await fireEvent.keyDown(search, { key: 'Enter' });
    await within(dialog).findByRole('button', { name: 'Remove browse' });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() =>
      expect(api.updateAdminUser).toHaveBeenCalledWith('bob', { disabled_skills: ['browse'] }),
    );
  });

  describe('what mail from others may also use', () => {
    const NAME = 'Also available to mail from others';

    it('says what such mail keeps, and adds a scope and the web token', async () => {
      const { dialog } = await open();
      expect(within(dialog).getByText(/can use only email, markets, skills/)).toBeTruthy();
      expect(within(dialog).getByText(/writes included/)).toBeTruthy();
      const search = within(dialog).getByRole('combobox', { name: NAME });
      await fireEvent.input(search, { target: { value: 'cal' } });
      await fireEvent.keyDown(search, { key: 'ArrowDown' });
      await fireEvent.keyDown(search, { key: 'Enter' });
      await within(dialog).findByRole('button', { name: 'Remove calendar' });
      await fireEvent.input(search, { target: { value: 'web' } });
      await fireEvent.keyDown(search, { key: 'ArrowDown' });
      await fireEvent.keyDown(search, { key: 'Enter' });
      await within(dialog).findByRole('button', { name: 'Remove web (search and fetch)' });
      await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
      await waitFor(() =>
        expect(api.updateAdminUser).toHaveBeenCalledWith('bob', {
          correspondent_scopes: ['calendar', 'web'],
        }),
      );
    });

    it('offers only what the server offers', async () => {
      const { dialog } = await open();
      const search = within(dialog).getByRole('combobox', { name: NAME });
      await fireEvent.input(search, { target: { value: 'files' } });
      await fireEvent.keyDown(search, { key: 'ArrowDown' });
      await fireEvent.keyDown(search, { key: 'Enter' });
      expect(within(dialog).queryByRole('button', { name: 'Remove files' })).toBeNull();
      expect(within(dialog).queryByText(/recall/i)).toBeNull();
    });

    it('shows a server refusal beside the field and keeps the draft', async () => {
      api.updateAdminUser.mockRejectedValueOnce(
        new api.AdminUserWriteError('correspondent_scopes may not name files', [
          'correspondent_scopes',
        ]),
      );
      const stored = detail();
      stored.profile.correspondent_scopes = ['files', 'calendar'];
      const { dialog, onClose } = await open(stored);
      await fireEvent.click(within(dialog).getByRole('button', { name: 'Remove calendar' }));
      await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
      expect(await within(dialog).findByText(/may not name files/)).toBeTruthy();
      // A hand-edited name the list does not offer stays visible and removable.
      expect(within(dialog).getByRole('button', { name: 'Remove files' })).toBeTruthy();
      expect(within(dialog).queryByRole('button', { name: 'Remove calendar' })).toBeNull();
      expect(onClose).not.toHaveBeenCalled();
    });

    it('locks the control when the deployment manages it', async () => {
      const managed = detail({ managed: ['correspondent_scopes'] });
      managed.profile.correspondent_scopes = ['calendar'];
      const { dialog } = await open(managed);
      expect(within(dialog).getByText('Set by deployment')).toBeTruthy();
      expect(within(dialog).getByText('calendar')).toBeTruthy();
      expect(within(dialog).queryByRole('button', { name: 'Remove calendar' })).toBeNull();
      expect(within(dialog).queryByRole('combobox', { name: NAME })).toBeNull();
    });
  });

  describe('what a text message may also use', () => {
    const NAME = 'Also available to text messages';

    it('names the defaults as fixed and adds a choice to the PATCH', async () => {
      const { dialog } = await open();
      expect(
        within(dialog).getByText(/A text message can use only calendar, markets\./),
      ).toBeTruthy();
      const search = within(dialog).getByRole('combobox', { name: NAME });
      await fireEvent.input(search, { target: { value: 'calendar' } });
      await fireEvent.keyDown(search, { key: 'ArrowDown' });
      await fireEvent.keyDown(search, { key: 'Enter' });
      // A default is not a choice: nothing to add.
      expect(within(dialog).queryByRole('button', { name: 'Remove calendar' })).toBeNull();
      await fireEvent.input(search, { target: { value: 'rel' } });
      await fireEvent.keyDown(search, { key: 'ArrowDown' });
      await fireEvent.keyDown(search, { key: 'Enter' });
      await within(dialog).findByRole('button', { name: 'Remove relay' });
      await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
      await waitFor(() =>
        expect(api.updateAdminUser).toHaveBeenCalledWith('bob', { weak_turn_scopes: ['relay'] }),
      );
    });

    it('keeps a stored name the server no longer offers removable', async () => {
      const stored = detail();
      stored.profile.weak_turn_scopes = ['retired', 'bookmarks'];
      const { dialog } = await open(stored);
      await fireEvent.click(within(dialog).getByRole('button', { name: 'Remove retired' }));
      await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
      await waitFor(() =>
        expect(api.updateAdminUser).toHaveBeenCalledWith('bob', {
          weak_turn_scopes: ['bookmarks'],
        }),
      );
    });

    it('locks the control when the deployment manages it', async () => {
      const managed = detail({ managed: ['weak_turn_scopes'] });
      managed.profile.weak_turn_scopes = ['relay'];
      const { dialog } = await open(managed);
      expect(within(dialog).getByText('relay')).toBeTruthy();
      expect(within(dialog).queryByRole('button', { name: 'Remove relay' })).toBeNull();
      expect(within(dialog).queryByRole('combobox', { name: NAME })).toBeNull();
    });

    it('names no defaults when the server could not read them', async () => {
      const unread = detail();
      unread.options.weak_turn_options = { defaults: [], choices: [] };
      const { dialog } = await open(unread);
      expect(within(dialog).queryByText(/A text message can use only/)).toBeNull();
      expect(within(dialog).getByText(/whoever holds the number can ask/)).toBeTruthy();
    });

    it('is not shown without SMS', async () => {
      const { dialog } = await open(
        detail({
          options: { ...detail().options, sms_enabled: false },
          profile: { ...detail().profile, sms_phone_number: '' },
        }),
      );
      expect(within(dialog).queryByRole('combobox', { name: NAME })).toBeNull();
    });
  });

  it('warns before changing the login email, and saves it through its own route', async () => {
    api.setAdminUserIdentity.mockResolvedValue(
      detail({
        identity: {
          email: 'robert@example.com',
          disabled: false,
          last_login_at: null,
          state: 'passwordless',
        },
      }),
    );
    const { dialog } = await open();
    const warning = /signs this user out everywhere/;
    expect(within(dialog).queryByText(warning)).toBeNull();
    const login = within(dialog).getByRole('textbox', { name: /Login email/ });
    await fireEvent.input(login, { target: { value: 'robert@example.com' } });
    expect(within(dialog).getByText(warning)).toBeTruthy();
    // Not listed yet, so the append defaults on; a change does not invite.
    expect(within(dialog).getByRole('checkbox', { name: /Also add/ })).toBeChecked();
    expect(within(dialog).getByRole('checkbox', { name: /Send invitation/ })).not.toBeChecked();
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Change login email' }));
    await confirmWithPassword();
    await waitFor(() =>
      expect(api.setAdminUserIdentity).toHaveBeenCalledWith(
        'bob',
        {
          email: 'robert@example.com',
          invite: false,
          add_to_addresses: true,
        },
        PROOF,
      ),
    );
    expect(api.updateAdminUser).not.toHaveBeenCalled();
    expect(await within(dialog).findByRole('status')).toHaveTextContent('Login email saved');
  });

  it('sends no login email without a confirmation, and keeps a refused one in its dialog', async () => {
    api.setAdminUserIdentity.mockRejectedValue(
      new api.GroupApiError(403, '', 'That password was not accepted. Try again.', 'bad'),
    );
    const { dialog } = await open();
    await fireEvent.input(within(dialog).getByRole('textbox', { name: /Login email/ }), {
      target: { value: 'robert@example.com' },
    });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Change login email' }));
    const confirm = await screen.findByRole('dialog', { name: 'Confirm sensitive action' });
    expect(api.startStepUp).toHaveBeenCalledWith('admin_identity_change', 'bob');
    expect(api.setAdminUserIdentity).not.toHaveBeenCalled();
    await confirmWithPassword();
    expect(await within(confirm).findByRole('alert')).toHaveTextContent('was not accepted');
    expect(within(dialog).queryByText(/was not accepted/)).toBeNull();
  });

  it('keeps the address a login save appended when the list has unsaved edits', async () => {
    api.setAdminUserIdentity.mockResolvedValue(
      detail({
        identity: {
          email: 'robert@example.com',
          disabled: false,
          last_login_at: null,
          state: 'passwordless',
        },
        profile: {
          ...detail().profile,
          email_addresses: ['bob@example.com', 'robert@example.com'],
        },
      }),
    );
    const { dialog } = await open();
    await fireEvent.input(within(dialog).getByRole('textbox', { name: /Email addresses/ }), {
      target: { value: 'bob@example.com, b2@example.com' },
    });
    await fireEvent.input(within(dialog).getByRole('textbox', { name: /Login email/ }), {
      target: { value: 'robert@example.com' },
    });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Change login email' }));
    await confirmWithPassword();
    await within(dialog).findByRole('status');
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() =>
      expect(api.updateAdminUser).toHaveBeenCalledWith('bob', {
        email_addresses: ['bob@example.com', 'b2@example.com', 'robert@example.com'],
      }),
    );
  });

  it('stays open after a field save when a typed login email is not saved yet', async () => {
    const { dialog, onClose } = await open();
    await fireEvent.input(within(dialog).getByRole('textbox', { name: /Display name/ }), {
      target: { value: 'Robert' },
    });
    await fireEvent.input(within(dialog).getByRole('textbox', { name: /Login email/ }), {
      target: { value: 'robert@example.com' },
    });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(api.updateAdminUser).toHaveBeenCalled());
    expect(onClose).not.toHaveBeenCalled();
    expect(within(dialog).getByRole('textbox', { name: /Login email/ })).toHaveValue(
      'robert@example.com',
    );
    expect(api.setAdminUserIdentity).not.toHaveBeenCalled();
  });

  it('reports a refusal of a field with no error slot on screen in the banner', async () => {
    api.updateAdminUser.mockRejectedValueOnce(
      new api.AdminUserWriteError('Must be exact E.164.', ['sms_phone_number']),
    );
    const { dialog } = await open(
      detail({
        options: { ...detail().options, sms_enabled: false },
        profile: { ...detail().profile, sms_phone_number: '' },
      }),
    );
    await fireEvent.input(within(dialog).getByRole('textbox', { name: /Display name/ }), {
      target: { value: 'Robert' },
    });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    expect(await within(dialog).findByRole('alert')).toHaveTextContent('Must be exact E.164.');
  });

  it('copies the SMS number into the WhatsApp field', async () => {
    const { dialog } = await open(
      detail({
        whatsapp: {
          number: '',
          status: 'unbound',
          identity: null,
          provider: null,
          last_seen_at: null,
        },
      }),
    );
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Same as SMS' }));
    expect(within(dialog).getByRole('textbox', { name: 'WhatsApp number' })).toHaveValue(
      '+15550100002',
    );
  });

  it('warns before changing an enrolled number', async () => {
    const { dialog } = await open();
    expect(within(dialog).getByText('Enrolled · Baileys')).toBeTruthy();
    const number = within(dialog).getByRole('textbox', { name: 'WhatsApp number' });
    await fireEvent.input(number, { target: { value: '+15550100003' } });
    expect(within(dialog).getByText(/discards the current enrollment/)).toBeTruthy();
  });

  it('shows a number on hold as enrolled, with the reset still offered', async () => {
    const { dialog } = await open(
      detail({
        whatsapp: {
          number: '+15550100002',
          status: 'held',
          identity: null,
          provider: 'baileys',
          last_seen_at: null,
        },
      }),
    );
    expect(within(dialog).getByText('On hold')).toBeTruthy();
    expect(within(dialog).getByRole('button', { name: 'Reset identity' })).toBeTruthy();
  });

  it('resets the WhatsApp identity only after the confirmation', async () => {
    api.resetAdminUserWhatsApp.mockResolvedValue(
      detail({
        whatsapp: {
          number: '+15550100002',
          status: 'awaiting_first_message',
          identity: null,
          provider: null,
          last_seen_at: null,
        },
      }),
    );
    const { dialog } = await open();
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Reset identity' }));
    const confirm = await screen.findByRole('dialog', { name: 'Reset WhatsApp identity' });
    expect(confirm).toHaveTextContent('Keeps the number');
    expect(api.resetAdminUserWhatsApp).not.toHaveBeenCalled();
    await fireEvent.click(within(confirm).getByRole('button', { name: 'Reset identity' }));
    await waitFor(() => expect(api.resetAdminUserWhatsApp).toHaveBeenCalledWith('bob'));
    expect(await within(dialog).findByText('Waiting for first message')).toBeTruthy();
  });

  it('hides a phone surface the deployment has off, unless a value is stored', async () => {
    const off = {
      ...detail().options,
      sms_enabled: false,
      whatsapp_enabled: false,
    };
    const { dialog } = await open(
      detail({
        options: off,
        profile: { ...detail().profile, sms_phone_number: '' },
      }),
    );
    expect(within(dialog).queryByRole('textbox', { name: /SMS number/ })).toBeNull();
    // The enrolled WhatsApp binding is stored, so it stays where it can be cleared.
    expect(within(dialog).getByRole('textbox', { name: 'WhatsApp number' })).toBeTruthy();
    cleanup();

    const { dialog: bare } = await open(
      detail({
        options: off,
        profile: { ...detail().profile, sms_phone_number: '' },
        whatsapp: {
          number: '',
          status: 'unbound',
          identity: null,
          provider: null,
          last_seen_at: null,
        },
      }),
    );
    expect(within(bare).queryByRole('textbox', { name: /SMS number/ })).toBeNull();
    expect(within(bare).queryByRole('textbox', { name: 'WhatsApp number' })).toBeNull();
  });

  it('words outbound approval from the table the user sees, and holds the floor', async () => {
    const { dialog } = await open();
    const trigger = within(dialog).getByRole('button', { name: /^Outbound approval/ });
    expect(trigger).toHaveTextContent('Deployment default (Ask first for every mail)');
    await fireEvent.pointerDown(trigger, { pointerType: 'mouse', button: 0 });
    await fireEvent.pointerUp(trigger, { pointerType: 'mouse', button: 0 });
    await fireEvent.click(trigger);
    const off = await screen.findByRole('option', { name: 'Never ask' });
    expect(off).toHaveAttribute('data-disabled');
    // Below the untrusted floor too, and worded from the same table.
    expect(
      await screen.findByRole('option', {
        name: 'Ask first, except for trusted people and threads the user is part of',
      }),
    ).toHaveAttribute('data-disabled');
    expect(
      await screen.findByRole('option', { name: 'Ask first, except for trusted people' }),
    ).not.toHaveAttribute('data-disabled');
    expect(screen.queryByRole('option', { name: /Off: send without approval/ })).toBeNull();
  });

  it('sets answering unknown senders and moves the profile default with it', async () => {
    const { dialog } = await open();
    const answer = within(dialog).getByRole('button', {
      name: /^First mail from someone new/,
    });
    const profileTrigger = () =>
      within(dialog).getByRole('button', { name: /^What Istota remembers about them/ });
    expect(answer).toHaveTextContent('Deployment default (Ask before reading it)');
    expect(profileTrigger()).toHaveTextContent('Default (Use it to answer others)');
    await fireEvent.pointerDown(answer, { pointerType: 'mouse', button: 0 });
    await fireEvent.pointerUp(answer, { pointerType: 'mouse', button: 0 });
    await fireEvent.click(answer);
    const on = await screen.findByRole('option', { name: 'Read it and write a reply' });
    await fireEvent.pointerUp(on, { pointerType: 'mouse', button: 0 });
    await fireEvent.click(on);
    expect(profileTrigger()).toHaveTextContent("Default (Don't use it to answer others)");
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() =>
      expect(api.updateAdminUser).toHaveBeenCalledWith('bob', { answer_unknown_senders: 'on' }),
    );
  });

  it("sets the model a user's mail runs on, and shows a refusal beside it", async () => {
    const { dialog } = await open(detail({ profile: { ...detail().profile, mail_model: '' } }));
    const model = within(dialog).getByRole('combobox', { name: /^Model for answering mail/ });
    await fireEvent.input(model, { target: { value: 'fast' } });
    api.updateAdminUser.mockRejectedValueOnce(
      new api.AdminUserWriteError('no model', ['mail_model']),
    );
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() =>
      expect(api.updateAdminUser).toHaveBeenCalledWith('bob', { mail_model: 'fast' }),
    );
    await waitFor(() => expect(model).toHaveAttribute('aria-invalid', 'true'));
  });

  describe('who the account answers to', () => {
    const choices = {
      users: [{ user_id: 'carol', display_name: 'Carol' }],
      groups: [
        {
          group_id: 'support',
          display_name: 'Support',
          rooms: [{ token: 'intake', name: 'Intake' }],
        },
        { group_id: 'office', display_name: 'Office', rooms: [] },
      ],
    };
    function kept(answers_to = '', answers_to_room = '', more: Partial<AdminUserDetail> = {}) {
      const d = detail(more);
      d.profile = { ...d.profile, answers_to, answers_to_room };
      d.options = { ...d.options, answers_to: choices, confirmation_timeout_minutes: 120 };
      return d;
    }
    const control = (dialog: HTMLElement, name: string) =>
      within(dialog).queryByRole('button', { name: new RegExp(`^${name}`) });
    const WHO = 'Notices and questions go to';
    async function pick(dialog: HTMLElement, name: string, option: string) {
      const trigger = control(dialog, name)!;
      await fireEvent.pointerDown(trigger, { pointerType: 'mouse', button: 0 });
      await fireEvent.pointerUp(trigger, { pointerType: 'mouse', button: 0 });
      await fireEvent.click(trigger);
      const choice = await screen.findByRole('option', { name: option });
      await fireEvent.pointerUp(choice, { pointerType: 'mouse', button: 0 });
      await fireEvent.click(choice);
    }
    const save = (dialog: HTMLElement) => within(dialog).getByRole('button', { name: 'Save' });

    it('picks a person, and saves nothing while none is picked', async () => {
      const { dialog } = await open(kept());
      expect(control(dialog, WHO)).toHaveTextContent('Its own user');
      expect(control(dialog, 'Person')).toBeNull();
      expect(within(dialog).queryByText(/New senders wait/)).toBeNull();
      await pick(dialog, WHO, 'A person');
      expect(save(dialog)).toBeDisabled();
      await pick(dialog, 'Person', 'Carol');
      expect(control(dialog, 'Post mail notes in')).toBeNull();
      await fireEvent.click(save(dialog));
      await waitFor(() =>
        expect(api.updateAdminUser).toHaveBeenCalledWith('bob', {
          answers_to: 'user:carol',
          answers_to_room: '',
        }),
      );
    });

    it('picks a group and one of its rooms, and drops the room with the group', async () => {
      const { dialog } = await open(kept('user:carol'));
      await pick(dialog, WHO, 'A group');
      await pick(dialog, 'Group', 'Support');
      expect(control(dialog, 'Post mail notes in')).toHaveTextContent('Notifications only');
      await pick(dialog, 'Post mail notes in', 'Intake');
      await fireEvent.click(save(dialog));
      const sent = { answers_to: 'group:support', answers_to_room: 'intake' };
      await waitFor(() => expect(api.updateAdminUser).toHaveBeenCalledWith('bob', sent));
      cleanup();

      const second = await open(kept('group:support', 'intake'));
      await pick(second.dialog, 'Group', 'Office');
      expect(control(second.dialog, 'Post mail notes in')).toHaveTextContent('Notifications only');
      // Picked again, the stored group brings its room back.
      await pick(second.dialog, 'Group', 'Support');
      expect(save(second.dialog)).toBeDisabled();
      await pick(second.dialog, WHO, 'Its own user');
      await fireEvent.click(save(second.dialog));
      await waitFor(() =>
        expect(api.updateAdminUser).toHaveBeenLastCalledWith('bob', {
          answers_to: '',
          answers_to_room: '',
        }),
      );
    });

    it('sends the pair when only the room changes, and puts a refusal beside its field', async () => {
      api.updateAdminUser.mockRejectedValueOnce(
        new api.AdminUserWriteError('Not one of the rooms of this group.', ['answers_to_room']),
      );
      const { dialog } = await open(kept('group:support'));
      await pick(dialog, 'Post mail notes in', 'Intake');
      await fireEvent.click(save(dialog));
      await within(dialog).findByText('Not one of the rooms of this group.');
      expect(within(dialog).queryByRole('alert', { name: /Not one/ })).toBeNull();
      expect(api.updateAdminUser).toHaveBeenCalledWith('bob', {
        answers_to: 'group:support',
        answers_to_room: 'intake',
      });
    });

    describe('the address its mail is sent from', () => {
      const LABEL = 'Send mail from its own address';
      function sending(answers_to: string, on: boolean, problem = '', more = {}) {
        const d = kept(answers_to, '', more);
        d.profile.send_from_own_address = on;
        d.profile.full_name = '';
        d.options.own_address = { address: problem ? null : 'bob@bot.example.com', problem };
        return d;
      }
      const box = (dialog: HTMLElement) => within(dialog).queryByRole('checkbox', { name: LABEL });

      it('is offered only with somebody to answer to, and names the address', async () => {
        const { dialog } = await open(sending('', false));
        expect(box(dialog)).toBeNull();
        await pick(dialog, WHO, 'A person');
        await pick(dialog, 'Person', 'Carol');
        const seen = (name: string) =>
          within(dialog).getByText(new RegExp(`^Others see ${name} <bob@bot\\.example\\.com>`));
        const full = within(dialog).getByRole('textbox', { name: /^Full name/ });
        await fireEvent.input(full, { target: { value: 'Acme Support' } });
        expect(seen('Acme Support')).toBeTruthy();
        await fireEvent.input(full, { target: { value: '' } });
        expect(seen('Bob')).toBeTruthy();
        await fireEvent.click(box(dialog)!);
        await fireEvent.click(save(dialog));
        await waitFor(() =>
          expect(api.updateAdminUser).toHaveBeenCalledWith('bob', {
            answers_to: 'user:carol',
            answers_to_room: '',
            send_from_own_address: true,
          }),
        );
      });

      it('goes off with the account’s own user, and comes back with the stored choice', async () => {
        const { dialog } = await open(sending('user:carol', true));
        await pick(dialog, WHO, 'Its own user');
        expect(box(dialog)).toBeNull();
        await pick(dialog, WHO, 'A person');
        expect(box(dialog)).toBeChecked();
        expect(save(dialog)).toBeDisabled();
        await pick(dialog, WHO, 'Its own user');
        await fireEvent.click(save(dialog));
        await waitFor(() =>
          expect(api.updateAdminUser).toHaveBeenCalledWith('bob', {
            answers_to: '',
            answers_to_room: '',
            send_from_own_address: false,
          }),
        );
      });

      it('stays as provisioned, and shows a refusal while it is out of sight', async () => {
        api.updateAdminUser.mockRejectedValueOnce(
          new api.AdminUserWriteError('Set elsewhere.', ['send_from_own_address']),
        );
        const { dialog } = await open(
          sending('user:carol', true, '', { managed: ['send_from_own_address'] }),
        );
        await pick(dialog, WHO, 'Its own user');
        await fireEvent.click(save(dialog));
        await within(dialog).findByText('Set elsewhere.');
        expect(api.updateAdminUser).toHaveBeenCalledWith('bob', {
          answers_to: '',
          answers_to_room: '',
        });
      });

      it('says why it has no effect, and lets a stray one be turned off', async () => {
        const first = await open(sending('user:carol', true, '[email] send_as is off'));
        expect(within(first.dialog).getByText('No effect: [email] send_as is off.')).toBeTruthy();
        cleanup();
        const { dialog } = await open(sending('', true));
        expect(
          within(dialog).getByText('No effect: the account has a user of its own.'),
        ).toBeTruthy();
        await fireEvent.click(box(dialog)!);
        await fireEvent.click(save(dialog));
        await waitFor(() =>
          expect(api.updateAdminUser).toHaveBeenCalledWith('bob', {
            send_from_own_address: false,
          }),
        );
      });
    });

    it('keeps a room and a group that are gone, and says so', async () => {
      const first = await open(kept('group:support', 'old'));
      expect(within(first.dialog).getByText(/This room is no longer available/)).toBeTruthy();
      expect(save(first.dialog)).toBeDisabled();
      cleanup();
      const { dialog } = await open(kept('group:closed'));
      expect(control(dialog, 'Group')).toHaveTextContent('closed');
      expect(within(dialog).getByText('This group is no longer available.')).toBeTruthy();
    });

    it("warns while a stranger waits for approval, by the server's own time", async () => {
      const d = kept('user:carol');
      d.options.confirmation_timeout_minutes = 45;
      const { dialog } = await open(d);
      expect(within(dialog).getByText(/dropped after 45 minutes/)).toBeTruthy();
      await pick(dialog, 'First mail from someone new', 'Read it and write a reply');
      expect(within(dialog).queryByText(/New senders wait/)).toBeNull();
    });

    it('is off for an admin account, whatever is stored', async () => {
      const { dialog } = await open(
        kept('user:carol', '', { is_admin: true, holds_every_permission: true }),
      );
      expect(control(dialog, WHO)).toBeDisabled();
      expect(control(dialog, WHO)).toHaveTextContent('Its own user');
      expect(control(dialog, 'Person')).toBeNull();
      expect(within(dialog).getByText('An admin account always answers for itself.')).toBeTruthy();
    });

    it('never shows the internal word, and is absent on an older backend', async () => {
      const { dialog } = await open(kept('group:support', 'intake'));
      expect(dialog.textContent?.toLowerCase()).not.toContain('keeper');
      cleanup();
      expect(control((await open()).dialog, WHO)).toBeNull();
    });
  });

  it('leaves the correspondence fields out for a backend that predates them', async () => {
    const d = detail();
    d.options.answer_unknown_senders = undefined;
    d.options.correspondent_user_md = undefined;
    const { dialog } = await open(d);
    expect(
      within(dialog).queryByRole('button', { name: /^First mail from someone new/ }),
    ).toBeNull();
  });

  it('asks before closing over unsaved changes', async () => {
    const { dialog, onClose } = await open();
    await fireEvent.input(within(dialog).getByRole('textbox', { name: /Display name/ }), {
      target: { value: 'Robert' },
    });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    const confirm = await screen.findByRole('dialog', { name: 'Discard changes' });
    expect(onClose).not.toHaveBeenCalled();
    await fireEvent.click(within(confirm).getByRole('button', { name: 'Discard' }));
    expect(onClose).toHaveBeenCalled();
    expect(api.updateAdminUser).not.toHaveBeenCalled();
  });
});
