import { describe, expect, it } from 'vitest';
import type { BookingResult, ImportBatch, ImportCommitResult } from './api';
import {
  CLASSIFIER_START_GRACE_MS,
  batchKindLabel,
  batchSummary,
  canUndo,
  classifierLine,
  commitSummary,
} from './importProgress';

const COMMITTED = '2026-12-12T10:00:00Z';
const AT = Date.parse(COMMITTED);

function batch(over: Partial<ImportBatch> = {}): ImportBatch {
  return {
    id: 7,
    source: 'fidelity-fullview-csv',
    source_label: 'Fidelity Full View',
    kind: 'file',
    filename: 'export.csv',
    sha256: 'x',
    state: 'committed',
    model_state: '',
    created_at: COMMITTED,
    committed_at: COMMITTED,
    counts: {},
    model: null,
    ...over,
  };
}

const NO_BOOKING: BookingResult = {
  appended: 0,
  replaced: 0,
  unchanged: 0,
  removed: 0,
  held: 0,
  adopted: 0,
  diverged: 0,
  waiting_duplicates: 0,
  archived: {},
  missing: {},
  failed: {},
  warnings: [],
};

function result(over: Partial<ImportCommitResult> = {}): ImportCommitResult {
  return {
    batch_id: 7,
    inserted: 0,
    already_imported: 0,
    before_start: 0,
    not_imported: 0,
    possible_duplicates: 0,
    uncategorized: 0,
    by_method: {},
    parse_errors: [],
    booking: NO_BOOKING,
    ...over,
  };
}

describe('classifierLine', () => {
  it('has no line when no pass was queued', () => {
    expect(classifierLine(batch(), AT)).toBeNull();
  });

  it('says what it is refining while nothing has come back', () => {
    const b = batch({
      model_state: 'pending',
      model: { pending: 93, done: 0, failed: 0, updated: 0 },
    });
    expect(classifierLine(b, AT + 1000)).toBe('Classifier refining 93 transactions…');
  });

  it('says the daemon has not started after the grace period', () => {
    const b = batch({
      model_state: 'pending',
      model: { pending: 93, done: 0, failed: 0, updated: 0 },
    });
    expect(classifierLine(b, AT + CLASSIFIER_START_GRACE_MS + 1)).toBe(
      "The classifier hasn't started; it runs in the background service.",
    );
  });

  it('reports partial progress across runs', () => {
    const b = batch({
      model_state: 'pending',
      model: { pending: 212, done: 400, failed: 0, updated: 300 },
    });
    expect(classifierLine(b, AT)).toBe('Classified 400 of 612; continuing…');
  });

  it('reports what it changed, and what it could not reach', () => {
    expect(
      classifierLine(
        batch({ model_state: 'done', model: { pending: 0, done: 93, failed: 0, updated: 71 } }),
        AT,
      ),
    ).toBe('Classifier updated 71 transactions.');
    expect(
      classifierLine(
        batch({ model_state: 'done', model: { pending: 0, done: 53, failed: 40, updated: 30 } }),
        AT,
      ),
    ).toBe('Classifier updated 30 transactions. It was unavailable for 40 transactions.');
    expect(
      classifierLine(
        batch({ model_state: 'failed', model: { pending: 0, done: 0, failed: 40, updated: 0 } }),
        AT,
      ),
    ).toBe('The classifier was unavailable for 40 transactions.');
  });
});

describe('commitSummary', () => {
  it('counts what was imported and what needs review', () => {
    expect(
      commitSummary(
        result({
          inserted: 131,
          possible_duplicates: 2,
          uncategorized: 19,
        }),
      ),
    ).toBe('131 imported · 21 to review');
  });

  it('says nothing was new for a file already imported', () => {
    expect(commitSummary(result({ already_imported: 131 }))).toBe(
      'Nothing new: 131 already imported.',
    );
  });
});

describe('recent imports', () => {
  it('offers undo for a committed file and never for a Monarch batch', () => {
    expect(canUndo(batch({ kind: 'file' }))).toBe(true);
    expect(canUndo(batch({ kind: 'file', state: 'undoing' }))).toBe(true);
    expect(canUndo(batch({ kind: 'file', state: 'undone' }))).toBe(false);
    expect(canUndo(batch({ kind: 'sync' }))).toBe(false);
    expect(canUndo(batch({ kind: 'backfill' }))).toBe(false);
  });

  it('names the kind and sums what was imported', () => {
    expect(batchKindLabel(batch({ kind: 'backfill' }))).toBe('Monarch backfill');
    expect(
      batchSummary(
        batch({
          kind: 'sync',
          counts: { inserted: 9, possible_duplicates: 1, uncategorized: 2 },
        }),
      ),
    ).toBe('9 imported · 3 to review');
    expect(batchSummary(batch({ state: 'undone' }))).toBe('Undone');
  });
});
