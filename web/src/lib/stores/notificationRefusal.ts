/**
 * What became of an item the reader tried to answer from the bell and could
 * not. An account's notices can have several readers, so the usual reason is
 * that another of them was first, and "try again" would be wrong.
 */
import type { ApprovalOutcome, ChatTaskAnswer } from '$lib/api';
import { formatDateTime } from '@minot/ui/dateFormat';

const OUTCOMES: Record<ApprovalOutcome, string> = {
  approved: 'Already approved',
  declined: 'Already declined',
  expired: 'This question expired before it was answered',
  superseded: 'This question was replaced by a newer message',
  closed: 'This question is closed',
};

const DRAFT_STATES: Record<string, string> = {
  sent: 'This reply was already sent.',
  sending: 'This reply is already being sent.',
  discarded: 'This reply was already discarded.',
  dismissed: 'This reply was already dismissed.',
};

const GONE = 'This can no longer be answered here.';

type Refusal = Partial<ChatTaskAnswer> & {
  detail?: unknown;
  error?: unknown;
  state?: unknown;
  sent?: unknown;
};

function answered(answer: Partial<ChatTaskAnswer>): string | null {
  const said = answer.outcome && OUTCOMES[answer.outcome];
  if (!said) return null;
  const decided = answer.outcome === 'approved' || answer.outcome === 'declined';
  const at = decided && answer.answered_at ? formatDateTime(answer.answered_at) : '';
  return at ? `${said}, ${at}.` : `${said}.`;
}

/** The message for a refused answer, or null when there is no more to say than
 *  that it failed. */
export function refusalMessage(error: unknown): string | null {
  const { status, body } = (error ?? {}) as { status?: number; body?: unknown };
  const refusal = (body && typeof body === 'object' ? body : {}) as Refusal;
  // A send that failed says why, and whether the mail went out all the same.
  if (typeof refusal.sent === 'boolean' && typeof refusal.error === 'string') return refusal.error;
  if (status === 404) return GONE;
  if (status !== 403 && status !== 409) return null;
  const said = answered(refusal);
  if (said) return said;
  if (typeof refusal.state === 'string') {
    return DRAFT_STATES[refusal.state] ?? (refusal.state === 'gone' ? GONE : null);
  }
  if (refusal.detail === 'not your task') return GONE;
  return typeof refusal.detail === 'string' && refusal.detail ? refusal.detail : null;
}

/** What to say after an accepted answer that is not the one given: somebody
 *  else's was first. Null when it is the reader's own, or says nothing. */
export function otherAnswer(endpoint: string, answer: unknown): string | null {
  const pressed = /^\/chat\/tasks\/\d+\/(confirm|cancel)(?:\/|$)/.exec(endpoint)?.[1];
  const given = (answer ?? {}) as Partial<ChatTaskAnswer>;
  if (!pressed || !given.outcome) return null;
  if (given.outcome === (pressed === 'confirm' ? 'approved' : 'declined')) return null;
  return answered(given);
}
