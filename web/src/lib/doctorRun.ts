import { getAdminDoctor, requestDoctorRun, type DoctorReport } from '$lib/api';
import { waitForAnswer } from '$lib/waitForAnswer';

// The daemon answers a request on its next tick (a second or so) and a deep
// run spawns a sandbox namespace, so this is generous; past it the daemon is
// not picking requests up, which is worth saying rather than spinning on.
export const POLL_MS = 1500;
export const WAIT_MS = 120_000;

export interface DoctorRunResult {
  /** Whether the daemon finished the request within `WAIT_MS`. */
  answered: boolean;
  /** Whether the wait ended because its signal aborted (the caller went away). */
  cancelled: boolean;
  /** Whether the request that was joined or made is a deep one. */
  deep: boolean;
  /** The last report read; null only if the wait ended before the first poll. */
  report: DoctorReport | null;
}

export interface DoctorRunOptions {
  /** Sees every report read on the way, so a page can show the latest one. */
  onReport?: (report: DoctorReport) => void;
  /** Aborted on unmount: the wait stops, sends nothing more and reports nothing. */
  signal?: AbortSignal;
}

/**
 * Ask the daemon for a doctor run and read `/admin/doctor` until it answers
 * that request or `WAIT_MS` passes. A refused request or read propagates, except
 * once `signal` has aborted: then the result is `cancelled` and nothing is
 * thrown, so a caller that has gone raises no notice on another page.
 */
export async function waitForDoctorRun(
  deep: boolean,
  { onReport, signal }: DoctorRunOptions = {},
): Promise<DoctorRunResult> {
  let report: DoctorReport | null = null;
  let askedDeep = deep;
  let answered = false;
  try {
    const asked = await requestDoctorRun(deep);
    askedDeep = asked.deep;
    const answer = await waitForAnswer(
      getAdminDoctor,
      (next) => {
        report = next;
        onReport?.(next);
        // The daemon's own marker, not a report's request_id: the next sweep
        // overwrites that, and a failed run still answers.
        return next.answered?.id === asked.id ? next : undefined;
      },
      { pollMs: POLL_MS, deadlineMs: WAIT_MS, signal },
    );
    answered = answer !== null;
  } catch (e) {
    if (!signal?.aborted) throw e;
  }
  return {
    answered,
    cancelled: !answered && signal?.aborted === true,
    deep: askedDeep,
    report,
  };
}
