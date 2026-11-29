import { writable, type Writable } from 'svelte/store';
import { loadSetting, saveSetting } from '@minot/ui/ui/persisted';

/**
 * A writable seeded from a browser-local setting and saved on every change,
 * for remembered UI choices such as a filter toggle. `normalize` folds a
 * stored value of the wrong shape (corrupt, or from an older build) onto a
 * valid one; without it the stored value is taken as it is.
 */
export function persistedWritable<T>(
  key: string,
  fallback: T,
  normalize?: (value: unknown) => T,
): Writable<T> {
  const loaded = loadSetting<unknown>(key, fallback);
  const store = writable<T>(normalize ? normalize(loaded) : (loaded as T));
  store.subscribe((value) => saveSetting(key, value));
  return store;
}
