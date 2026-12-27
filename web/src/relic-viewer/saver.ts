// Collects what a page saves and sends it on, one request at a time and in the
// order it was written. Where it is sent is the caller's: the server or this
// browser.

import type { StorageChange } from './messages';

/** The body `PUT /istota/relics/<id>/data` takes. `clear` applies first. */
export interface Change {
  clear?: true;
  remove?: string[];
  set?: Record<string, string>;
}

/** `apart`: the page is still open to this reader, and its owner's entries no longer are. */
export type SaveResult = 'saved' | 'failed' | 'signed_out' | 'no_access' | 'apart' | 'full';

export interface Saver {
  add(change: StorageChange): void;
  /** Send everything now. Resolves once it was tried, saved or not. */
  flush(): Promise<void>;
  /** Whether anything is waiting to be sent, or for its answer. */
  unsaved(): boolean;
}

const WAIT_MS = 500;
const FIRST_RETRY_MS = 2000;
const LAST_RETRY_MS = 60_000;

interface Batch {
  clear: boolean;
  /** The last change to each key: its value, or null for a removal. */
  keys: Map<string, string | null>;
}

const nothing = (): Batch => ({ clear: false, keys: new Map() });

function changeOf(batch: Batch): Change {
  const remove: string[] = [];
  const set: [string, string][] = [];
  for (const [key, value] of batch.keys) {
    if (value === null) remove.push(key);
    else set.push([key, value]);
  }
  return {
    ...(batch.clear && { clear: true as const }),
    ...(remove.length > 0 && { remove }),
    ...(set.length > 0 && { set: Object.fromEntries(set) }),
  };
}

/** `earlier` with `later` applied on top. */
function together(earlier: Batch, later: Batch): Batch {
  if (later.clear) return later;
  return { clear: earlier.clear, keys: new Map([...earlier.keys, ...later.keys]) };
}

export function createSaver(
  send: (change: Change) => Promise<SaveResult>,
  onResult: (result: SaveResult) => void = () => {},
): Saver {
  let pending = nothing();
  let sending: Promise<void> | null = null;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let retryMs = FIRST_RETRY_MS;

  const isEmpty = () => !pending.clear && pending.keys.size === 0;

  function schedule(ms: number) {
    timer ??= setTimeout(() => void start(), ms);
  }

  async function attempt() {
    const batch = pending;
    pending = nothing();
    let result: SaveResult;
    try {
      result = await send(changeOf(batch));
    } catch {
      result = 'failed';
    }
    sending = null;
    if (result === 'saved') {
      retryMs = FIRST_RETRY_MS;
      if (!isEmpty()) schedule(WAIT_MS);
    } else {
      pending = together(batch, pending);
      schedule(retryMs);
      retryMs = Math.min(retryMs * 2, LAST_RETRY_MS);
    }
    onResult(result);
  }

  function start(): Promise<void> {
    clearTimeout(timer);
    timer = undefined;
    sending ??= attempt();
    return sending;
  }

  return {
    add(change) {
      if (change.type === 'clear') pending = { clear: true, keys: new Map() };
      else pending.keys.set(change.key, change.type === 'set' ? change.value : null);
      if (!sending) schedule(WAIT_MS);
    },
    async flush() {
      if (sending) await sending;
      if (sending || !isEmpty()) await start();
    },
    unsaved: () => sending !== null || !isEmpty(),
  };
}
