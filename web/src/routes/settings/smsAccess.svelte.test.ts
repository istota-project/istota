/**
 * Preferences → Text messages: what a text may use (the weak-surface spec,
 * Design 3). Shown only with an SMS number bound. The default scopes are fixed,
 * checked rows; the scopes the server offers are toggles saved as
 * `weak_turn_scopes` through the profile PUT, with only that field in the patch.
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
    sms_number_bound: true,
    weak_turn_options: { defaults: ['calendar', 'markets'], choices: ['browse', 'relay'] },
    ...overrides,
  };
}

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
const current = vi.hoisted(() => ({ profile: null as UserProfile | null }));
await fillApiDouble(api, {
  getModules: vi.fn(async () => ({ modules: [], skills: [] })),
  getProfile: vi.fn(async () => ({ profile: current.profile })),
  updateProfile: vi.fn(async () => ({ ok: true, fields: [] })),
});

vi.mock('$lib/platform/native', () => ({
  isNativeShell: vi.fn(() => false),
  shellVersion: vi.fn(() => null),
  shellAtLeast: vi.fn(() => false),
  shellRunsServiceWorker: vi.fn(() => false),
  deviceModel: vi.fn(() => 'iPhone'),
  onKeyboardGeometry: vi.fn(() => () => {}),
}));

import PreferencesPage from './preferences/+page.svelte';
import SettingsLayout from './+layout.svelte';
import Harness from '$lib/currentUserHarness.test.svelte';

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

function box(name: string): HTMLInputElement {
  return screen.getByRole('checkbox', { name }) as HTMLInputElement;
}

async function mount() {
  render(Harness, { component: PreferencesPage, layout: SettingsLayout, user: person });
  await screen.findByRole('heading', { name: 'Preferences' });
}

afterEach(() => cleanup());
beforeEach(() => {
  vi.clearAllMocks();
  current.profile = profile();
});

describe('the Text messages card', () => {
  it('is not shown without an SMS number bound', async () => {
    current.profile = profile({ sms_number_bound: false, weak_turn_scopes: ['browse'] });
    await mount();
    expect(screen.queryByRole('heading', { name: 'Text messages' })).toBeNull();
    expect(screen.queryByRole('checkbox', { name: 'browse' })).toBeNull();
  });

  it('shows the defaults as fixed, checked rows and the choices as toggles', async () => {
    await mount();
    expect(await screen.findByRole('heading', { name: 'Text messages' })).toBeInTheDocument();
    expect(screen.getByText(/SMS cannot prove who sent a text/)).toBeInTheDocument();
    for (const name of ['calendar', 'markets']) {
      expect(box(name)).toBeChecked();
      expect(box(name)).toBeDisabled();
    }
    for (const name of ['browse', 'relay']) {
      expect(box(name)).not.toBeChecked();
      expect(box(name)).toBeEnabled();
    }
    // Only what the server offers is listed: a refused scope never is.
    expect(screen.queryByRole('checkbox', { name: 'email' })).toBeNull();
  });

  it('turns a scope on and saves only that field through the profile PUT', async () => {
    await mount();
    await fireEvent.click(await screen.findByRole('checkbox', { name: 'browse' }));
    expect(box('browse')).toBeChecked();
    await fireEvent.click(screen.getByRole('button', { name: 'Save changes' }));
    await waitFor(() =>
      expect(api.updateProfile).toHaveBeenCalledExactlyOnceWith({ weak_turn_scopes: ['browse'] }),
    );
  });

  it('turns a stored scope off, keeping a stored name the server no longer offers', async () => {
    current.profile = profile({ weak_turn_scopes: ['relay', 'retired'] });
    await mount();
    expect(await screen.findByRole('checkbox', { name: 'relay' })).toBeChecked();
    expect(box('retired')).toBeChecked();
    expect(screen.getByText('Not available to you now, so it has no effect.')).toBeInTheDocument();
    await fireEvent.click(box('relay'));
    await fireEvent.click(screen.getByRole('button', { name: 'Save changes' }));
    await waitFor(() =>
      expect(api.updateProfile).toHaveBeenCalledExactlyOnceWith({
        weak_turn_scopes: ['retired'],
      }),
    );
  });

  it('shows a managed list with no way to change it', async () => {
    current.profile = profile({ managed: ['weak_turn_scopes'], weak_turn_scopes: ['browse'] });
    await mount();
    expect(await screen.findByRole('checkbox', { name: 'browse' })).toBeChecked();
    expect(box('browse')).toBeDisabled();
    expect(box('relay')).toBeDisabled();
    expect(screen.getByText('Set by your administrator')).toBeInTheDocument();
  });
});
