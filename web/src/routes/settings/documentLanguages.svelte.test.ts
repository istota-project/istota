/**
 * The languages text in pictures is read in, under Language on /settings.
 *
 * The options are what the server has recognition data for. The order picked is
 * the order kept, the count is limited, and a stored language the server cannot
 * read, or cannot name because its Tesseract did not answer, can be removed.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import { render, cleanup, fireEvent, screen, waitFor } from '@testing-library/svelte';
import { get } from 'svelte/store';
import type { LanguageOption, User, UserProfile } from '$lib/api';
import { headerSave } from '@minot/ui/stores/headerSave';

const OFFERED: LanguageOption[] = [
  { code: 'grc', name: 'Ancient Greek' },
  { code: 'cs', name: 'Czech' },
  { code: 'en', name: 'English' },
  { code: 'de', name: 'German' },
  { code: 'pl', name: 'Polish' },
];

function profile(change: Partial<UserProfile> = {}): UserProfile {
  return {
    user_id: 'alice',
    display_name: 'Alice',
    timezone: 'UTC',
    language: '',
    language_options: [],
    document_languages: [],
    document_language_options: OFFERED,
    document_languages_max: 3,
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
    ...change,
  };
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

async function mount(change: Partial<UserProfile> = {}) {
  currentProfile.value = profile(change);
  render(Harness, { component: Page, layout: SettingsLayout, user: person });
  await screen.findByDisplayValue('Alice');
}

const field = () => screen.getByRole('combobox', { name: 'Document languages' });
const chips = () =>
  screen
    .queryAllByRole('button', { name: /^Remove / })
    .map((b) => b.getAttribute('aria-label')?.replace(/^Remove /, ''));

async function open() {
  await fireEvent.focus(field());
  await fireEvent.input(field(), { target: { value: '' } });
  await fireEvent.keyDown(field(), { key: 'ArrowDown' });
  await screen.findAllByRole('option');
}

async function save() {
  await waitFor(() => expect(get(headerSave)?.dirty).toBe(true));
  await get(headerSave)!.save();
  await waitFor(() => expect(api.updateProfile).toHaveBeenCalledOnce());
  return api.updateProfile.mock.calls[0][0];
}

beforeEach(() => api.updateProfile.mockClear());
afterEach(() => cleanup());

describe('the document languages setting', () => {
  it('offers what the server reads, by English name', async () => {
    await mount();
    await open();
    for (const name of ['Ancient Greek', 'Czech', 'English', 'Polish'])
      expect(screen.getByRole('option', { name })).toBeTruthy();
  });

  it('shows the stored ones in their order and saves only this field', async () => {
    await mount({ document_languages: ['pl', 'cs', 'de'] });
    expect(chips()).toEqual(['Polish', 'Czech', 'German']);
    await fireEvent.click(screen.getByRole('button', { name: 'Remove Czech' }));
    expect(await save()).toEqual({ document_languages: ['pl', 'de'] });
  });

  it('takes no more than the server allows, and the picks stay removable', async () => {
    await mount({ document_languages: ['pl', 'cs'], document_languages_max: 2 });
    await open();
    const state = (name: string) =>
      screen.getByRole('option', { name }).hasAttribute('data-disabled');
    expect(state('German')).toBe(true);
    expect(state('Polish')).toBe(false);
    expect(chips()).toHaveLength(2);
  });

  it('keeps a language the server has no data for visible and removable', async () => {
    await mount({ document_languages: ['uk'] });
    expect(chips()).toEqual(['uk (not installed)']);
    await fireEvent.click(screen.getByRole('button', { name: 'Remove uk (not installed)' }));
    expect(await save()).toEqual({ document_languages: [] });
  });

  it('lets the stored ones be cleared when the server cannot say what it reads', async () => {
    await mount({ document_languages: ['uk'], document_language_options: [] });
    expect(chips()).toEqual(['uk']);
  });

  it('is hidden with nothing to offer and nothing stored, also from an older server', async () => {
    await mount({ document_language_options: undefined, document_languages: undefined });
    expect(screen.queryByRole('combobox', { name: 'Document languages' })).toBeNull();
    expect(get(headerSave)?.dirty ?? false).toBe(false);
  });

  it('is disabled when the deployment manages it', async () => {
    await mount({ managed: ['document_languages'], document_languages: ['pl'] });
    expect(screen.getByLabelText('Document languages')).toBeDisabled();
  });
});
