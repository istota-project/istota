import { describe, expect, it } from 'vitest';
import type { TaskEventDTO } from '$lib/api';
import { readRun } from './taskSteps';

function events(...list: [string, Record<string, unknown>?][]): TaskEventDTO[] {
  return list.map(([kind, payload = {}], i) => ({
    seq: i + 1,
    kind,
    payload,
    created_at: `2026-10-10T09:00:0${i}Z`,
  }));
}
const texts = (run: ReturnType<typeof readRun>) => run.steps.map((step) => step.text);

describe('readRun', () => {
  it('lists the tools in order, marks the one that failed, and ends in the answer', () => {
    const run = readRun(
      events(
        ['task_started', { text: 'On it...' }],
        ['tool_start', { description: 'Read a page', tool_call_id: 'a' }],
        ['tool_start', { tool_name: 'Bash', description: '', tool_call_id: 'b' }],
        ['tool_end', { tool_call_id: 'a', success: false }],
        ['tool_end', { tool_call_id: 'b', success: true }],
        ['result', { text: 'Done.' }],
        ['done', { duration_seconds: 4.2 }],
      ),
    );
    expect(run.steps.map(({ text, failed }) => [text, failed])).toEqual([
      ['Read a page', true],
      ['Bash', false],
    ]);
    expect([run.answer, run.error, run.seconds]).toEqual(['Done.', '', 4.2]);
  });

  it('keeps both tries of a task and the ending of the last one', () => {
    const run = readRun(
      events(
        ['task_started'],
        ['tool_start', { description: 'First', tool_call_id: '' }],
        ['error', { message: 'Broke' }],
        ['progress_text', { text: 'Retrying in 1 min' }],
        ['task_started'],
        ['tool_start', { description: 'Second', tool_call_id: '' }],
        ['result', { text: 'Fine now.' }],
      ),
    );
    expect(texts(run)).toEqual(['First', 'Retrying in 1 min', 'Started again', 'Second']);
    expect([run.answer, run.error]).toEqual(['Fine now.', '']);
  });

  it('shows a question as the server words it for this reader', () => {
    const gate = { prompt: 'Approval asked for in private.' };
    expect(texts(readRun(events(['confirmation', gate])))).toEqual([gate.prompt]);
    expect(texts(readRun(events(['confirmed', gate])))).toEqual([`${gate.prompt} (approved)`]);
    const own = { prompt: 'Here is the draft.\n\nSend it?', question: 'Send it?' };
    expect(texts(readRun(events(['confirmation', own])))).toEqual(['Send it?']);
  });
});
