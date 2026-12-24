import { onMount } from 'svelte';
import { waitForDoctorRun } from '$lib/doctorRun';
import { notifyError } from '@minot/ui/stores/notices';

/**
 * A connection card's Check now: ask the daemon for a run, then re-read the
 * connections. Call it while the card initialises. `unanswered` holds until
 * the next press, for the card to say why the result did not change.
 */
export function createConnectionCheck(onchecked: () => Promise<void> | void) {
  let checking = $state(false);
  let unanswered = $state(false);
  // Leaving ends a check's wait (ISSUE-807); the daemon still finishes the run.
  const unmounted = new AbortController();
  onMount(() => () => unmounted.abort());

  async function run() {
    if (checking) return;
    checking = true;
    unanswered = false;
    try {
      const result = await waitForDoctorRun(false, { signal: unmounted.signal });
      if (result.cancelled) return;
      if (result.answered) {
        await onchecked();
      } else {
        unanswered = true;
      }
    } catch (e) {
      notifyError(e instanceof Error ? e.message : 'Failed to run the check');
    } finally {
      checking = false;
    }
  }

  return {
    get checking() {
      return checking;
    },
    get unanswered() {
      return unanswered;
    },
    run,
  };
}
