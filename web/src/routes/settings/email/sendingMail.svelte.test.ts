/**
 * Settings > Email, Sending mail: the user's own outbound approval level (the
 * mail-outbound-setting spec, Stage 2). The levels on offer come from the
 * payload, which leaves out anything below the server's floor; the choice is
 * saved as `outbound_approval` through the profile PUT, alone in the patch.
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
    thread_grant_idle_days: 30,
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

const DEFAULT_LABEL = 'Use the default for this server (Ask me, except for people I trust)';
const THREADS_LABEL = "Ask me, except for people I trust and threads I'm part of";

async function mount() {
  render(Harness, { component: EmailPage, layout: SettingsLayout, user: person });
  await screen.findByRole('heading', { name: 'Mail from other people' });
}

function trigger() {
  return screen.getByRole('button', { name: selectName('Approval') });
}

async function open() {
  const button = trigger();
  await fireEvent.pointerDown(button, { pointerType: 'mouse', button: 0 });
  await fireEvent.pointerUp(button, { pointerType: 'mouse', button: 0 });
  await fireEvent.click(button);
}

async function pick(label: string) {
  await open();
  const option = await screen.findByRole('option', { name: label });
  await fireEvent.pointerUp(option, { pointerType: 'mouse', button: 0 });
  await fireEvent.click(option);
}

afterEach(() => cleanup());
beforeEach(() => {
  vi.clearAllMocks();
  current.profile = profile();
});

describe('the Sending mail card', () => {
  it('shows the server default when nothing is chosen, naming what it resolves to', async () => {
    await mount();
    expect(await screen.findByRole('heading', { name: 'Sending mail' })).toBeInTheDocument();
    expect(trigger()).toHaveTextContent(DEFAULT_LABEL);
    // A floor of `off` binds nobody, so no floor line.
    expect(screen.queryByText(/This server requires at least/)).toBeNull();
  });

  it('offers the levels the payload lists, each with what it allows', async () => {
    await mount();
    await open();
    for (const name of [
      DEFAULT_LABEL,
      'Never ask me',
      THREADS_LABEL,
      'Ask me, except for people I trust',
      'Ask me before every mail',
    ]) {
      expect(await screen.findByRole('option', { name })).toBeTruthy();
    }
    expect(screen.getByText(/sends mail to anyone without asking you first/)).toBeInTheDocument();
  });

  it("describes the thread level with the server's lapse in days", async () => {
    current.profile = profile({ thread_grant_idle_days: 14 });
    await mount();
    await open();
    expect(await screen.findByRole('option', { name: THREADS_LABEL })).toBeTruthy();
    expect(
      screen.getByText(/goes back to approval after 14 days with no mail from Istota/),
    ).toBeInTheDocument();
  });

  it('saves the thread level', async () => {
    await mount();
    await pick(THREADS_LABEL);
    await fireEvent.click(screen.getByRole('button', { name: 'Save changes' }));
    await waitFor(() =>
      expect(api.updateProfile).toHaveBeenCalledExactlyOnceWith({
        outbound_approval: 'outside_threads',
      }),
    );
  });

  it('offers nothing below the floor, and names the floor', async () => {
    current.profile = profile({
      outbound_approval_options: ['', 'untrusted', 'all'],
      outbound_approval_floor: 'untrusted',
    });
    await mount();
    expect(
      screen.getByText('This server requires at least: Ask me, except for people I trust.'),
    ).toBeInTheDocument();
    await open();
    expect(await screen.findByRole('option', { name: 'Ask me before every mail' })).toBeTruthy();
    expect(screen.queryByRole('option', { name: 'Never ask me' })).toBeNull();
  });

  it('shows a stored level below the floor as stored, and does not offer it again', async () => {
    current.profile = profile({
      outbound_approval: 'off',
      outbound_approval_options: ['', 'untrusted', 'all'],
      outbound_approval_floor: 'untrusted',
    });
    await mount();
    expect(trigger()).toHaveTextContent('Never ask me');
    await open();
    const stored = await screen.findByRole('option', { name: 'Never ask me' });
    expect(stored).toHaveAttribute('data-disabled');
    expect(
      await screen.findByRole('option', { name: 'Ask me before every mail' }),
    ).not.toHaveAttribute('data-disabled');
  });

  it('saves the choice, and only that field, through the profile PUT', async () => {
    await mount();
    await pick('Never ask me');
    await fireEvent.click(screen.getByRole('button', { name: 'Save changes' }));
    await waitFor(() =>
      expect(api.updateProfile).toHaveBeenCalledExactlyOnceWith({ outbound_approval: 'off' }),
    );
  });

  it('saves the server default as an empty value', async () => {
    current.profile = profile({ outbound_approval: 'all' });
    await mount();
    await pick(DEFAULT_LABEL);
    await fireEvent.click(screen.getByRole('button', { name: 'Save changes' }));
    await waitFor(() =>
      expect(api.updateProfile).toHaveBeenCalledExactlyOnceWith({ outbound_approval: '' }),
    );
  });

  it('shows a managed level with no way to change it', async () => {
    current.profile = profile({ managed: ['outbound_approval'], outbound_approval: 'all' });
    await mount();
    expect(trigger()).toBeDisabled();
    expect(screen.getByText('Set by your administrator')).toBeInTheDocument();
  });

  it('is not shown by a server that predates the setting', async () => {
    current.profile = profile({ outbound_approval_options: undefined });
    await mount();
    expect(screen.queryByRole('heading', { name: 'Sending mail' })).toBeNull();
  });
});
