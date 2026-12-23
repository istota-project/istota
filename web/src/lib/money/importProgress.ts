import type { ConversionMethod, ImportBatch, ImportCommitResult, ModelState } from './api';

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

const BATCH_KIND_LABELS: Record<ImportBatch['kind'], string> = {
  file: 'File',
  sync: 'Monarch sync',
  backfill: 'Monarch backfill',
};

export function batchKindLabel(batch: ImportBatch): string {
  return BATCH_KIND_LABELS[batch.kind] ?? batch.kind;
}

const CONVERTED_FROM: Record<string, string> = {
  layout: 'Converted from a CSV',
  model_layout: 'Converted from a CSV',
  ofx: 'Converted from OFX',
  pdf: 'Converted from PDF',
};

/** What a converted batch was made from, for Recent imports: "Converted from PDF". */
export function convertedFrom(method: ConversionMethod): string {
  return CONVERTED_FROM[method] ?? 'Converted';
}

/**
 * Only an uploaded file can be undone: a Monarch sync or backfill month would
 * be stored again by the next sync, so the server refuses it (409).
 */
export function canUndo(batch: ImportBatch): boolean {
  return batch.kind === 'file' && (batch.state === 'committed' || batch.state === 'undoing');
}

/** A waiting import's size: "61 rows". */
export function waitingSummary(batch: ImportBatch): string {
  const rows = batch.counts.rows ?? 0;
  return `${rows} ${rows === 1 ? 'row' : 'rows'}`;
}

/** A recent import's line: "12 imported · 2 to review", or that it was undone. */
export function batchSummary(batch: ImportBatch): string {
  if (batch.state === 'undone') return 'Undone';
  if (batch.state === 'undoing') return 'Undo not finished; undo it again';
  const inserted = batch.counts.inserted ?? 0;
  const toReview =
    (batch.counts.possible_duplicates ?? 0) +
    (batch.counts.uncategorized ?? 0) +
    (batch.counts.booking?.held ?? 0);
  const parts = [`${inserted} imported`];
  if (toReview > 0) parts.push(`${toReview} to review`);
  return parts.join(' · ');
}
