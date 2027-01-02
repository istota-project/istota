import { AuthError, updateReadingPreferences, type ReadingPreferences, type User } from '$lib/api';
import { notifyError } from '@minot/ui/stores/notices';

/**
 * How the signed-in user reads text, stored with the account (Settings >
 * Preferences, Reading) and set as custom properties on the document root.
 * `reading.css`, the reader's column and the briefings read them; a default is
 * no property at all, so each place keeps the look it had.
 *
 * The values arrive with `/me`, before any page is drawn. `webui/reading_routes.py`
 * holds the same lists.
 */
export const READING_DEFAULTS: ReadingPreferences = {
  font: 'system',
  size_percent: 100,
  spacing: 'normal',
  width: 'normal',
};

type Changes = Partial<ReadingPreferences>;

// A value with no entry, a default or one a newer server sent, sets nothing.
const FONTS: Partial<Record<string, string>> = {
  serif: 'var(--font-serif)',
  monospace: 'var(--font-mono)',
};
const LEADING: Partial<Record<string, string>> = { tight: 'var(--leading-snug)', loose: '1.8' };
const WIDTHS: Partial<Record<string, string>> = { narrow: '34rem', wide: '52rem', full: 'none' };

/** What the server last said, under what is on its way to it, under what waits. */
let stored: ReadingPreferences = READING_DEFAULTS;
let sending: Changes | null = null;
let waiting: Changes = {};
let owner: string | null = null;
/** Counts finished saves, so a `/me` asked for before one cannot undo it. */
let saves = 0;

let shown = $state.raw<ReadingPreferences>(READING_DEFAULTS);

export const reading = {
  get current(): ReadingPreferences {
    return shown;
  },
};

function setProperty(name: string, value: string | undefined) {
  const { style } = document.documentElement;
  if (value === undefined) style.removeProperty(name);
  else style.setProperty(name, value);
}

function show() {
  shown = { ...stored, ...sending, ...waiting };
  const size = shown.size_percent;
  setProperty('--reading-font', FONTS[shown.font]);
  setProperty('--reading-size', size === 100 ? undefined : String(size / 100));
  setProperty('--reading-leading', LEADING[shown.spacing]);
  setProperty('--reading-width', WIDTHS[shown.width]);
}

/**
 * Call before asking for `/me`, and the returned function with the answer, or
 * with the cached record that stands in for it. Another user's values are never
 * kept, nor is a change of theirs still sent.
 */
export function readingPreferencesRead(): (user: Pick<User, 'username' | 'reading'>) => void {
  const savesBefore = saves;
  return (user) => {
    if (user.username !== owner) {
      owner = user.username;
      sending = null;
      waiting = {};
    } else if (saves !== savesBefore) {
      return;
    }
    stored = { ...READING_DEFAULTS, ...user.reading };
    show();
  };
}

/**
 * Show a change at once and save it. One request is out at a time and what is
 * picked meanwhile goes in the next one, so the last pick wins. A change that
 * could not be saved is taken back with a notice; only the end of the session
 * is thrown.
 */
export async function changeReadingPreferences(changes: Changes): Promise<void> {
  waiting = { ...waiting, ...changes };
  show();
  if (sending) return;

  const user = owner;
  while (Object.keys(waiting).length > 0) {
    const batch = waiting;
    sending = batch;
    waiting = {};
    try {
      const answer = await updateReadingPreferences(batch);
      if (owner !== user || sending !== batch) return;
      stored = answer;
    } catch (e) {
      if (owner !== user || sending !== batch) return;
      if (e instanceof AuthError) {
        waiting = {};
        throw e;
      }
      notifyError(e instanceof Error ? e.message : 'Could not save.');
    } finally {
      if (sending === batch) {
        sending = null;
        saves += 1;
        show();
      }
    }
  }
}
