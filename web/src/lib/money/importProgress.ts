import type { ImportBatch, ImportCommitResult, ModelState } from './api';

/** How long a queued classifier run may wait before the page says it has not started. */
export const CLASSIFIER_START_GRACE_MS = 10 * 60 * 1000;

/** The classifier is still to answer for some of the batch's rows. */
export function classifierOpen(state: ModelState): boolean {
  return state === 'pending' || state === 'running';
}

function transactions(n: number): string {
  return `${n} ${n === 1 ? 'transaction' : 'transactions'}`;
}

/**
 * The muted line under an import's summary that follows the classifier.
 * Null when the batch has no classifier pass (switched off, or nothing for it
 * to do). Nothing about the import waits on this line; it only reports.
 */
export function classifierLine(batch: ImportBatch, now: number): string | null {
  const counts = batch.model ?? batch.counts.model ?? null;
  const pending = counts?.pending ?? 0;
  const done = counts?.done ?? 0;
  const failed = counts?.failed ?? 0;
  const updated = counts?.updated ?? 0;
  const total = pending + done + failed;

  switch (batch.model_state) {
    case 'pending':
    case 'running': {
      if (done + failed > 0) return `Classified ${done + failed} of ${total}; continuing…`;
      const committed = batch.committed_at ? Date.parse(batch.committed_at) : NaN;
      if (
        batch.model_state === 'pending' &&
        Number.isFinite(committed) &&
        now - committed > CLASSIFIER_START_GRACE_MS
      ) {
        return "The classifier hasn't started; it runs in the background service.";
      }
      return `Classifier refining ${transactions(pending)}…`;
    }
    case 'done': {
      const line = `Classifier updated ${transactions(updated)}.`;
      return failed > 0 ? `${line} It was unavailable for ${transactions(failed)}.` : line;
    }
    case 'failed':
      return `The classifier was unavailable for ${transactions(failed)}.`;
    default:
      return null;
  }
}

/** "131 imported · 21 to review", or what happened when nothing was new. */
export function commitSummary(result: ImportCommitResult): string {
  if (result.inserted === 0) {
    return result.already_imported > 0
      ? `Nothing new: ${result.already_imported} already imported.`
      : 'Nothing new to import.';
  }
  const toReview = result.possible_duplicates + result.uncategorized + result.booking.held;
  const parts = [`${result.inserted} imported`];
  if (toReview > 0) parts.push(`${toReview} to review`);
  return parts.join(' · ');
}
