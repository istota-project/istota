import {
  getMailProbe,
  requestMailProbe,
  type MailProbeResult,
  type MailProbeStage,
} from '$lib/api';
import { waitForAnswer } from '$lib/waitForAnswer';

// The test waits up to two minutes for its messages, and signing in, sending
// and deleting come on top.
export const POLL_MS = 2000;
export const WAIT_MS = 360_000;

export const STAGE_TEXT: Record<MailProbeStage, string> = {
  queued: 'Waiting for the scheduler…',
  signing_in: 'Signing in…',
  sending: 'Sending the test messages…',
  waiting: 'Waiting for them to arrive, for up to two minutes…',
  cleaning_up: 'Deleting them…',
};

type Variant = 'success' | 'warn' | 'neutral';

export interface ProbeRow {
  label: string;
  badge: string;
  variant: Variant;
  message: string;
}

const CATCHALL = {
  yes: ['Works', 'success'],
  no: ['Missing', 'warn'],
  unknown: ['Could not tell', 'neutral'],
} as const;

const HEADER = {
  listed: ['Found', 'success'],
  unlisted: ['Not in recipient_headers', 'warn'],
  none: ['None', 'warn'],
  unknown: ['Could not tell', 'neutral'],
} as const;

const SEND_AS = {
  full: ['Works', 'success'],
  header: ['From address only', 'success'],
  off: ['Refused', 'neutral'],
  unknown: ['Could not tell', 'neutral'],
} as const;

/** The three answers as the page lists them; a server that is newer than the
 *  page may send a state it has no word for. */
export function probeRows(result: MailProbeResult): ProbeRow[] {
  const rows: ProbeRow[] = [];
  for (const [label, words, answer] of [
    ['Catch-all rule', CATCHALL, result.catchall],
    ['Recipient header', HEADER, result.recipient_header],
    ['Sending as another address', SEND_AS, result.send_as],
  ] as const) {
    if (!answer) continue;
    const known = words as Record<string, readonly [string, Variant]>;
    const [badge, variant] = known[answer.state] ?? known.unknown;
    rows.push({ label, badge: answer.header ?? badge, variant, message: answer.message });
  }
  return rows;
}

/**
 * Ask the daemon to test the bot's mail server and wait for its answer. `null`
 * when it did not answer within `WAIT_MS`, or the caller went away.
 */
export async function waitForMailProbe(
  onStage: (stage: MailProbeStage) => void,
  signal?: AbortSignal,
): Promise<MailProbeResult | null> {
  const { request_id } = await requestMailProbe();
  const answer = await waitForAnswer(
    (limits) => getMailProbe(request_id, limits),
    (state) => {
      if (state.status !== 'pending') return state;
      onStage(state.stage);
      return undefined;
    },
    { pollMs: POLL_MS, deadlineMs: WAIT_MS, signal },
  );
  if (answer?.status === 'unknown') throw new Error('The test request was lost. Try again.');
  return answer?.result ?? null;
}
