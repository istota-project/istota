/**
 * The notification inbox: the bell's count, the panel's rows, and the actions.
 *
 * Independent of `notices.ts`, which cannot back this. That store is transient
 * by design — minot's `AppShell` calls `clearNotices()` on every
 * navigation, because a notice comments on the surface that raised it — and
 * nothing in it survives a reload. An inbox is the opposite: a set of items
 * that are still waiting on you whatever page you are on and however many times
 * you have reloaded.
 *
 * **The count is polled from the root layout, not from `AppShell`.** The bell
 * needs a number on every route and the shell is not on every route — the error
 * page renders none, and neither do the money loading branches. So the count
 * cannot ride on anything anchored to the shell.
 *
 * **The poll starts only once an authenticated user has resolved.** A
 * logged-out route polling an authenticated endpoint fails, backs off, and is
 * then indistinguishable from a real outage at the next login — so the layout
 * calls `startNotificationPoll()` when `getMe()` answers, and the loop stops
 * itself on the first `AuthError` rather than grinding on through an expired
 * session.
 */
import { get, writable, type Readable, type Writable } from 'svelte/store';
import {
  AuthError,
  getNotificationCounts,
  listNotifications,
  markNotificationsSeen,
  runNotificationAction,
  dismissNotification as apiDismissNotification,
  dismissNotifications as apiDismissNotifications,
  type NotificationAction,
  type NotificationCounts,
  type NotificationSeen,
  type ResolvedNotification,
} from '$lib/api';
import { notifyError, notifyWarning } from '@minot/ui/stores/notices';
import { onDocumentVisible } from '@minot/ui/ui/visibility';
import { latest } from '@minot/ui/ui/latest';
import { otherAnswer, refusalMessage } from './notificationRefusal';

export type NotificationFilter = 'all' | 'action';

/** The ordinary cadence. Thirty seconds is the contract; the room stream's
 *  `notifications` frame is an optimisation on top of it and can be switched
 *  off entirely by `room_stream_room_check_seconds = 0`, so nothing may be
 *  tuned down on its account. */
export const POLL_INTERVAL_MS = 30_000;

/** Where the poll goes after a run of failures. A backed-off tab still recovers
 *  immediately on focus, which is the case that actually matters: the user has
 *  come back to look. */
export const BACKOFF_INTERVAL_MS = 5 * 60_000;

export const POLL_FAILURES_BEFORE_BACKOFF = 5;

/** How many rows the panel asks for. The liveness pass on the server covers the
 *  whole open set whatever this is, so the badge stays honest past the cut. */
export const PANEL_LIMIT = 50;

const counts = writable<NotificationCounts>({ open: 0, actionable: 0 });

/** Read-only outside this module: the count comes from the server, and a
 *  component setting it by hand would be writing a number nothing produced. */
export const notificationCounts: Readable<NotificationCounts> = {
  subscribe: counts.subscribe,
};

export const notificationItems: Writable<ResolvedNotification[]> = writable([]);

/** The honest open total behind the rendered page, for the panel's footer. */
export const notificationTotalOpen: Writable<number> = writable(0);

export const notificationsLoading: Writable<boolean> = writable(false);

/** A failed panel open, reported **in band** rather than as a `notify()`.
 *
 * The design language's rule is that a page which failed to load says so where
 * it can stay put and be re-read, and that reaching for a transient notice
 * there is a sign the surface is missing a banner. The panel now has one. */
export const notificationsError: Writable<string> = writable('');

const panelRequest = writable(false);

/** Whether something outside the bell has asked for the panel to open: a push
 *  tap routed to the inbox (#949). A flag rather than an event, so a request
 *  made before the bell has mounted still opens it once it does. */
export const notificationPanelRequested: Readable<boolean> = {
  subscribe: panelRequest.subscribe,
};

export function requestNotificationPanel(): void {
  panelRequest.set(true);
}

/** Clear the request, saying whether there was one. The panel calls this as it
 *  opens, so one request opens it once. */
export function takeNotificationPanelRequest(): boolean {
  const requested = get(panelRequest);
  panelRequest.set(false);
  return requested;
}

let timer: ReturnType<typeof setTimeout> | null = null;
let polling = false;
let consecutiveFailures = 0;
let activeFilter: NotificationFilter = 'all';
let offVisible: (() => void) | null = null;

/** Only the newest list and count request may publish, and `start`/`stop`
 *  invalidates both.
 *
 * Two overlapping list loads are easy to produce — the two filter chips, or a
 * chip click racing the refresh an action fires — and without this the slower
 * one wins by landing last. The visible symptom is one filter's rows under the
 * other filter's chip, with `aria-pressed` on the chip that did not fetch them.
 *
 * A response already on the wire when the loop stops would otherwise resolve
 * afterwards and re-publish a badge over a page that has logged out — the
 * `AuthError` branch zeroes the counts, and a concurrent list success would
 * write a non-zero `open` straight back over them. Clearing the timer cannot
 * recall a request; invalidating can refuse its answer. */
const listLoads = latest();
const countLoads = latest();

/** How many loads are in flight. A boolean cleared in the first `finally`
 *  reports "loaded" while the second request is still running. */
let listInFlight = 0;

function pollDelay(): number {
  return consecutiveFailures >= POLL_FAILURES_BEFORE_BACKOFF
    ? BACKOFF_INTERVAL_MS
    : POLL_INTERVAL_MS;
}

function arm() {
  if (!polling) return;
  if (timer !== null) clearTimeout(timer);
  timer = setTimeout(tick, pollDelay());
}

async function tick() {
  await refreshCounts();
  arm();
}

/** Fetch the badge. Failures are swallowed on purpose.
 *
 * A background poll is not something the user did, so it raises no notice —
 * the same reasoning the pending-confirmations poll has always used. What it
 * does instead is count: five in a row and the cadence drops to five minutes,
 * until a success or a focus event resets it.
 */
export async function refreshCounts(): Promise<void> {
  const current = countLoads.next();
  try {
    const next = await getNotificationCounts();
    if (!current()) return;
    counts.set(next);
    consecutiveFailures = 0;
  } catch (e) {
    if (!current()) return;
    if (e instanceof AuthError) {
      // The session is gone. Nothing here sends the user to sign in: the
      // layout does that when `/me` is refused, on a page's own ask. Keeping
      // the loop running would spend the interval hammering a 401 and leave a
      // stale badge over a logged-out page.
      stopNotificationPoll();
      counts.set({ open: 0, actionable: 0 });
      return;
    }
    consecutiveFailures += 1;
  }
}

/** Invalidate after a successful read or preference write, once the poll is live. */
export function invalidateNotificationCounts(): void {
  if (polling) void refreshCounts();
}

/** Adopt a count the room stream pushed, rather than one this module fetched.
 *
 * The `/chat` route already holds an SSE connection open, and its
 * `notifications` frame carries the same `{open, actionable}` pair this
 * module's poll asks for — so a question parked while the user is reading a
 * room lights the bell in about a second instead of thirty. The poll stays the
 * contract: the frame rides the room-check tick, which
 * `room_stream_room_check_seconds = 0` disables outright, so nothing here may
 * be tuned down on its account.
 *
 * **Ignored unless the poll is running**, which is the same guard
 * `invalidateRequests` gives a request already on the wire. A stream frame is
 * not authenticated by this module, and an EventSource outliving a logout by a
 * tick would otherwise publish a badge over a page that has logged out. It does
 * not touch `consecutiveFailures` either: a frame arriving says nothing about
 * whether the endpoint the poll backed off from has recovered.
 */
export function applyNotificationCounts(next: NotificationCounts): void {
  if (!polling) return;
  counts.update((current) => ({
    ...current,
    open: Math.max(0, Math.trunc(next?.open ?? 0)) || 0,
    actionable: Math.max(0, Math.trunc(next?.actionable ?? 0)) || 0,
    ...(next.chat_unread !== undefined ? { chat_unread: next.chat_unread } : {}),
    ...(next.push_badge !== undefined ? { push_badge: next.push_badge } : {}),
  }));
}

/** Fetch the panel's rows. Also corrects the badge, because it can.
 *
 * `total_open` is the post-sweep count of the whole open set, so writing it
 * onto the badge is what makes the number exact immediately after a panel open
 * rather than up to thirty seconds later. `actionable` is not in this payload —
 * the page is truncated and the filter may have cut it — so the count is
 * re-read rather than derived from the rows.
 *
 * **Returns the rows it published, or `null` if it published nothing.** The
 * caller needs the listing rather than the store: on failure this deliberately
 * leaves the previous rows on screen, so a caller reading the store afterwards
 * would report rows it did not fetch — and `markPanelSeen` doing that would
 * stamp `seen_at` on a list the user is not currently being shown, behind an
 * error banner. A superseded response returns `null` for the same reason.
 *
 * **Only the newest request may publish.** Two overlapping loads are ordinary
 * (the two filter chips; a chip click racing the refresh an action fires), and
 * without the guard the slower one wins by landing last — putting one filter's
 * rows under the other filter's chip.
 */
export async function refreshItems(
  filter: NotificationFilter = activeFilter,
): Promise<ResolvedNotification[] | null> {
  activeFilter = filter;
  const current = listLoads.next();
  listInFlight += 1;
  notificationsLoading.set(true);
  try {
    const listing = await listNotifications(filter, PANEL_LIMIT);
    // Superseded, or the session ended under us: publish nothing at all rather
    // than half of it. Every write below moves a store another tab is reading.
    if (!current()) return null;
    const items = listing.notifications ?? [];
    notificationItems.set(items);
    notificationTotalOpen.set(listing.total_open ?? 0);
    counts.update((c) => ({ ...c, open: listing.total_open ?? 0 }));
    notificationsError.set('');
    consecutiveFailures = 0;
    void refreshCounts();
    return items;
  } catch (e) {
    if (!current()) return null;
    if (e instanceof AuthError) stopNotificationPoll();
    // Deliberately leaves whatever was on screen rather than blanking the list:
    // an empty panel reads as "nothing is waiting on you", which is the one
    // thing this feature must never say wrongly.
    notificationsError.set('Could not load your notifications.');
    return null;
  } finally {
    listInFlight = Math.max(0, listInFlight - 1);
    // A counter, not a flag: the first of two overlapping loads would otherwise
    // clear it here while the second is still running, so the panel would stop
    // saying "Loading…" over a list it is still fetching.
    if (listInFlight === 0) notificationsLoading.set(false);
  }
}

/** Take the row off the list immediately, and leave the counters alone.
 *
 * The row goes so the panel responds to the tap. The counters do **not**,
 * because the refresh that follows within one round trip is authoritative and
 * decrementing here first makes the badge bounce N → N-1 → N → N-1 whenever the
 * server still considers the row open — which is not hypothetical: approving a
 * draft leaves it `sending`, and that resolver deliberately returns a live view
 * carrying "this message is being sent" rather than `None`. The row coming back
 * with that note is correct and worth seeing; the badge flickering twice on its
 * way there is not.
 */
function dropItem(id: number) {
  notificationItems.update((items) => items.filter((item) => item.id !== id));
}

type ActionListener = (endpoint: string, answer: unknown) => void;
const actionListeners = new Set<ActionListener>();

/** Hear of each action taken here that the server accepted, by its endpoint and
 * the server's answer: a page may be showing the same question. Returns the
 * unsubscribe. */
export function onActionTaken(listener: ActionListener): () => void {
  actionListeners.add(listener);
  return () => actionListeners.delete(listener);
}

/** Take an action a resolver offered on a row.
 *
 * The endpoint is the producer's own route — `/chat/tasks/12/confirm` — and is
 * checked against the path allowlist in `api.ts` before it is fetched.
 *
 * The row is dropped on success so the panel answers the tap, and the refresh
 * that follows is authoritative. That is deliberately **not** a promise the row
 * will stay gone: approving a draft moves it to `sending`, where its resolver
 * returns a live view reading "this message is being sent" rather than `None`,
 * so the row comes back saying what actually happened. Suppressing it would be
 * hiding a true state, not preventing a flicker.
 */
export async function runAction(id: number, action: NotificationAction): Promise<boolean> {
  if (action.method !== 'POST' || !action.endpoint) return false;
  let answer: unknown;
  try {
    if (action.body) {
      answer = await runNotificationAction(action.endpoint, action.body);
    } else {
      answer = await runNotificationAction(action.endpoint);
    }
  } catch (e) {
    const refused = refusalMessage(e);
    if (refused) notifyWarning(refused, { key: 'notifications:action' });
    else
      notifyError('That action could not be completed. Try again.', {
        key: 'notifications:action',
      });
    // No optimistic removal on a failure: the item may still be waiting, and
    // the refresh is what knows.
    void refreshItems();
    return false;
  }
  for (const listener of actionListeners) listener(action.endpoint, answer);
  const others = otherAnswer(action.endpoint, answer);
  if (others) notifyWarning(others, { key: 'notifications:action' });
  dropItem(id);
  invalidateNotificationCounts();
  void refreshItems();
  return true;
}

/** Clear a row by hand. "Not now", not "never again" — a later raise reopens it. */
export async function dismissNotification(id: number): Promise<boolean> {
  try {
    await apiDismissNotification(id);
  } catch {
    notifyError('Could not dismiss that notification.', { key: 'notifications:action' });
    return false;
  }
  dropItem(id);
  invalidateNotificationCounts();
  void refreshItems();
  return true;
}

/** Clear several rows at once. Throws with a message for the dialog that asked,
 * which stays open and shows it. */
export async function dismissNotifications(items: ResolvedNotification[]): Promise<void> {
  try {
    await apiDismissNotifications(seenPairs(items));
  } catch {
    throw new Error('Could not dismiss them. Try again.');
  }
  const gone = new Set(items.map((item) => item.id));
  notificationItems.update((rows) => rows.filter((row) => !gone.has(row.id)));
  invalidateNotificationCounts();
  void refreshItems();
}

/** Report what the panel rendered, as `(id, updated_at)` pairs.
 *
 * The version is not decoration. The server resolves a fire-and-forget row only
 * where the stored `updated_at` still matches the one sent, so an occurrence
 * raised between the fetch and this call is not closed by a user who never saw
 * it — and a retried POST arriving after the row reopened cannot close it
 * either.
 *
 * Silent on failure and it does **not** re-fetch the rows: an auto-resolving
 * item stays visible in the list the reader is looking at, and goes on the next
 * open. Closing a row out from under a mid-glance reader is worse than showing
 * it once more.
 */
export async function markPanelSeen(seen: NotificationSeen[]): Promise<void> {
  if (!seen.length) return;
  try {
    await markNotificationsSeen(seen);
  } catch {
    // Nothing the user did, and nothing they can fix. The next open re-sends.
    return;
  }
  void refreshCounts();
}

function invalidateRequests(): void {
  listLoads.invalidate();
  countLoads.invalidate();
}

/** Begin the count poll. Idempotent; call it once the user has resolved. */
export function startNotificationPoll(): void {
  if (polling) return;
  polling = true;
  invalidateRequests();
  consecutiveFailures = 0;
  // A background tab's timer is throttled and a suspended PWA's is stopped
  // outright, so returning to the app is both the moment a fresh count is
  // worth something and the moment a backed-off poll should be forgiven.
  offVisible = onDocumentVisible(() => {
    consecutiveFailures = 0;
    void refreshCounts();
    arm();
  });
  void refreshCounts();
  arm();
}

export function stopNotificationPoll(): void {
  polling = false;
  // Clearing the timer cannot recall a request already on the wire.
  // Invalidating is what stops its answer being published over a logged-out page.
  invalidateRequests();
  if (timer !== null) {
    clearTimeout(timer);
    timer = null;
  }
  offVisible?.();
  offVisible = null;
}

/** Whether the loop is running. For the layout's teardown and for tests. */
export function isNotificationPollRunning(): boolean {
  return polling;
}

/** The filter the panel last asked for, so a post-action refresh keeps the tab. */
export function currentNotificationFilter(): NotificationFilter {
  return activeFilter;
}

/** Drop every trace of the signed-in user.
 *
 * **Nothing calls this on logout today, and that is not an oversight to fix by
 * wiring it up blindly.** `LogoutButton` navigates the browser to
 * `/istota/logout` rather than routing within the SPA, so the whole page — and
 * this module's state with it — is torn down by the platform. The function
 * exists for the case that is not true: a test running several sessions in one
 * process, and a future in-SPA sign-out. Said here because a docstring claiming
 * a logout hook that does not exist reads as teardown already handled. */
export function resetNotifications(): void {
  stopNotificationPoll();
  counts.set({ open: 0, actionable: 0 });
  notificationItems.set([]);
  notificationTotalOpen.set(0);
  notificationsLoading.set(false);
  notificationsError.set('');
  consecutiveFailures = 0;
  activeFilter = 'all';
  panelRequest.set(false);
}

/** The pairs to report for a rendered list. Exported so the panel and its test
 *  agree on the shape without either restating it. */
export function seenPairs(items: ResolvedNotification[]): NotificationSeen[] {
  return items.map((item) => ({ id: item.id, updated_at: item.updated_at }));
}

/** Tab labels come from the list response, never from the badge.
 *
 * `total_open` is the post-sweep total and the rows are what actually rendered,
 * so "Needs action (3)" can never sit above a visibly shorter list. The badge is
 * allowed to be briefly stale precisely because nothing is next to it to
 * contradict it; a label is. A quiet row is listed and not counted, as in both.
 */
export function actionableCount(items: ResolvedNotification[]): number {
  return items.filter((item) => item.actionable && !item.quiet).length;
}
