/**
 * The reading preferences on the document root: what each choice sets, and what
 * is shown and sent when saves cross, fail, or meet another user.
 */
import { beforeEach, expect, it, vi } from 'vitest';
import { get } from 'svelte/store';
import { clearNotices, currentNotice } from '@minot/ui/stores/notices';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import type { ReadingPreferences } from '$lib/api';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);

const { changeReadingPreferences, reading, readingPreferencesRead, READING_DEFAULTS } =
  await import('./preferences.svelte');

const NAMES = ['--reading-font', '--reading-size', '--reading-leading', '--reading-width'];
const properties = () => NAMES.map((name) => document.documentElement.style.getPropertyValue(name));
const signIn = (username: string, values?: Partial<ReadingPreferences>) =>
  readingPreferencesRead()({
    username,
    reading: values && { ...READING_DEFAULTS, ...values },
  });

/** Each save waits until the test answers it, with what the server would say. */
type Save = { changes: object; ok: () => void; fail: (e: Error) => void };
let saves: Save[] = [];
let server: ReadingPreferences;

beforeEach(() => {
  clearNotices();
  saves = [];
  server = READING_DEFAULTS;
  api.updateReadingPreferences.mockImplementation(
    (changes: object) =>
      new Promise((resolve, reject) => {
        saves.push({
          changes,
          ok: () => resolve((server = { ...server, ...changes })),
          fail: reject,
        });
      }),
  );
  signIn('nobody');
  signIn('alice');
});

it('sets nothing for the defaults and takes back what was set', () => {
  expect(properties()).toEqual(['', '', '', '']);
  signIn('alice', { font: 'serif', size_percent: 120, spacing: 'loose', width: 'wide' });
  expect(properties()).toEqual(['var(--font-serif)', '1.2', '1.8', '52rem']);
  signIn('alice', { font: 'monospace', size_percent: 90, spacing: 'tight', width: 'full' });
  expect(properties()).toEqual(['var(--font-mono)', '0.9', 'var(--leading-snug)', 'none']);
  signIn('alice', { width: 'narrow' });
  expect(properties()).toEqual(['', '', '', '34rem']);
  signIn('alice', READING_DEFAULTS);
  expect(document.documentElement.getAttribute('style') ?? '').toBe('');
});

it('shows a change at once and sends quick ones one after the other, the last pick winning', async () => {
  const first = changeReadingPreferences({ size_percent: 110 });
  void changeReadingPreferences({ size_percent: 120 });
  void changeReadingPreferences({ font: 'serif' });
  void changeReadingPreferences({ size_percent: 135 });
  expect(reading.current).toMatchObject({ size_percent: 135, font: 'serif' });
  expect(saves.map((save) => save.changes)).toEqual([{ size_percent: 110 }]);

  saves[0].ok();
  await vi.waitFor(() => expect(saves).toHaveLength(2));
  expect(saves[1].changes).toEqual({ size_percent: 135, font: 'serif' });
  expect(properties().slice(0, 2)).toEqual(['var(--font-serif)', '1.35']);

  saves[1].ok();
  await first;
  expect(saves).toHaveLength(2);
  expect(reading.current).toEqual(server);
});

it('takes back a change that was not saved, and keeps one made since', async () => {
  signIn('alice', { font: 'serif' });
  server = { ...READING_DEFAULTS, font: 'serif' };
  const first = changeReadingPreferences({ font: 'monospace' });
  void changeReadingPreferences({ width: 'wide' });
  saves[0].fail(new Error('The server is away.'));
  await vi.waitFor(() => expect(saves).toHaveLength(2));
  expect(get(currentNotice)?.message).toBe('The server is away.');
  expect(reading.current).toMatchObject({ font: 'serif', width: 'wide' });
  saves[1].ok();
  await first;
  expect(reading.current).toMatchObject({ font: 'serif', width: 'wide' });
});

it('throws the end of the session, for the page to act on, and takes the change back', async () => {
  const change = changeReadingPreferences({ font: 'serif' });
  saves[0].fail(new api.AuthError());
  await expect(change).rejects.toBeInstanceOf(api.AuthError);
  expect(get(currentNotice)).toBeNull();
  expect(reading.current).toEqual(READING_DEFAULTS);
});

it("keeps nothing of another user's, neither the values nor what was still to be sent", async () => {
  signIn('alice', { font: 'serif' });
  const change = changeReadingPreferences({ size_percent: 150 });
  void changeReadingPreferences({ width: 'full' });
  signIn('bob');
  expect(properties()).toEqual(['', '', '', '']);
  saves[0].ok();
  await change;
  expect(saves).toHaveLength(1);
  expect(properties()).toEqual(['', '', '', '']);
});

it('lets no older answer of /me undo a save', async () => {
  const before = readingPreferencesRead();
  const change = changeReadingPreferences({ font: 'serif' });
  const during = readingPreferencesRead();
  // One that arrives while the save is out stays under the change.
  during({ username: 'alice', reading: READING_DEFAULTS });
  expect(reading.current.font).toBe('serif');
  saves[0].ok();
  await change;
  before({ username: 'alice', reading: READING_DEFAULTS });
  expect(reading.current.font).toBe('serif');
  readingPreferencesRead()({ username: 'alice', reading: READING_DEFAULTS });
  expect(reading.current.font).toBe('system');
});
