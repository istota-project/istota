import { getMailAccountTest, requestMailAccountTest, type MailAccountTestResult } from '$lib/api';
import { waitForAnswer } from '$lib/waitForAnswer';

// The daemon takes a request on its next tick and a sign-in can take its own
// timeout, so two minutes is generous; past it the daemon is not answering.
export const POLL_MS = 2000;
export const WAIT_MS = 120_000;

/** `null` when the daemon did not answer within `WAIT_MS`, or the caller went away. */
export type MailAccountTestOutcome = MailAccountTestResult | null;

/**
 * Ask the daemon to test one account and wait up to `WAIT_MS` for its answer.
 * A request the server refuses or no longer knows is an error, since nothing
 * will ever answer it.
 */
export async function waitForMailAccountTest(
  accountId: number,
  signal?: AbortSignal,
): Promise<MailAccountTestOutcome> {
  const { request_id } = await requestMailAccountTest(accountId);
  const answer = await waitForAnswer(
    (limits) => getMailAccountTest(request_id, limits),
    (state) => (state.status === 'pending' ? undefined : state),
    { pollMs: POLL_MS, deadlineMs: WAIT_MS, signal },
  );
  if (answer?.status === 'unknown') throw new Error('The test request was lost. Try again.');
  return answer?.result ?? null;
}
