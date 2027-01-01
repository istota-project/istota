/** A task's event stream as the admin task page reads it: what happened, in order, and how
 * it ended. Nothing here draws. */
import type { TaskEventDTO } from '$lib/api';

export interface TaskStep {
  seq: number;
  at: string;
  text: string;
  /** `note` is about the run, in the page's words, and not a tool the task used. */
  kind: 'tool' | 'note';
  failed: boolean;
}

export interface TaskRun {
  steps: TaskStep[];
  answer: string;
  error: string;
  seconds: number | null;
}

export function readRun(events: TaskEventDTO[]): TaskRun {
  const steps: TaskStep[] = [];
  /** The last tool started under each id. The CLI gives none, and then no end either. */
  const started = new Map<string, TaskStep>();
  let runs = 0;
  let answer = '';
  let error = '';
  let seconds: number | null = null;

  for (const { seq, kind, payload, created_at } of events) {
    const text = (key: string) => String(payload[key] ?? '').trim();
    const add = (value: string, step: TaskStep['kind'] = 'note') => {
      const row = { seq, at: created_at, text: value, kind: step, failed: false };
      if (value) steps.push(row);
      return row;
    };
    switch (kind) {
      case 'task_started':
        runs += 1;
        // An earlier attempt's ending is not this one's.
        answer = error = '';
        if (runs > 1) add('Started again');
        break;
      case 'tool_start': {
        const row = add(text('description') || text('tool_name'), 'tool');
        if (text('tool_call_id')) started.set(text('tool_call_id'), row);
        break;
      }
      case 'tool_end': {
        const row = started.get(text('tool_call_id'));
        if (row) row.failed = payload.success === false;
        break;
      }
      case 'progress_text':
      case 'brain_fallback':
        add(text('text'));
        break;
      case 'context_management':
        add('Shortened its memory of the run so far');
        break;
      case 'steer':
        add(`Note from the user: ${text('text')}`);
        break;
      // For anybody but the owner the prompt is a fixed sentence.
      case 'confirmation':
        add(text('question') || text('prompt'));
        break;
      case 'confirmed':
        add(`${text('question') || text('prompt')} (approved)`);
        break;
      case 'cancelled':
        add('Cancelled');
        break;
      case 'result':
        answer = text('text');
        break;
      case 'error':
        error = text('message');
        break;
      case 'done':
        seconds = typeof payload.duration_seconds === 'number' ? payload.duration_seconds : null;
        break;
    }
  }
  return { steps, answer, error, seconds };
}
