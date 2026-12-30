/**
 * The language of istota's own messages, under Timezone on /settings.
 *
 * The options come from the server, English first, each named in its own
 * language; none means the feature is off and the field is hidden. The save
 * goes through the profile PUT and sends only this field.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import { render, cleanup, fireEvent, screen, waitFor } from '@testing-library/svelte';
import { get } from 'svelte/store';
import type { LanguageOption, User, UserProfile } from '$lib/api';
import { headerSave } from '@minot/ui/stores/headerSave';

const OFFERED: LanguageOption[] = [
  { code: 'en', name: 'English' },
  { code: 'de', name: 'Deutsch' },
  { code: 'pl', name: 'polski' },
];

function profile(language = '', options: LanguageOption[] = OFFERED, managed: string[] = []) {
  const value: UserProfile = {
    managed,
    user_id: 'alice',
    display_name: 'Alice',
    timezone: 'UTC',
    language,
    language_options: options,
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
    relay_delivery_options: [],
    delivery_surfaces: ['talk', 'email', 'ntfy', 'web'],
    web_rooms: [],
  };
  return value;
}

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
const currentProfile = vi.hoisted(() => ({ value: null as UserProfile | null }));
await fillApiDouble(api, {
  getSettingsServices: vi.fn(async () => ({ services: [] })),
  getModules: vi.fn(async () => ({ modules: [] })),
  getProfile: vi.fn(async () => ({ profile: currentProfile.value })),
  updateProfile: vi.fn(async () => ({})),
  avatarUrl: vi.fn(() => '/api/avatars/user/alice'),
});

vi.mock('$lib/platform/native', () => ({
  isNativeShell: vi.fn(() => false),
  shellVersion: vi.fn(() => null),
  shellAtLeast: vi.fn(() => false),
  shellRunsServiceWorker: vi.fn(() => false),
  deviceModel: vi.fn(() => 'iPhone'),
  onKeyboardGeometry: vi.fn(() => () => {}),
}));

import Page from './+page.svelte';
import SettingsLayout from './+layout.svelte';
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

const LABEL = 'Language';

async function mount() {
  render(Harness, { component: Page, layout: SettingsLayout, user: person });
  await screen.findByDisplayValue('Alice');
}

function trigger() {
  return screen.getByRole('button', { name: selectName(LABEL) });
}

async function open() {
  const button = trigger();
  await fireEvent.pointerDown(button, { pointerType: 'mouse', button: 0 });
  await fireEvent.pointerUp(button, { pointerType: 'mouse', button: 0 });
  await fireEvent.click(button);
}

async function pick(optionLabel: string) {
  await open();
  const option = await screen.findByRole('option', { name: optionLabel });
  await fireEvent.pointerUp(option, { pointerType: 'mouse', button: 0 });
  await fireEvent.click(option);
}

beforeEach(() => {
  currentProfile.value = profile();
  api.updateProfile.mockClear();
});

afterEach(() => cleanup());

describe('the language setting', () => {
  it('reads English when nothing is chosen, and offers the server list', async () => {
    await mount();
    expect(trigger()).toHaveTextContent('English');
    await open();
    for (const name of ['English', 'Deutsch', 'polski']) {
      expect(await screen.findByRole('option', { name })).toBeTruthy();
    }
  });

  it('saves a full name beside the other fields', async () => {
    await mount();
    await fireEvent.input(screen.getByRole('textbox', { name: /Full name/ }), {
      target: { value: 'Alice Example' },
    });
    await waitFor(() => expect(get(headerSave)?.dirty).toBe(true));
    await get(headerSave)!.save();
    await waitFor(() =>
      expect(api.updateProfile).toHaveBeenCalledWith({ full_name: 'Alice Example' }),
    );
  });

  it('shows the stored language', async () => {
    currentProfile.value = profile('pl');
    await mount();
    expect(trigger()).toHaveTextContent('polski');
  });

  it('keeps a stored language the server no longer offers visible and says so', async () => {
    currentProfile.value = profile('ja');
    await mount();
    expect(trigger()).toHaveTextContent('ja (no longer offered, English is used)');
  });

  it('is hidden when the server offers nothing', async () => {
    currentProfile.value = profile('pl', []);
    await mount();
    expect(screen.queryByRole('button', { name: selectName(LABEL) })).not.toBeInTheDocument();
  });

  it('is disabled when the deployment manages it', async () => {
    currentProfile.value = profile('de', OFFERED, ['language']);
    await mount();
    expect(trigger()).toBeDisabled();
  });

  it('saves only the changed field through the profile PUT', async () => {
    await mount();
    await pick('polski');
    await waitFor(() => expect(get(headerSave)?.dirty).toBe(true));
    await get(headerSave)!.save();
    await waitFor(() => expect(api.updateProfile).toHaveBeenCalledOnce());
    expect(api.updateProfile).toHaveBeenCalledWith({ language: 'pl' });
  });
});
