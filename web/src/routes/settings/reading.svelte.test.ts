/**
 * Preferences → Reading. A pick is saved at once, outside the page's draft and
 * its Save, and the sample is the component a post is drawn with.
 */
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, render, screen, waitFor } from '@testing-library/svelte';
import { get } from 'svelte/store';
import { headerSave } from '@minot/ui/stores/headerSave';
import { clearNotices, currentNotice } from '@minot/ui/stores/notices';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import { pickOption, selectName } from '$lib/test/select';
import type { ReadingPreferences, User } from '$lib/api';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api, {
  getModules: vi.fn(async () => ({ modules: [] })),
  getProfile: vi.fn(async () => ({
    profile: { user_id: 'alice', display_name: 'Alice', timezone: 'UTC', routing: {} },
  })),
});

import Page from './preferences/+page.svelte';
import SettingsLayout from './+layout.svelte';
import Harness from '$lib/currentUserHarness.test.svelte';
import { readingPreferencesRead } from '$lib/reading/preferences.svelte';

const stored: ReadingPreferences = {
  font: 'serif',
  size_percent: 120,
  spacing: 'normal',
  width: 'normal',
};
const person = { username: 'alice', display_name: 'Alice', features: {} } as User;
const onExpireSession = vi.fn();
const select = (label: string) => screen.getByRole('button', { name: selectName(label) });
const size = () => document.documentElement.style.getPropertyValue('--reading-size');

beforeEach(async () => {
  vi.clearAllMocks();
  clearNotices();
  readingPreferencesRead()({ username: 'nobody' });
  readingPreferencesRead()({ username: 'alice', reading: stored });
  render(Harness, { component: Page, layout: SettingsLayout, user: person, onExpireSession });
  await screen.findByRole('heading', { name: 'Reading' });
});
afterEach(() => {
  cleanup();
  clearNotices();
});

it('shows what is stored and saves a pick at once, without the page draft', async () => {
  expect(select('Font')).toHaveTextContent('Serif');
  expect(select('Size')).toHaveTextContent('120%');
  expect(select('Column width')).toHaveAccessibleDescription('Posts only.');
  const sample = screen.getByRole('group', { name: 'Sample' }).querySelector('.reading-body');
  expect(sample).not.toBeNull();
  expect(sample).not.toHaveClass('compact');

  api.updateReadingPreferences.mockImplementation(async (changes: object) => ({
    ...stored,
    ...changes,
  }));
  await pickOption(select('Size'), '150%');
  expect(api.updateReadingPreferences.mock.calls).toEqual([[{ size_percent: 150 }]]);
  expect(size()).toBe('1.5');
  await waitFor(() => expect(select('Size')).toHaveTextContent('150%'));
  expect(get(headerSave)?.dirty).toBe(false);
});

it('puts the old value back in the field when a pick was not saved', async () => {
  api.updateReadingPreferences.mockRejectedValue(new Error('The server is away.'));
  await pickOption(select('Size'), '90%');
  await waitFor(() => expect(get(currentNotice)?.message).toBe('The server is away.'));
  expect(select('Size')).toHaveTextContent('120%');
  expect(size()).toBe('1.2');
  expect(onExpireSession).not.toHaveBeenCalled();
});

it('ends the session on a 401', async () => {
  api.updateReadingPreferences.mockRejectedValue(new api.AuthError());
  await pickOption(select('Font'), 'Monospace');
  await waitFor(() => expect(onExpireSession).toHaveBeenCalledOnce());
  expect(get(currentNotice)).toBeNull();
});
