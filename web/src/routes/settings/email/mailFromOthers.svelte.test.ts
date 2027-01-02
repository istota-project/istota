/**
 * Settings > Email: whether a stranger's first mail is read without asking, what
 * that and the sending level do together, and whether USER.md loads on a correspondent's turn
 * (the mail-answer-unknown-senders spec, Stage 4). Each default names what it
 * resolves to; the profile default follows the answering choice in the form.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import { render, cleanup, screen, fireEvent, waitFor } from '@testing-library/svelte';
import type { User, UserProfile } from '$lib/api';

function profile(overrides: Partial<UserProfile> = {}): UserProfile {
  return {
    managed: [],
    user_id: 'alice',
    display_name: 'Alice',
    timezone: 'UTC',
    email_addresses: [],
    trusted_email_senders: [],
    quiet_email_senders: [],
    log_channel: '',
    alerts_channel: '',
    disabled_skills: [],
    disabled_modules: [],
    max_foreground_workers: 0,
    max_background_workers: 0,
    routing: {},
    default_destination: 'talk',
    default_room: '',
    briefing_email_html: true,
    timezone_follow_location: false,
    show_nav_unread_badges: false,
    external_turn_display: 'collapsed',
    relay_delivery: '',
    weak_turn_scopes: [],
    sms_number_bound: false,
    outbound_approval: '',
    outbound_approval_options: ['', 'off', 'outside_threads', 'untrusted', 'all'],
    outbound_approval_floor: 'off',
    outbound_approval_default: 'untrusted',
    outbound_approval_effective: 'untrusted',
    answer_unknown_senders: '',
    answer_unknown_senders_default: false,
    answer_unknown_senders_effective: false,
    correspondent_user_md: '',
    correspondent_user_md_default: true,
    correspondent_user_md_effective: true,
    ...overrides,
  };
}

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
const current = vi.hoisted(() => ({ profile: null as UserProfile | null }));
await fillApiDouble(api, {
  // Catch-all mode off, so there is no Aliases card.
  getMailAliases: vi.fn(async () => {
    throw Object.assign(new Error('off'), { status: 409, body: { error: 'catchall_off' } });
  }),
  getModules: vi.fn(async () => ({ modules: [], skills: [] })),
  getProfile: vi.fn(async () => ({ profile: current.profile })),
  updateProfile: vi.fn(async () => ({ ok: true, fields: [] })),
  getMailModelChoices: vi.fn(async () => ({
    model_aliases: [
      { alias: 'fast', target: 'claude-haiku-5-5', effort: null, efforts: ['low', 'medium'] },
    ],
    models: [],
    default_model: 'claude-sonnet-5-5',
    providers: [],
  })),
  getMailAccounts: vi.fn(async () => {
    throw Object.assign(new Error('Not found'), { status: 404 });
  }),
});

vi.mock('$lib/platform/native', () => ({
  isNativeShell: vi.fn(() => false),
  shellVersion: vi.fn(() => null),
  shellAtLeast: vi.fn(() => false),
  shellRunsServiceWorker: vi.fn(() => false),
  deviceModel: vi.fn(() => 'iPhone'),
  onKeyboardGeometry: vi.fn(() => () => {}),
}));

import EmailPage from './+page.svelte';
import SettingsLayout from '../+layout.svelte';
import Harness from '$lib/currentUserHarness.test.svelte';
import { selectName } from '$lib/test/select';

const person: User = {
  username: 'alice',
  display_name: 'Alice',
  bot_name: 'Istota',
  is_admin: false,
  features: {
    chat: true,
    feeds: false,
    location: false,
    money: false,
    health: false,
    briefings: false,
    google_workspace: false,
    google_workspace_enabled: false,
    admin: false,
  },
};

// Both fields have a hint, whose "?" is part of the label.
const ANSWER = 'First mail from someone new';
const SENDING = 'Sending mail';
const PROFILE = 'What Istota remembers about you';

async function mount() {
  render(Harness, { component: EmailPage, layout: SettingsLayout, user: person });
  await screen.findByRole('heading', { name: 'Mail from other people' });
}

function trigger(label: string) {
  return screen.getByRole('button', { name: selectName(`${label}?`) });
}

async function pick(label: string, option: string, button = trigger(label)) {
  await fireEvent.pointerDown(button, { pointerType: 'mouse', button: 0 });
  await fireEvent.pointerUp(button, { pointerType: 'mouse', button: 0 });
  await fireEvent.click(button);
  const choice = await screen.findByRole('option', { name: option });
  await fireEvent.pointerUp(choice, { pointerType: 'mouse', button: 0 });
  await fireEvent.click(choice);
}

afterEach(() => cleanup());
beforeEach(() => {
  vi.clearAllMocks();
  current.profile = profile();
});

describe('the Mail from other people card', () => {
  it('names what each default resolves to', async () => {
    await mount();
    expect(trigger(ANSWER)).toHaveTextContent('Default (Ask before reading it)');
    expect(trigger(PROFILE)).toHaveTextContent('Default (Use it to answer others)');
  });

  it('follows an install that answers strangers by default', async () => {
    current.profile = profile({ answer_unknown_senders_default: true });
    await mount();
    expect(trigger(ANSWER)).toHaveTextContent('Default (Read it and write a reply)');
    expect(trigger(PROFILE)).toHaveTextContent("Default (Don't use it to answer others)");
  });

  it('moves the profile default with the answering choice, and saves only that field', async () => {
    await mount();
    await pick(ANSWER, 'Read it and write a reply');
    expect(trigger(PROFILE)).toHaveTextContent("Default (Don't use it to answer others)");
    await fireEvent.click(screen.getByRole('button', { name: 'Save changes' }));
    await waitFor(() =>
      expect(api.updateProfile).toHaveBeenCalledExactlyOnceWith({
        answer_unknown_senders: 'on',
      }),
    );
  });

  it('saves an explicit profile choice, and the default as an empty value', async () => {
    current.profile = profile({ answer_unknown_senders: 'on', correspondent_user_md: '' });
    await mount();
    await pick(PROFILE, 'Use it to answer others');
    await pick(ANSWER, 'Default (Ask before reading it)');
    await fireEvent.click(screen.getByRole('button', { name: 'Save changes' }));
    await waitFor(() =>
      expect(api.updateProfile).toHaveBeenCalledExactlyOnceWith({
        answer_unknown_senders: '',
        correspondent_user_md: 'on',
      }),
    );
  });

  it('says what the reading and the sending choice do together, before a save', async () => {
    await mount();
    expect(screen.getByText(/^You are asked twice/)).toBeInTheDocument();
    await pick(ANSWER, 'Read it and write a reply');
    expect(screen.getByText(/which waits for your approval\.$/)).toBeInTheDocument();
    await pick(SENDING, 'Never ask me');
    expect(screen.getByText(/without you being asked/)).toBeInTheDocument();
    await pick(ANSWER, 'Ask before reading it');
    expect(screen.getByText(/^You are asked once/)).toBeInTheDocument();
  });

  it('counts the server floor in what it says', async () => {
    current.profile = profile({
      answer_unknown_senders: 'on',
      outbound_approval: 'off',
      outbound_approval_options: ['', 'untrusted', 'all'],
      outbound_approval_floor: 'untrusted',
    });
    await mount();
    expect(screen.getByText(/which waits for your approval\.$/)).toBeInTheDocument();
  });

  it('reports a refused save', async () => {
    api.updateProfile.mockRejectedValueOnce(
      new Error('answer_unknown_senders must be one of: , on, off'),
    );
    await mount();
    await pick(ANSWER, 'Read it and write a reply');
    await fireEvent.click(screen.getByRole('button', { name: 'Save changes' }));
    expect(await screen.findByText(/answer_unknown_senders must be one of/)).toBeInTheDocument();
  });

  it('shows a managed choice with no way to change it', async () => {
    current.profile = profile({
      managed: ['answer_unknown_senders'],
      answer_unknown_senders: 'on',
    });
    await mount();
    // The badge is part of the label, so the name goes on after it.
    expect(screen.getByRole('button', { name: new RegExp(`^${ANSWER}`) })).toBeDisabled();
    expect(trigger(PROFILE)).not.toBeDisabled();
    expect(screen.getAllByText('Set by your administrator')).toHaveLength(1);
  });

  it('leaves out the choices a server predates, and keeps the sender lists', async () => {
    current.profile = profile({ answer_unknown_senders_default: undefined });
    await mount();
    expect(screen.queryByRole('button', { name: selectName(ANSWER) })).toBeNull();
    expect(screen.queryByRole('button', { name: selectName(PROFILE) })).toBeNull();
    expect(screen.getByRole('textbox', { name: /^Trusted email senders/ })).toBeInTheDocument();
    expect(screen.getByRole('textbox', { name: 'Quiet email senders' })).toBeInTheDocument();
  });

  it('puts an edited sender list in the shared Save, alone', async () => {
    await mount();
    expect(screen.getByRole('button', { name: 'Save changes' })).toBeDisabled();
    await fireEvent.input(screen.getByRole('textbox', { name: /^Trusted email senders/ }), {
      target: { value: 'max@example.com, *@example.org' },
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Save changes' }));
    await waitFor(() =>
      expect(api.updateProfile).toHaveBeenCalledExactlyOnceWith({
        trusted_email_senders: ['max@example.com', '*@example.org'],
      }),
    );
  });

  it('disables a managed sender list and leaves the other editable', async () => {
    current.profile = profile({ managed: ['trusted_email_senders'] });
    await mount();
    expect(screen.getByRole('textbox', { name: /^Trusted email senders/ })).toBeDisabled();
    expect(screen.getByRole('textbox', { name: 'Quiet email senders' })).not.toBeDisabled();
    expect(screen.getAllByText('Set by your administrator')).toHaveLength(1);
  });
});

describe('the Model for answering mail card', () => {
  const model = () => screen.getByRole('combobox', { name: /^Model/ });
  const effort = () => screen.getByRole('button', { name: selectName('Effort') });

  it('is absent on a server that predates it', async () => {
    await mount();
    expect(screen.queryByRole('heading', { name: 'Model for answering mail' })).toBeNull();
  });

  it('stores the model and its effort as one value', async () => {
    current.profile = profile({ mail_model: '' });
    await mount();
    expect(effort()).toBeDisabled();
    await fireEvent.input(model(), { target: { value: 'fast' } });
    await pick('Effort', 'low', effort());
    expect(model()).toHaveValue('fast');
    await fireEvent.click(screen.getByRole('button', { name: 'Save changes' }));
    await waitFor(() =>
      expect(api.updateProfile).toHaveBeenCalledExactlyOnceWith({ mail_model: 'fast:low' }),
    );
  });

  it('clears both with the model', async () => {
    current.profile = profile({ mail_model: 'fast:low' });
    await mount();
    expect(model()).toHaveValue('fast');
    await fireEvent.input(model(), { target: { value: '' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Save changes' }));
    await waitFor(() =>
      expect(api.updateProfile).toHaveBeenCalledExactlyOnceWith({ mail_model: '' }),
    );
  });

  it('says when the stored model is not one the user can pick', async () => {
    current.profile = profile({ mail_model: 'claude-opus-5-5' });
    await mount();
    expect(await screen.findByText(/^Not in your list/)).toBeInTheDocument();
  });
});
